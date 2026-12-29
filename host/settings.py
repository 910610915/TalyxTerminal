"""Settings in two layers: global, and per workspace only what differs from global.

Every setting is declared by its owner (``Module.setting``) with a type, a default and whether it is global only
(bound to this machine or shared data, such as a data source's key or a notification channel's sign-in). A read names the
workspace it applies in, or ``"global"``; there is no implicit choice. A workspace reads its own value if it set
one, else the global value, else the default; changing the global value therefore reaches every workspace that did
not set its own.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import AsyncIterator, Callable
from fractions import Fraction
from pathlib import Path

import orjson
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from jsonschema.validators import extend
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .files import finish_before_cancel, write_atomic

GLOBAL = "global"


class Settings:
    def __init__(self, path: Path, declarations: Callable[[str], tuple[dict, dict]],
                 workspace_exists: Callable[[str], bool]):
        """``declarations(module) -> (settings, $defs)`` from the module's contract."""
        self.path, self.declarations, self.workspace_exists = path, declarations, workspace_exists
        self.values: dict = orjson.loads(path.read_bytes()) if path.exists() else {"global": {}, "workspaces": {}}
        self.listeners: set[asyncio.Queue] = set()
        # The Host's own reactions to a change, ``(module, workspace_id, keys)``, run before the change is announced.
        self.observers: list[Callable[[str, str, list[str]], None]] = []
        # Optional cross-key validators, ``(module, workspace_id, values)``, invoked before any write mutates state.
        self.validators: list[Callable[[str, str, dict], None]] = []
        self.saving = asyncio.Lock()

    async def _save(self) -> None:
        """The values as they are now, written off the event loop; a later save always lands after an earlier one."""
        data = orjson.dumps(self.values)
        async with self.saving:
            await finish_before_cancel(asyncio.to_thread(write_atomic, self.path, data))

    def _declared(self, module: str, keys) -> tuple[dict, dict]:
        declared, definitions = self.declarations(module)
        unknown = [key for key in (keys or []) if key not in declared]
        if unknown:
            raise ContractError("invalid_input", t("{module} declares no setting {keys}", module=module, keys=", ".join(unknown)))
        return declared, definitions

    def _scope(self, workspace_id: str) -> None:
        if workspace_id != GLOBAL and not self.workspace_exists(workspace_id):
            raise ContractError("invalid_input", t('Workspace {workspace} is not open; name an open workspace or "global"',
                                                   workspace=workspace_id))

    def read(self, module: str, workspace_id: str, keys: list[str] | None = None) -> dict:
        self._scope(workspace_id)
        declared, _ = self._declared(module, keys)
        own = self.values["global"].get(module, {})
        local = self.values["workspaces"].get(workspace_id, {}).get(module, {}) if workspace_id != GLOBAL else {}
        result = {}
        for key in keys or declared:
            spec = declared[key]
            if key in local and not spec["globalOnly"]:
                result[key] = {"value": local[key], "source": "workspace", "globalOnly": False}
            elif key in own:
                result[key] = {"value": own[key], "source": "global", "globalOnly": spec["globalOnly"]}
            else:
                result[key] = {"value": spec["default"], "source": "default", "globalOnly": spec["globalOnly"]}
        return {"module": module, "workspaceId": workspace_id, "values": result}

    def validate_write(self, module: str, workspace_id: str, values: dict) -> None:
        self._scope(workspace_id)
        declared, definitions = self._declared(module, list(values))
        for key, value in values.items():
            spec = declared[key]
            if workspace_id != GLOBAL and spec["globalOnly"]:
                raise ContractError("permission_denied", t("{key} is a global setting; a workspace follows it", key=key))
            try:
                validator(orjson.dumps({**spec["schema"], "$defs": definitions})).validate(value)
            except ValidationError as exc:
                raise ContractError("invalid_input", format_validation_error(exc), {"key": key}) from exc
        for check in self.validators:
            check(module, workspace_id, values)

    async def write(self, module: str, workspace_id: str, values: dict) -> dict:
        self.validate_write(module, workspace_id, values)
        if workspace_id == GLOBAL:
            self.values["global"].setdefault(module, {}).update(values)
        else:
            self.values["workspaces"].setdefault(workspace_id, {}).setdefault(module, {}).update(values)
        await self._save()
        self._changed(module, workspace_id, list(values))
        return self.read(module, workspace_id, list(values))

    async def reset(self, module: str, workspace_id: str, keys: list[str]) -> dict:
        self._scope(workspace_id)
        self._declared(module, keys)
        if workspace_id == GLOBAL:
            raise ContractError("invalid_input", t("Resetting to global applies to a workspace"))
        local = self.values["workspaces"].get(workspace_id, {}).get(module, {})
        for key in keys:
            local.pop(key, None)
        await self._save()
        self._changed(module, workspace_id, keys)
        return self.read(module, workspace_id, keys)

    async def copy_workspace(self, source: str, copy: str) -> None:
        if source in self.values["workspaces"]:
            self.values["workspaces"][copy] = orjson.loads(orjson.dumps(self.values["workspaces"][source]))
            await self._save()

    async def delete_workspace(self, workspace_id: str) -> None:
        self.values["workspaces"].pop(workspace_id, None)
        await self._save()

    def _changed(self, module: str, workspace_id: str, keys: list[str]) -> None:
        for observer in self.observers:
            observer(module, workspace_id, keys)
        for queue in self.listeners:
            queue.put_nowait({"module": module, "workspaceId": workspace_id, "keys": keys})

    async def changes(self) -> AsyncIterator[dict]:
        queue: asyncio.Queue = asyncio.Queue()
        self.listeners.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self.listeners.discard(queue)


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _format_number(value: int | float) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def format_validation_error(exc: ValidationError) -> str:
    """Turn a jsonschema ValidationError into a concise localized user-facing message."""
    kind = exc.validator
    expected = exc.validator_value
    schema = exc.schema if isinstance(exc.schema, dict) else {}

    if kind == "anyOf" and exc.instance is not None and isinstance(expected, list):
        non_null_branches = [branch for branch in expected if branch != {"type": "null"}]
        if len(non_null_branches) == 1:
            non_null_errors = [sub for sub in exc.context if sub.schema != {"type": "null"}]
            if non_null_errors:
                return format_validation_error(non_null_errors[0])

    if kind in ("minimum", "maximum") and _is_number(expected):
        lo, hi = schema.get("minimum"), schema.get("maximum")
        if _is_number(lo) and _is_number(hi):
            if schema.get("type") == "integer":
                return t("Must be a whole number between {min} and {max}.",
                         min=_format_number(lo), max=_format_number(hi))
            return t("Must be between {min} and {max}.",
                     min=_format_number(lo), max=_format_number(hi))
        if kind == "minimum":
            return t("Must be at least {min}.", min=_format_number(expected))
        return t("Must be at most {max}.", max=_format_number(expected))

    if kind == "exclusiveMinimum" and _is_number(expected):
        return t("Must be greater than {min}.", min=_format_number(expected))

    if kind == "exclusiveMaximum" and _is_number(expected):
        return t("Must be less than {max}.", max=_format_number(expected))

    if kind == "multipleOf" and _is_number(expected):
        return t("Must be a multiple of {step}.", step=_format_number(expected))

    if kind == "type":
        if isinstance(expected, list):
            non_null = [item for item in expected if item != "null"]
            if len(non_null) == 1:
                expected = non_null[0]
        if expected == "integer":
            return t("Must be a whole number.")
        if expected == "number":
            return t("Must be a number.")
        if expected == "string":
            return t("Must be text.")
        if expected == "boolean":
            return t("Must be true or false.")
        if expected == "object":
            return t("Must be an object.")
        if expected == "array":
            return t("Must be a list.")

    if kind == "enum" and isinstance(expected, list) and expected:
        options = ", ".join(str(option) for option in expected)
        return t("Must be one of: {options}.", options=options)

    if kind == "minLength" and isinstance(expected, int) and not isinstance(expected, bool):
        if expected == 1:
            return t("Cannot be empty.")
        return t("Must be at least {min} characters.", min=expected)

    if kind == "maxLength" and isinstance(expected, int) and not isinstance(expected, bool):
        if expected == 1:
            return t("Must be at most 1 character.")
        return t("Must be at most {max} characters.", max=expected)

    if kind == "maxItems" and isinstance(expected, int) and not isinstance(expected, bool):
        return t("Must have at most {max} items.", max=expected)

    if kind == "pattern":
        return t("Value does not match the required format.")

    return exc.message


def _decimal_multiple_of(validator, divisor_raw, instance, schema):
    if not validator.is_type(instance, "number"):
        return
    try:
        divisor = Fraction(str(divisor_raw))
        if divisor <= 0 or (Fraction(str(instance)) / divisor).denominator != 1:
            yield ValidationError(f"{instance!r} is not a multiple of {divisor_raw}")
    except (ValueError, ZeroDivisionError):
        yield ValidationError(f"{instance!r} is not a multiple of {divisor_raw}")


_SettingsValidator = extend(Draft202012Validator, {"multipleOf": _decimal_multiple_of})


@functools.lru_cache(maxsize=512)
def validator(schema: bytes) -> Draft202012Validator:
    """One validator per declared schema, built once."""
    return _SettingsValidator(orjson.loads(schema))
