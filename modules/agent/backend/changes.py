"""The conversation's change cards. Module owners keep their own restoration data."""

import asyncio
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlparse
from uuid import NAMESPACE_URL, uuid5

from talyx_sdk import ContractError
from talyx_sdk.atomic import read_bytes_shared, write_atomic
from talyx_sdk.i18n import t
from talyx_sdk.recycle import recycle_directory

from .store import encode

MAX_SNAPSHOT_BYTES = 10 * 1024 * 1024
OVERSIZED_PREFIX = "oversized:"
_RAW_ACTION_RE = re.compile(r"^[a-z][a-z0-9_-]*(?:\.[a-z0-9_-]+)+$", re.IGNORECASE)


def oversized_token(size: int, mtime_ns: int) -> str:
    """Metadata-only change token for files exceeding ``MAX_SNAPSHOT_BYTES`` (never read into memory)."""
    return f"{OVERSIZED_PREFIX}{size}:{mtime_ns}"


def is_oversized_token(value: str | bytes | None) -> bool:
    return isinstance(value, str) and value.startswith(OVERSIZED_PREFIX)


def is_raw_action_label(label: str) -> bool:
    return bool(_RAW_ACTION_RE.fullmatch(label.strip()))


def humanize_action(action: str) -> str:
    """Convert a technical action identifier (e.g. 'chart.add_to_watchlist') into a readable title."""
    text = action.strip()
    if not text:
        return text
    owner, sep, rest = text.partition(".")
    if not sep:
        pretty = text.replace("_", " ").strip()
        return pretty[0].upper() + pretty[1:] if pretty else text
    action_words = rest.replace(".", " ").replace("_", " ").strip()
    action_label = action_words[0].upper() + action_words[1:] if action_words else rest
    if owner.lower() == "platform":
        return action_label
    owner_words = owner.replace("_", " ").strip()
    owner_label = owner_words[0].upper() + owner_words[1:] if owner_words else owner
    return f"{owner_label} · {action_label}" if action_label else owner_label


class ScanSnapshot(dict):
    """Mapping of relative workspace path to digest, tracking files unreadable during the scan."""

    def __init__(self, mapping=(), *, unreadable=()):
        super().__init__(mapping)
        self.unreadable = set(unreadable)


def _path_from_uri(uri: str) -> Path:
    parsed = urlparse(uri)
    raw = unquote(parsed.path)
    if len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
        raw = raw[1:]
    return Path(raw)


