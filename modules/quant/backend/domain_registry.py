"""Decentralized ``DomainAdapter`` plugin registry keyed by object ``kind``.

Wave 2 Architecture Contract (build.md B1 -> B2a / B2b / B2c):
- Shared B1 core modules (``entry.py``, ``object_store.py``, ``object_routes.py``,
  ``public_objects.py``, ``public_runs.py``, ``object_history.py``, ``quant_home.py``,
  ``run_materials.py``, ``chart_layers.py``) NEVER hardcode domain-specific engines.
- Each domain registers one ``DomainAdapter`` keyed by ``kind`` in:
    - ``"strategy"``   -> ``modules/quant/backend/adapters/strategy.py``   (owned by B2a)
    - ``"signal"``     -> ``modules/quant/backend/adapters/signal.py``     (owned by B2b)
    - ``"allocation"`` -> ``modules/quant/backend/adapters/allocation.py`` (owned by B2b)
    - ``"notebook"``   -> ``modules/quant/backend/adapters/notebook.py``   (owned by B2c)
- Wave 2 workers replace/extend ONLY their own adapter module, chart layer module,
  ``quant_api/<domain>.py``, and domain engine files with ZERO edits to shared B1 files.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

OBJECT_KINDS: tuple[str, ...] = ("signal", "allocation", "strategy", "notebook")


def _localized_preset(item: dict[str, Any]) -> dict[str, Any]:
    """Translate built-in display text when requested, never stored user names or sources."""
    fields = {key: t(item[key]) for key in ("name", "label", "description") if key in item}
    return {**item, **fields}


class DomainAdapter(ABC):
    """Plugin interface implemented by each Quant domain (`signal`, `allocation`, `strategy`, `notebook`)."""

    kind: str
    modes: tuple[str, ...] = ()
    default_mode: str | None = None
    default_name: str = "Untitled"
    default_entry: str = "main.py"

    def presets(self) -> list[dict[str, Any]]:
        """Return built-in presets for this domain (each dict includes ``id``, ``kind``, ``name``, ``description``, ``mode?``)."""
        return []

    def preset_by_id(self, preset_id: str) -> dict[str, Any] | None:
        for item in self.presets():
            if item["id"] == preset_id:
                return _localized_preset(item)
        return None

    def validate_mode(self, mode: str | None) -> str | None:
        if not self.modes:
            if mode is not None:
                raise ContractError(
                    "invalid_input",
                    t("{kind} objects do not accept a mode parameter.", kind=self.kind),
                )
            return None
        chosen = mode if mode is not None else self.default_mode
        if chosen not in self.modes:
            raise ContractError(
                "invalid_input",
                t("Invalid mode '{mode}' for {kind}; choose one of: {allowed}.", mode=chosen, kind=self.kind, allowed=", ".join(self.modes)),
            )
        return chosen

    @abstractmethod
    def create_defaults(self, args: dict[str, Any], *, preset: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return initial ``{mode, entry, settings, files}`` for a newly created object."""

    def validate_settings(self, settings: dict[str, Any], *, mode: str | None = None) -> dict[str, Any]:
        """Validate and return normalized object settings (raise ``ContractError('invalid_input', ...)`` on error)."""
        return dict(settings)

    def switch_mode(self, settings: dict[str, Any], mode: str) -> dict[str, Any]:
        """Prepare the new mode before applying edits from the same request."""
        return {**settings, "mode": mode}

    def convert_to_code(self, obj: dict[str, Any]) -> dict[str, Any]:
        """Return ``{mode, files, settings}`` when ``update_object(writeAsCode=True)`` is requested."""
        raise ContractError("invalid_input", t("{kind} objects cannot be converted to code.", kind=self.kind))

    def seed_code_files(self, obj: dict[str, Any]) -> dict[str, str]:
        """Return default starter files to create ONLY if missing when switching ``mode`` to ``'code'``."""
        return {}

    def sweep_params(self, params, values):
        """Resolve the selected axes against the run's original inputs."""
        return {**params, **values}

    def extract_refs(self, settings: dict[str, Any]) -> list[tuple[str, str]]:
        """Return ``[(version_id, binding_kind), ...]`` referenced by this object's settings."""
        bindings: list[tuple[str, str]] = []
        lib_inputs = settings.get("libraryInputs")
        if isinstance(lib_inputs, dict):
            for key, vid in lib_inputs.items():
                if isinstance(vid, str) and vid:
                    bindings.append((vid, f"libraryInput:{key}"))
        return bindings

    def rewrite_refs(self, settings: dict[str, Any], from_version_id: str, to_version_id: str) -> tuple[dict[str, Any], bool]:
        """Rewrite occurrences of ``from_version_id`` to ``to_version_id`` inside ``settings``."""
        updated = dict(settings)
        changed = False
        lib_inputs = settings.get("libraryInputs")
        if isinstance(lib_inputs, dict):
            new_inputs = dict(lib_inputs)
            for key, vid in lib_inputs.items():
                if vid == from_version_id:
                    new_inputs[key] = to_version_id
                    changed = True
            if changed:
                updated["libraryInputs"] = new_inputs
        return updated, changed

    async def read_options(self, obj: dict[str, Any], services: Any) -> dict[str, Any]:
        """Return domain options for ``read_object(part='options')``."""
        return {"kind": self.kind, "mode": obj.get("mode"), "modes": list(self.modes), "parameters": []}

    async def validate_object(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any) -> dict[str, Any]:
        """Pure read-only synchronous precheck (NEVER downloads remote bars or creates freezes)."""
        raise ContractError("invalid_input", t("Validation mode '{mode}' is not supported for {kind}.", mode=mode, kind=self.kind))

    async def start_run(self, mode: str, args: dict[str, Any], obj: dict[str, Any] | None, services: Any, call: Any) -> dict[str, Any]:
        """Execute a run (single/sweep/walk_forward/notebook_backtest) and return ``RunSummary``."""
        raise ContractError("unavailable", t("Run execution for {kind} ({mode}) is not yet implemented.", kind=self.kind, mode=mode))

    async def analyze_run(self, kind: str, args: dict[str, Any], run: dict[str, Any], services: Any, call: Any) -> dict[str, Any]:
        return await services.run_store.jobs.analyze(kind, args, run, services, call)

    async def prepare_analysis(
        self,
        kind: str,
        args: dict[str, Any],
        run: dict[str, Any],
        services: Any,
        call: Any,
    ) -> dict[str, Any]:
        """Optional host-side precheck/data-preparation stage run BEFORE spawning ``engine_worker``."""
        return dict(args)

    async def prepare_evaluation(
        self,
        run: dict[str, Any],
        args: dict[str, Any],
        services: Any,
        *,
        analysis: str | None = None,
    ) -> dict[str, Any]:
        """Optional host-side in-memory request enrichment run right before spawning ``engine_worker``."""
        return dict(args)

    async def analyze(self, kind, args, run, services):
        raise ContractError("invalid_input", t("Analysis '{analysis}' is not supported for {kind} runs.", analysis=kind, kind=self.kind))

    async def read_run_part(self, part: str, args: dict[str, Any], run: dict[str, Any], services: Any,
                            *, uncompacted: bool = False) -> dict[str, Any]:
        """Read a domain-specific analysis section or pure-memory calculation (`monte_carlo`, `cost_sensitivity`, `shock_preview`)."""
        raise ContractError("invalid_input", t("Run part '{part}' is not available for {kind} runs.", part=part, kind=self.kind))

    async def read_run_table(self, table: str, args: dict[str, Any], run: dict[str, Any], services: Any) -> dict[str, Any]:
        """Read a paginated/Parquet run table (`trades`, `orders`, `daily`, `cells`, etc.)."""
        raise ContractError("invalid_input", t("Table '{table}' is not available for {kind} runs.", table=table, kind=self.kind))

    async def build_chart_layer(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        """Build a Chart ``layer_chart`` payload via ``chart_layers.py``."""
        raise ContractError("invalid_input", t("{kind} runs do not produce a chart layer.", kind=self.kind))

    async def save_shock(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        """Persist an allocation stress-test shock scenario onto a completed run."""
        raise ContractError("invalid_input", t("save_shock is only supported for allocation runs."))

    async def publish_from_run(self, run: dict[str, Any], args: dict[str, Any], services: Any) -> dict[str, Any]:
        """Publish an immutable snapshot version from a completed run."""
        raise ContractError("invalid_input", t("{kind} runs cannot be published to the snapshot library.", kind=self.kind))

    async def rerun_snapshot(self, item: dict[str, Any], base_version: dict[str, Any], args: dict[str, Any], services: Any, call: Any) -> dict[str, Any]:
        return await services.run_store.jobs.rerun(self, item, base_version, args, services, call)

    def representative_key_numbers(self, run: dict[str, Any]) -> dict[str, Any]:
        """Extract neutral headline numbers for object lists and run cards (no red/green thresholds)."""
        metrics = run.get("metrics") or {}
        return {k: v for k, v in metrics.items() if isinstance(v, (int, float, str, bool)) or v is None}

    def mount_routes(self, router: Any, services: Any) -> None:
        """Optionally attach domain-specific private routes."""
        return None


class AdapterRegistry:
    """Central registry mapping ``kind`` -> ``DomainAdapter``."""

    def __init__(self) -> None:
        self._adapters: dict[str, DomainAdapter] = {}

    def register(self, adapter: DomainAdapter) -> None:
        if adapter.kind not in OBJECT_KINDS:
            raise ValueError(f"Unknown Quant domain kind: {adapter.kind!r}")
        self._adapters[adapter.kind] = adapter

    def get(self, kind: str) -> DomainAdapter:
        adapter = self._adapters.get(kind)
        if adapter is None:
            raise ContractError("invalid_input", t("Unsupported Quant object kind: {kind}", kind=kind))
        return adapter

    def has(self, kind: str) -> bool:
        return kind in self._adapters

    def all(self) -> list[DomainAdapter]:
        return [self._adapters[k] for k in OBJECT_KINDS if k in self._adapters]

    def kinds(self) -> tuple[str, ...]:
        return tuple(k for k in OBJECT_KINDS if k in self._adapters)

    def all_presets(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for adapter in self.all():
            items.extend(_localized_preset(item) for item in adapter.presets())
        return items

    def mount_all_routes(self, router: Any, services: Any) -> None:
        for adapter in self.all():
            adapter.mount_routes(router, services)
