"""Connect the framework's per-tool interrupts to the decisions made on TALYX approval cards."""

import json

from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import ToolMessage
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .children import CHILD
from .permissions import proposal

FILE_EFFECTS = {"write_file": ["write"], "edit_file": ["write"], "delete": ["delete"], "run_python": ["code"],
                "bot_manage": ["write"], "bot_delete": ["delete"], "bot_read": ["read"]}


def field(data, path):
    for key in path.split("."):
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


_NO_DEFAULT = object()
_IMPOSSIBLE = object()


def _resolve_ref_seen(node, defs, seen: frozenset[str] = frozenset()):
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        ref = node["$ref"]
        if ref in seen:
            return None, seen
        name = None
        if ref.startswith("#/$defs/"):
            name = ref[len("#/$defs/"):]
        elif ref.startswith("#/definitions/"):
            name = ref[len("#/definitions/"):]
        if not name or name not in defs:
            return None, seen
        seen = seen | {ref}
        target = defs[name]
        # Preserve sibling keywords (such as default) alongside $ref per Draft 2020-12.
        if isinstance(target, dict) and len(node) > 1:
            node = {**target, **{k: v for k, v in node.items() if k != "$ref"}}
        else:
            node = target
    return node, seen


def _resolve_ref(node, defs, seen: frozenset[str] = frozenset()):
    resolved, _ = _resolve_ref_seen(node, defs, seen)
    return resolved


def _allows_null(node, defs, seen: frozenset[str] = frozenset()) -> bool:
    resolved, next_seen = _resolve_ref_seen(node, defs, seen)
    if not isinstance(resolved, dict):
        return True
    if "const" in resolved:
        return resolved["const"] is None
    if isinstance(resolved.get("enum"), list):
        return None in resolved["enum"]
    typ = resolved.get("type")
    if typ == "null":
        return True
    if isinstance(typ, list):
        return "null" in typ
    if isinstance(typ, str):
        return False
    for combiner in ("anyOf", "oneOf"):
        branches = resolved.get(combiner)
        if isinstance(branches, list):
            return any(_allows_null(branch, defs, next_seen) for branch in branches)
    if isinstance(resolved.get("allOf"), list):
        return all(_allows_null(branch, defs, next_seen) for branch in resolved["allOf"])
    return True


def _uniform_default(values: list) -> object:
    if not values:
        return _NO_DEFAULT
    encoded = {json.dumps(val, sort_keys=True) for val in values}
    return values[0] if len(encoded) == 1 else _NO_DEFAULT


def _schema_property(node, keys: tuple[str, ...], defs, seen: frozenset[str] = frozenset()):
    """Resolve an unambiguous default along dotted `keys`, propagating `seen` to stop $ref cycles."""
    if node is False:
        return _IMPOSSIBLE
    resolved, next_seen = _resolve_ref_seen(node, defs, seen)
    if not isinstance(resolved, dict):
        return _NO_DEFAULT
    if not keys:
        if "default" in resolved:
            return resolved["default"]
        if isinstance(resolved.get("allOf"), list):
            branch_vals = [_schema_property(branch, (), defs, next_seen) for branch in resolved["allOf"]]
            if any(v is _IMPOSSIBLE for v in branch_vals):
                return _IMPOSSIBLE
            found = [v for v in branch_vals if v is not _NO_DEFAULT]
            if found:
                return _uniform_default(found)
        for combiner in ("anyOf", "oneOf"):
            branches = resolved.get(combiner)
            if isinstance(branches, list) and branches:
                branch_vals = [_schema_property(branch, (), defs, next_seen) for branch in branches]
                possible = [v for v in branch_vals if v is not _IMPOSSIBLE]
                if not possible:
                    return _IMPOSSIBLE
                if any(v is _NO_DEFAULT for v in possible):
                    return _NO_DEFAULT
                return _uniform_default(possible)
        return _NO_DEFAULT

    key, rest = keys[0], keys[1:]
    props = resolved.get("properties")
    if isinstance(props, dict) and key in props:
        val = _schema_property(props[key], rest, defs, frozenset())
        if val is not _NO_DEFAULT:
            return val
    if not rest:
        required = resolved.get("required")
        if isinstance(required, list) and key in required:
            prop = props.get(key) if isinstance(props, dict) else None
            if prop is None or not _allows_null(prop, defs, frozenset()):
                return _IMPOSSIBLE

    if isinstance(resolved.get("allOf"), list):
        branch_vals = [_schema_property(branch, keys, defs, next_seen) for branch in resolved["allOf"]]
        if any(v is _IMPOSSIBLE for v in branch_vals):
            return _IMPOSSIBLE
        found = [v for v in branch_vals if v is not _NO_DEFAULT]
        if found:
            return _uniform_default(found)

    for combiner in ("anyOf", "oneOf"):
        branches = resolved.get(combiner)
        if not isinstance(branches, list) or not branches:
            continue
        branch_vals = [_schema_property(branch, keys, defs, next_seen) for branch in branches]
        possible = [v for v in branch_vals if v is not _IMPOSSIBLE]
        if not possible:
            return _IMPOSSIBLE
        if any(v is _NO_DEFAULT for v in possible):
            return _NO_DEFAULT
        return _uniform_default(possible)
    return _NO_DEFAULT