class Changes:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.db = self.store.db
        self.recycler = recycle_directory
        self._run_locks: dict[str, asyncio.Lock] = {}
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS turn_changes (
                conversation TEXT NOT NULL, turn_id TEXT NOT NULL, call_id TEXT NOT NULL,
                owner TEXT NOT NULL, object_id TEXT, item TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0,
                changed REAL);
            CREATE INDEX IF NOT EXISTS turn_changes_owner ON turn_changes(conversation,owner,object_id);
            CREATE TABLE IF NOT EXISTS file_changes (
                call_id TEXT PRIMARY KEY, path TEXT NOT NULL, before BLOB, after BLOB);
            CREATE TABLE IF NOT EXISTS file_images (digest TEXT PRIMARY KEY, content BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS workspace_files (
                workspace TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL, modified INTEGER NOT NULL,
                digest TEXT NOT NULL, PRIMARY KEY(workspace,path));
            CREATE INDEX IF NOT EXISTS workspace_files_digest ON workspace_files(digest);
        """)

    def run_lock(self, workspace: str) -> asyncio.Lock:
        """Serialize workspace folder scans for concurrent run_python executions."""
        lock = self._run_locks.get(workspace)
        if lock is None:
            lock = asyncio.Lock()
            self._run_locks[workspace] = lock
        return lock

    @staticmethod
    def owner(action):
        if action in {"delete", "edit_file", "write_file"}:
            return "files"
        return "bots" if action.startswith("bot_") else action.partition(".")[0]

    def created(self, conversation, action, target):
        """Whether this chat, or any line of this bot, made the target and has not deleted it since."""
        if not isinstance(target, str):
            return False
        bot = conversation.get("botId")
        lines = ("SELECT id FROM conversations WHERE workspace=? AND json_extract(value,'$.botId')=?",
                 (conversation["workspaceId"], bot)) if bot else ("SELECT ?", (conversation["id"],))
        row = self.db.execute("SELECT json_extract(item,'$.kind') FROM turn_changes WHERE conversation IN (" + lines[0] + ") "
                              "AND owner=? AND object_id=? AND undone=0 AND json_extract(item,'$.kind') "
                              "IN ('created','deleted') ORDER BY rowid DESC LIMIT 1",
                              (*lines[1], self.owner(action), target)).fetchone()
        return row is not None and row[0] == "created"

    def add(self, turn, owner, item):
        self.db.execute("INSERT INTO turn_changes(conversation,turn_id,call_id,owner,object_id,item,changed) VALUES(?,?,?,?,?,?,?)",
                        (turn["conversationId"], turn["id"], item["callId"], owner, item["objectId"], encode(item), time.time()))

    async def collect(self, turn, action, call_id, *, record_empty=True):
        receipt = await self.service.ai_call(turn, "platform.changes.list", {"callIds": [call_id]})
        items = receipt["result"]
        with self.store.transaction():
            for item in items:
                self.add(turn, self.owner(action), {**item, "reversible": True})
            if not items and record_empty:
                self.add(turn, self.owner(action), {
                    "callId": call_id,
                    "objectId": None,
                    "action": action,
                    "label": humanize_action(action),
                    "openTarget": None,
                    "kind": "updated",
                    "reversible": False,
                })

    def keep(self, content):
        """A file's content, kept once by its digest."""
        if content is None or is_oversized_token(content):
            return content
        digest = hashlib.sha256(content).hexdigest()
        self.db.execute("INSERT OR IGNORE INTO file_images VALUES (?,?)", (digest, content))
        return digest

    def record_file(self, turn, call_id, virtual_path, path, before, after):
        with self.store.transaction():
            self._record_file(turn, call_id, virtual_path, path, self.keep(before), self.keep(after))

    def _record_file(self, turn, call_id, virtual_path, path, before, after):
        """One file a call created, changed or deleted, by the digests of its content before and after."""
        call_id = uuid5(NAMESPACE_URL, turn["id"] + ":" + call_id).hex
        reversible = not (is_oversized_token(before) or is_oversized_token(after))
        if reversible:
            self.db.execute("INSERT INTO file_changes VALUES (?,?,?,?)", (call_id, str(path), before, after))
        self.add(turn, "files", {"callId": call_id, "objectId": virtual_path, "label": path.name,
                                 "kind": "created" if before is None else "deleted" if after is None else "updated",
                                 "openTarget": None, "reversible": reversible})

    async def scan(self, workspace, root):
        """The workspace folder's files now, by path. Files <= 10 MiB keep their content digest across unchanged scans
        for one-click undo; files > 10 MiB are tracked strictly by (size, mtime_ns) without reading contents."""
        known = {row[0]: tuple(row[1:]) for row in self.db.execute(
            "SELECT path,size,modified,digest FROM workspace_files WHERE workspace=?", (workspace,))}

        def walk():
            found, contents, unreadable = {}, [], set()
            for path in root.rglob("*"):
                try:
                    name = path.relative_to(root).as_posix()
                    if not path.is_file():
                        continue
                    stat = path.stat()
                    if stat.st_size > MAX_SNAPSHOT_BYTES:
                        entry = (stat.st_size, stat.st_mtime_ns, oversized_token(stat.st_size, stat.st_mtime_ns))
                    else:
                        entry = known.get(name)
                        if entry is None or entry[:2] != (stat.st_size, stat.st_mtime_ns) or is_oversized_token(entry[2]):
                            content = path.read_bytes()
                            contents.append(content)
                            entry = (stat.st_size, stat.st_mtime_ns, hashlib.sha256(content).hexdigest())
                except FileNotFoundError:
                    continue  # removed meanwhile
                except PermissionError:
                    try:
                        name = path.relative_to(root).as_posix()
                    except ValueError:
                        continue
                    unreadable.add(name)
                    if name in known:
                        found[name] = known[name]
                    continue  # held open by another program: never treat as newly created
                found[name] = entry
            return found, contents, unreadable
        found, contents, unreadable = await asyncio.to_thread(walk)
        with self.store.transaction():
            for content in contents:
                self.keep(content)
            self.db.execute("DELETE FROM workspace_files WHERE workspace=?", (workspace,))
            self.db.executemany("INSERT INTO workspace_files VALUES (?,?,?,?,?)",
                                [(workspace, name, *entry) for name, entry in found.items()])
        return ScanSnapshot({name: entry[2] for name, entry in found.items()}, unreadable=unreadable)

    def forget_images(self):
        """Drop the contents that no change and no last scan of a workspace folder refers to."""
        self.db.execute("DELETE FROM file_images WHERE NOT EXISTS (SELECT 1 FROM file_changes WHERE before=digest OR after=digest) "
                        "AND NOT EXISTS (SELECT 1 FROM workspace_files w WHERE w.digest=file_images.digest)")

    def record_run(self, turn, call_id, root, before, after):
        """The files a code run created, changed or deleted in the workspace folder, one change each."""
        unreadable = getattr(before, "unreadable", set()) | getattr(after, "unreadable", set())
        with self.store.transaction():
            for name in sorted(before.keys() | after.keys()):
                if name in unreadable:
                    continue
                if before.get(name) != after.get(name):
                    self._record_file(turn, call_id + ":" + name, "/workspace/" + name, root / name,
                                      before.get(name), after.get(name))

    async def collect_run(self, turn, run_id):
        receipt = await self.service.ai_call(turn, "platform.changes.list", {"runId": run_id})
        with self.store.transaction():
            for item in receipt["result"]:
                owner = item["openTarget"]["module"] if isinstance(item.get("openTarget"), dict) and item["openTarget"].get("module") else item.get("module") or "code"
                self.add(turn, owner, {**item, "reversible": True})

    def card(self, turn):
        # A memory a bot remembered has its own "Remembered" line; only its run record lists it with the changes.
        rows = self.db.execute("SELECT owner,item,undone FROM turn_changes WHERE turn_id=? AND owner!='memory' ORDER BY rowid",
                               (turn["id"],)).fetchall()
        if rows:
            # One line per thing changed: a file written twice in the turn is one change, created if the turn made it.
            items, kinds, undone_by_key = {}, {}, {}
            for owner, raw, undone in rows:
                item = json.loads(raw)
                key = (owner, item["objectId"]) if item["objectId"] is not None else item["callId"]
                first, last = kinds.get(key, (item["kind"], item["kind"]))[0], item["kind"]
                kinds[key] = (first, last)
                items[key] = {**item, "kind": first if first == "created" else last if last == "deleted" else "updated",
                              "reversible": items[key]["reversible"] and item["reversible"] if key in items else item["reversible"]}
                if item["reversible"]:
                    undone_by_key[key] = undone_by_key.get(key, True) and bool(undone)
            shown = [item for key, item in items.items() if kinds[key] != ("created", "deleted")]
            reversible_keys = [key for key, item in items.items() if kinds[key] != ("created", "deleted") and item["reversible"]]
            self.service.runtime_card(turn, {"id": "changes_" + turn["id"], "type": "changes", "items": shown,
                                             "undone": bool(reversible_keys) and all(undone_by_key.get(key, False) for key in reversible_keys)})

    def _image_bytes(self, value):
        if isinstance(value, str):
            row = self.db.execute("SELECT content FROM file_images WHERE digest=?", (value,)).fetchone()
            return row[0] if row is not None else None
        return value

    @staticmethod
    def _read_existing(path: Path):
        if not path.is_file():
            return None
        try:
            stat = path.stat()
            if stat.st_size > MAX_SNAPSHOT_BYTES:
                return oversized_token(stat.st_size, stat.st_mtime_ns)
            return read_bytes_shared(path)
        except FileNotFoundError:
            return None

    async def _preserve_in_file_history(self, turn, file_path: Path):
        """Capture a user-modified file into Developer File History before AI undo overwrites or deletes it."""
        try:
            modules = await self.service.ctx.call("platform.modules.list", {})
            if not any(item.get("id") == "developer" and item.get("state") == "ready" for item in modules):
                return

            # Route through platform.ai.call with conversation=None: Agent intentionally does not list
            # developer in `requires` (so direct ctx.call("developer.*") is denied by Host), and omitting
            # the conversation keeps housekeeping calls off the finished turn.
            async def dev_call(action: str, arguments: dict):
                receipt = await self.service.ctx.call(
                    "platform.ai.call",
                    {
                        "workspaceId": turn["workspaceId"],
                        "action": action,
                        "input": arguments,
                        "client": "TALYX Agent",
                        "conversation": None,
                    },
                )
                return receipt.get("result") if isinstance(receipt, dict) else None

            resolved = file_path.resolve()
            match: tuple[int, str, Path] | None = None
            cursor = None
            while True:
                listing = await dev_call("developer.projects.list", {"cursor": cursor} if cursor else {})
                if not isinstance(listing, dict):
                    break
                for item in listing.get("projects") or ():
                    if not isinstance(item, dict) or not item.get("projectId") or not item.get("rootUri"):
                        continue
                    try:
                        root = _path_from_uri(item["rootUri"]).resolve()
                    except Exception:
                        continue
                    if resolved.is_relative_to(root):
                        depth = len(root.parts)
                        if match is None or depth > match[0]:
                            match = (depth, item["projectId"], root)
                cursor = listing.get("nextCursor")
                if not cursor:
                    break

            if match is None:
                ws_folder = await self.service.ctx.platform.workspace_folder(turn["workspaceId"])
                ws_root = Path(ws_folder).resolve() if ws_folder else None
                if ws_root is not None and resolved.is_relative_to(ws_root):
                    project = await dev_call("developer.projects.open", {"directory": str(ws_root)})
                    if isinstance(project, dict) and project.get("projectId") and project.get("rootUri"):
                        root = _path_from_uri(project["rootUri"]).resolve()
                        if resolved.is_relative_to(root):
                            match = (len(root.parts), project["projectId"], root)

            if match is None:
                return
            _, project_id, root = match
            relative = resolved.relative_to(root).as_posix()
            await dev_call("developer.projects.file_history", {"projectId": project_id, "path": relative})
        except (ContractError, OSError, ValueError):
            logging.getLogger("talyx.agent.changes").debug("Optional developer file_history sync skipped", exc_info=True)

    async def revert(self, workspace, conversation, turn_id, direction, *, since=0):
        self.store.conversation(conversation, workspace)
        turn = self.store.turn(turn_id)
        if turn["conversationId"] != conversation or direction not in {"undo", "redo"}:
            raise ContractError("invalid_input", t("Choose changes from this conversation and undo or redo"))
        undo = direction == "undo"
        irreversible_objects = {
            (row[0], row[1])
            for row in self.db.execute(
                "SELECT DISTINCT owner, object_id FROM turn_changes WHERE turn_id=? AND object_id IS NOT NULL "
                "AND json_extract(item,'$.reversible')=0",
                (turn_id,),
            ).fetchall()
        }
        rows = [
            (row[0], row[1])
            for row in self.db.execute(
                "SELECT DISTINCT call_id, owner, object_id FROM turn_changes WHERE turn_id=? AND undone=? "
                "AND changed>=? AND json_extract(item,'$.reversible')=1 ORDER BY rowid",
                (turn_id, int(not undo), since),
            ).fetchall()
            if (row[1], row[2]) not in irreversible_objects
        ]
        try:
            for call_id, owner in reversed(rows) if undo else rows:
                if owner == "files":
                    path_str, before, after = self.db.execute("SELECT path,before,after FROM file_changes WHERE call_id=?",
                                                              (call_id,)).fetchone()
                    file_path = Path(path_str)
                    before_bytes = self._image_bytes(before)
                    after_bytes = self._image_bytes(after)
                    if undo:
                        current_bytes = await asyncio.to_thread(self._read_existing, file_path)
                        user_modified = current_bytes is not None and current_bytes != after_bytes
                        if user_modified:
                            await self._preserve_in_file_history(turn, file_path)
                            if not is_oversized_token(current_bytes):
                                with self.store.transaction():
                                    new_after = self.keep(current_bytes)
                                    self.db.execute("UPDATE file_changes SET after=? WHERE call_id=?", (new_after, call_id))
                        if before_bytes is None:
                            if user_modified:
                                await asyncio.to_thread(self.recycler, file_path.resolve())
                            else:
                                await asyncio.to_thread(file_path.unlink, missing_ok=True)
                        else:
                            file_path.parent.mkdir(parents=True, exist_ok=True)
                            await asyncio.to_thread(write_atomic, file_path, before_bytes)
                    else:
                        if after_bytes is None:
                            await asyncio.to_thread(file_path.unlink, missing_ok=True)
                        else:
                            file_path.parent.mkdir(parents=True, exist_ok=True)
                            await asyncio.to_thread(write_atomic, file_path, after_bytes)
                elif owner == "bots":
                    self.service.bots.restore(workspace, call_id, direction)
                elif owner == "memory":
                    card = json.loads(self.db.execute("SELECT value FROM cards WHERE id=?", (call_id,)).fetchone()[0])
                    self.service.knowledge.memory_decision(turn, card, redo=not undo)
                else:
                    await self.service.ai_call(turn, "platform.changes.revert", {"callId": call_id, "direction": direction})
                with self.store.transaction():
                    self.db.execute("UPDATE turn_changes SET undone=? WHERE turn_id=? AND call_id=?", (undo, turn_id, call_id))
        finally:
            self.card(turn)