def schema_default(schema, path):
    """Read a JSON Schema property default along a dotted path, resolving $defs/$ref."""
    if not isinstance(schema, dict) or not path:
        return None
    defs = schema.get("$defs") or schema.get("definitions") or {}
    val = _schema_property(schema, tuple(path.split(".")), defs, frozenset())
    return None if val in (_NO_DEFAULT, _IMPOSSIBLE) else val


class ReviewedCalls(HumanInTheLoopMiddleware):
    """Include the user's recorded decision in the result delivered to the model."""

    def __init__(self, store, turn_id, **options):
        super().__init__(**options)
        self.store, self.turn_id = store, turn_id

    async def awrap_tool_call(self, request, handler):
        result = await super().awrap_tool_call(request, handler)
        card = self.store.approval_for(self.turn_id, request.tool_call["id"])
        if card is None or not isinstance(result, ToolMessage):
            return result
        outcome = {"allowed": "The tool paused for approval. The user approved this call before it ran.",
                   "consumed": "The tool paused for approval. The user approved this call before it ran.",
                   "denied": "The tool paused for approval. The user declined this call; it did not run.",
                   "expired": "The tool waited for user approval. The request expired without execution.",
                   "interrupted": "The tool waited for user approval. The request was interrupted without execution."}
        receipt = {"whatHappened": outcome[card["state"]], "decision": card["decision"], "reason": card["reason"]}
        if isinstance(result.content, list):
            content = [{"type": "text", "text": json.dumps({"approval": receipt})}, *result.content]
        else:
            try:
                value = json.loads(result.content)
            except ValueError:
                value = result.content
            payload = {"result": value, "approval": receipt}
            if isinstance(value, dict) and "status" in value:
                # The graph uses the outer status to wait for an accepted background task.
                payload["status"] = value["status"]
            content = json.dumps(payload, ensure_ascii=False)
        return result.model_copy(update={"content": content})


class Reviews:
    def __init__(self, service, turn, catalog):
        self.service, self.turn, self.catalog = service, turn, catalog
        self.children = {}

    def operation(self, name, args):
        if name != "talyx_call_action":
            return name, args, FILE_EFFECTS.get(name, ["read"]), args.get("file_path") or args.get("path") or args.get("id")
        if not isinstance(args.get("name"), str) or not isinstance(args.get("input"), dict):
            raise ContractError("invalid_input", t("Give talyx_call_action an action name and an input object"))
        action, arguments = args["name"], args["input"]
        if action not in self.catalog:
            raise ContractError("unknown_capability", t("Read the catalog to find {action}", action=action))
        item = self.catalog[action]
        rule = item.get("effectBranches")
        if rule is None:
            return action, arguments, item["effects"], field(arguments, item["target"]) if item["target"] else None
        key = field(arguments, rule["path"])
        if key is None:
            key = schema_default(item.get("inputSchema"), rule["path"])
        branch = rule["branches"].get(key)
        if branch is None:
            raise ContractError("invalid_input", t("Choose a declared operation in {path}", path=rule['path']))
        target = field(arguments, branch["target"]) if branch.get("target") else None
        return action, arguments, branch["effects"], target

    def decision(self, name, args):
        action, _, effects, target = self.operation(name, args)
        return self.service.decision(self.turn, action, effects, target=target)

    def middleware(self):
        def when(request):
            call = request.tool_call
            if child := CHILD.get():
                self.children[call["id"]] = child["childRunId"]
            if self.service.store.approval_for(self.turn["id"], call["id"]) is not None:
                return True
            try:
                return self.decision(call["name"], call["args"]) == "ask"
            except ContractError:
                return False  # a malformed call never runs; the tool returns the error to the model to correct
        rule = {"when": when, "allowed_decisions": ["approve", "reject"]}
        return ReviewedCalls(self.service.store, self.turn["id"], interrupt_on={name: rule for name in ["talyx_call_action", *FILE_EFFECTS]},
                                       interrupt_mode="per_call")

    def sync(self, interrupts):
        store, turn = self.service.store, self.turn
        with store.transaction():
            mapping = {}
            for item in interrupts:
                value = item.value
                key = value["tool_call_id"]
                saved = store.approval_for(turn["id"], key)
                if saved is None:
                    action, args, effects, _ = self.operation(value["name"], value["args"])
                    saved = store.request_approval(turn["id"], key, key, action, args, proposal(effects),
                                                   child_run_id=self.children.get(key))
                mapping[item.id] = saved["id"]
            current = store.turn(turn["id"])
            store.save_turn({**current, "interrupts": mapping, "state": "waiting_approval" if mapping else "running"})
        return mapping

    @staticmethod
    def decisions(store, turn):
        result = {}
        consumed = {}
        for interrupt, identity in turn["interrupts"].items():
            card = store.approval(identity, turn["workspaceId"])
            if card["state"] == "allowed":
                result[interrupt] = {"type": "approve"}
            elif card["state"] == "consumed":
                consumed[interrupt] = {"type": "approve"}
            elif card["state"] in {"denied", "expired", "interrupted"}:
                result[interrupt] = {"type": "reject", "message": card["reason"] or "The user declined this action."}
        if result and consumed:
            result.update(consumed)
        return result
