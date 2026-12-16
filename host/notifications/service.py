"""Durable outbound notification channel queue, secret storage wrapper, and HTTP transport."""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiohttp
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.network import (
    NetworkConfigurationError,
    NetworkRouteChanged,
    proxy_fingerprint,
    system_client_session,
)

from ..secrets import MAX_BYTES
from .adapters import OutboundMessage, PreparedRequest, encoded, get_adapter, response_status

TERMINAL = {"sent", "failed", "unknown", "cancelled"}

__all__ = [
    "TERMINAL",
    "ChannelSecrets",
    "NotificationService",
    "delivery_error",
    "now",
    "send_http",
]


def now() -> str:
    return datetime.now(UTC).isoformat()


def delivery_error(code: str | None) -> str | None:
    if code == "unreachable":
        return t("Couldn't reach the channel. Check your network or proxy.")
    if code == "unconfirmed":
        return t("May have been delivered; no confirmation")
    if code == "refused":
        return t("The channel refused the message. Check its settings.")
    return None


async def send_http(
    url: str,
    payload: bytes | dict[str, Any],
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    fingerprint = proxy_fingerprint()
    body_bytes = payload if isinstance(payload, (bytes, bytearray)) else encoded(payload).encode("utf-8")
    request_headers: dict[str, str] = {}
    if headers:
        request_headers.update(headers)
    if not any(name.lower() == "content-type" for name in request_headers):
        request_headers["Content-Type"] = "application/json"

    async def post() -> tuple[int, Any]:
        async with system_client_session(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(
                url,
                data=body_bytes,
                headers=request_headers,
                allow_redirects=False,
            ) as response:
                try:
                    await response.content.readexactly(65_537)
                except asyncio.IncompleteReadError as exc:
                    raw = exc.partial
                else:
                    return response.status, None
                try:
                    result = json.loads(raw)
                except (ValueError, UnicodeError):
                    result = None
                return response.status, result

    from . import await_network_route as route_wait

    return await route_wait(post, fingerprint)


def _sender_accepts_headers(sender: Any) -> bool:
    try:
        params = list(inspect.signature(sender).parameters.values())
    except (TypeError, ValueError):
        return True
    positional = 0
    for param in params:
        if param.kind == inspect.Parameter.VAR_POSITIONAL:
            return True
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD):
            positional += 1
    return positional >= 3


class ChannelSecrets:
    """Channel credentials kept as the platform's own secrets."""

    def __init__(self, secrets):
        self.secrets = secrets

    def read_optional(self, ref: str) -> str | None:
        return self.secrets.read("platform", ref)

    def exists(self, ref: str) -> bool:
        return self.read_optional(ref) is not None

    def read(self, ref: str) -> str:
        value = self.read_optional(ref)
        if value is None:
            raise ContractError("secret_store_failed", t("The channel's credentials are missing; enter them again"))
        return value

    def write(self, ref: str, value: str) -> None:
        self.secrets.write("platform", ref, value)

    def delete(self, ref: str) -> None:
        self.secrets.write("platform", ref, None)


_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS channels (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, enabled INTEGER NOT NULL,
        revision INTEGER NOT NULL, settings TEXT NOT NULL, secret_ref TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS notifications (
        producer TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL,
        PRIMARY KEY(producer,id));
    CREATE TABLE IF NOT EXISTS deliveries (
        producer TEXT NOT NULL, notification_id TEXT NOT NULL, channel_id TEXT NOT NULL,
        channel_revision INTEGER NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL, error TEXT, truncated INTEGER NOT NULL,
        PRIMARY KEY(producer,notification_id,channel_id));
"""


class NotificationService:
    """The database and the credential store are reached on one thread of their own, never on the event loop."""

    def __init__(self, root: Path | str, secret_store: ChannelSecrets, *, sender=send_http):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.secrets, self.sender = secret_store, sender
        self._sender_accepts_headers = _sender_accepts_headers(sender)
        self.db = sqlite3.connect(self.root / "notifications.sqlite", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL;\n" + _SCHEMA_SQL)
        self.changed = asyncio.Event()      # a delivery is waiting to be sent
        self.progressed = asyncio.Event()   # a delivery's status changed
        self.thread = ThreadPoolExecutor(1, thread_name_prefix="notifications")
        self.worker = None
        self.closed = False

    async def _io(self, function, *args):
        return await asyncio.get_running_loop().run_in_executor(self.thread, function, *args)

    async def channels(self):
        return await self._io(self._channels)

    async def configure(self, args):
        return await self._io(self._configure, args)

    async def send(self, producer, args):
        result = await self._io(self._send, producer, args)
        self.changed.set()
        return result

    async def read_delivery(self, producer, notification_id):
        return await self._io(self._read_delivery, producer, notification_id)

    async def export_skeleton(self, dst: Path) -> None:
        """Write a clean standalone SQLite DB with non-secret channel definitions only (no delivery history or secrets)."""
        rows = await self._io(
            lambda: [
                (
                    row["id"],
                    row["kind"],
                    row["name"],
                    int(bool(row["enabled"])),
                    int(row["revision"]),
                    row["settings"],
                    row["secret_ref"],
                )
                for row in self.db.execute("SELECT * FROM channels ORDER BY id")
            ]
        )

        def _write() -> None:
            dst.parent.mkdir(parents=True, exist_ok=True)
            for target in (dst, *(Path(str(dst) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
                if target.exists():
                    target.unlink()
            conn = sqlite3.connect(str(dst))
            try:
                conn.executescript(_SCHEMA_SQL)
                with conn:
                    conn.executemany(
                        "INSERT INTO channels (id, kind, name, enabled, revision, settings, secret_ref) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        rows,
                    )
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.commit()
            finally:
                conn.close()
            for suffix in ("-wal", "-shm", "-journal"):
                sidecar = Path(str(dst) + suffix)
                if sidecar.exists():
                    sidecar.unlink()

        await asyncio.to_thread(_write)

    def _channels(self):
        result = []
        for row in self.db.execute("SELECT * FROM channels ORDER BY name,id"):
            raw_secret = self.secrets.read_optional(row["secret_ref"])
            configured = raw_secret is not None
            configured_credentials: list[str] = []
            if raw_secret is not None:
                try:
                    parsed = json.loads(raw_secret)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    configured_credentials = sorted(
                        str(key) for key, value in parsed.items() if value is not None and value != "" and value != {}
                    )
            last = self.db.execute(
                "SELECT * FROM deliveries WHERE channel_id=? ORDER BY updated_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            result.append({
                "id": row["id"],
                "kind": row["kind"],
                "name": row["name"],
                "enabled": bool(row["enabled"]),
                "revision": row["revision"],
                "settings": json.loads(row["settings"]),
                "configured": configured,
                "configuredCredentials": configured_credentials,
                "credentialMask": "••••" if configured else None,
                "lastDelivery": {
                    "producer": last["producer"],
                    "notificationId": last["notification_id"],
                    "status": last["status"],
                    "error": delivery_error(last["error"]),
                    "updatedAt": last["updated_at"],
                } if last else None,
            })
        return result

    def _configure(self, args):
        channel_id = args["channelId"]
        current = self.db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone() if channel_id else None
        if args["expectedRevision"] != (current["revision"] if current else None):
            raise ContractError("conflict", t("Notification channel changed"))
        if channel_id is not None and current is None:
            raise ContractError("not_found", t("Notification channel was deleted"))
        if args["operation"] == "delete":
            if current is None:
                raise ContractError("not_found", t("Notification channel does not exist"))
            with self.db:
                self._cancel_pending(channel_id)
                self.db.execute("DELETE FROM channels WHERE id=?", (channel_id,))
            self.secrets.delete(current["secret_ref"])
            return self._channels()
        if args["operation"] != "save":
            raise ContractError("invalid_input", t("Unknown channel configuration operation"))
        if not args["name"].strip():
            raise ContractError("invalid_input", t("Channel name is required"))
        adapter = get_adapter(args["kind"])
        settings = adapter.normalize_settings(args.get("settings", {}))
        submitted = args.get("credentials")
        clear_keys = args.get("clearCredentials") or []
        if not isinstance(clear_keys, list) or any(key not in adapter.optional_credentials for key in clear_keys):
            raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
        if current is not None and current["kind"] == args["kind"]:
            stored_raw = self.secrets.read_optional(current["secret_ref"])
            parsed_stored: dict[str, Any] | None = None
            if stored_raw is not None:
                try:
                    loaded = json.loads(stored_raw)
                except ValueError:
                    loaded = None
                if isinstance(loaded, dict):
                    parsed_stored = loaded
            if parsed_stored is not None:
                credentials = parsed_stored
            elif submitted is not None:
                credentials = {}
            else:
                raise ContractError("secret_store_failed", t("The channel's credentials are missing; enter them again"))
            if submitted:
                credentials = {**credentials, **submitted}
            for key in clear_keys:
                credentials.pop(key, None)
        elif submitted is not None:
            credentials = dict(submitted)
            for key in clear_keys:
                credentials.pop(key, None)
        else:
            raise ContractError("invalid_input", t("Channel credentials are required"))
        if "headers" in credentials and credentials["headers"] == {}:
            credentials.pop("headers")
        adapter.validate(settings, credentials)
        serialized_credentials = encoded(credentials)
        if len(serialized_credentials.encode("utf-8")) > MAX_BYTES:
            raise ContractError(
                "invalid_input",
                t("Channel credentials exceed the {limit}-byte limit", limit=MAX_BYTES),
            )
        channel_id = channel_id or uuid4().hex
        revision = current["revision"] + 1 if current else 1
        secret_ref = f"notifications/{channel_id}/{revision}"
        self.secrets.write(secret_ref, serialized_credentials)
        with self.db:
            self._cancel_pending(channel_id)
            self.db.execute(
                "INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?)",
                (channel_id, args["kind"], args["name"], int(args["enabled"]), revision, encoded(settings), secret_ref),
            )
        if current is not None:
            self.secrets.delete(current["secret_ref"])
        return self._channels()

    def _cancel_pending(self, channel_id):
        self.db.execute(
            "UPDATE deliveries SET status='cancelled',updated_at=?,error=? WHERE channel_id=? AND status='pending'",
            (now(), None, channel_id),
        )

    def _send(self, producer, args):
        if set(args) - {"notificationId", "channelIds", "title", "body", "navigation"}:
            raise ContractError("invalid_input", t("Notifications accept configured channel IDs, not destinations"))
        ids = args["channelIds"]
        if not ids or len(ids) != len(set(ids)):
            raise ContractError("invalid_input", t("Choose distinct configured notification channels"))
        payload = encoded(args)
        previous = self.db.execute(
            "SELECT body FROM notifications WHERE producer=? AND id=?",
            (producer, args["notificationId"]),
        ).fetchone()
        if previous is not None:
            if json.loads(previous["body"]) != args:
                raise ContractError("conflict", t("Notification ID already belongs to different content"))
            return self._read_delivery(producer, args["notificationId"])
        channels = []
        for channel_id in ids:
            channel = self.db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
            if channel is None or not channel["enabled"] or not self.secrets.exists(channel["secret_ref"]):
                raise ContractError(
                    "unavailable",
                    t("A selected notification channel is unavailable"),
                    {"channelId": channel_id},
                )
            channels.append(channel)
        timestamp = now()
        with self.db:
            self.db.execute("INSERT INTO notifications VALUES (?,?,?)", (producer, args["notificationId"], payload))
            self.db.executemany(
                "INSERT INTO deliveries VALUES (?,?,?,?,'pending',0,?,?,NULL,0)",
                [(producer, args["notificationId"], item["id"], item["revision"], timestamp, timestamp) for item in channels],
            )
        return self._read_delivery(producer, args["notificationId"])

    def _read_delivery(self, producer, notification_id):
        rows = list(self.db.execute(
            "SELECT * FROM deliveries WHERE producer=? AND notification_id=? ORDER BY channel_id",
            (producer, notification_id),
        ))
        if not rows:
            raise ContractError("not_found", t("Notification does not belong to this producer"))
        return {
            "producer": producer,
            "notificationId": notification_id,
            "deliveries": [
                {
                    "channelId": row["channel_id"],
                    "status": row["status"],
                    "attempts": row["attempts"],
                    "createdAt": row["created_at"],
                    "updatedAt": row["updated_at"],
                    "error": delivery_error(row["error"]),
                    "truncated": bool(row["truncated"]),
                }
                for row in rows
            ],
        }

    async def test(self, channel_id):
        """Send a test message and answer once its delivery ended, or as it stands after 25 s."""
        identity = uuid4().hex
        await self.send("platform", {
            "notificationId": identity,
            "channelIds": [channel_id],
            "title": t("TALYX test notification"),
            "body": t("Your notification channel is connected. Results will be delivered here."),
        })
        try:
            async with asyncio.timeout(25):
                while True:
                    self.progressed.clear()
                    result = await self.read_delivery("platform", identity)
                    if all(item["status"] in TERMINAL for item in result["deliveries"]):
                        return result
                    await self.progressed.wait()
        except TimeoutError:
            return await self.read_delivery("platform", identity)

    async def start(self):
        def unknown():
            with self.db:
                self.db.execute(
                    "UPDATE deliveries SET status='unknown',updated_at=?,error=? WHERE status='sending'",
                    (now(), "unconfirmed"),
                )
        await self._io(unknown)
        self.worker = asyncio.create_task(self._run(), name="notification-delivery")

    async def close(self):
        if self.closed:
            return
        self.closed = True
        if self.worker is not None:
            self.worker.cancel()
            try:
                await self.worker
            except asyncio.CancelledError:
                pass
        await self._io(self.db.close)
        self.thread.shutdown()

    async def _run(self):
        while not self.closed:
            self.changed.clear()
            rows = await self._io(lambda: list(self.db.execute(
                "SELECT * FROM deliveries WHERE status='pending' ORDER BY created_at LIMIT 4"
            )))
            if not rows:
                await self.changed.wait()
                continue
            await asyncio.gather(*(self._deliver(row) for row in rows))

    async def _status(self, key, status, error=None, *, truncated=False):
        def write():
            with self.db:
                self.db.execute(
                    "UPDATE deliveries SET status=?,updated_at=?,error=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                    (status, now(), error, int(truncated), *key),
                )
        await self._io(write)
        self.progressed.set()

    def _prepare(self, key, row, attempt) -> tuple[str, PreparedRequest] | None:
        """What to send for one attempt (and the delivery marked as sending), or None when the channel changed."""
        channel = self.db.execute("SELECT * FROM channels WHERE id=?", (row["channel_id"],)).fetchone()
        if channel is None or not channel["enabled"] or channel["revision"] != row["channel_revision"]:
            return None
        message = json.loads(self.db.execute(
            "SELECT body FROM notifications WHERE producer=? AND id=?",
            key[:2],
        ).fetchone()["body"])
        raw_credentials = self.secrets.read(channel["secret_ref"])
        try:
            credentials = json.loads(raw_credentials)
        except ValueError as exc:
            raise ContractError("secret_store_failed", t("The channel's credentials are missing; enter them again")) from exc
        if not isinstance(credentials, dict):
            raise ContractError("secret_store_failed", t("The channel's credentials are missing; enter them again"))
        adapter = get_adapter(channel["kind"])
        req = adapter.prepare(
            json.loads(channel["settings"]),
            credentials,
            OutboundMessage(
                producer=row["producer"],
                notification_id=row["notification_id"],
                title=message["title"],
                body=message["body"],
                timestamp=row["created_at"],
            ),
        )
        with self.db:
            self.db.execute(
                "UPDATE deliveries SET status='sending',attempts=?,updated_at=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                (attempt, now(), int(req.truncated), *key),
            )
        return channel["kind"], req

    async def _deliver(self, row):
        key = (row["producer"], row["notification_id"], row["channel_id"])
        truncated = False
        try:
            for attempt in range(row["attempts"] + 1, 4):
                prepared = await self._io(self._prepare, key, row, attempt)
                if prepared is None:
                    await self._status(key, "cancelled", None)
                    return
                kind, req = prepared
                truncated = req.truncated
                try:
                    if self._sender_accepts_headers:
                        status, result = await self.sender(req.url, req.body, req.headers)
                    else:
                        status, result = await self.sender(req.url, req.body)
                    state, error = response_status(kind, status, result)
                except (aiohttp.ClientConnectorError, aiohttp.ClientHttpProxyError):
                    state, error = "retry", "unreachable"
                except (TimeoutError, aiohttp.ClientError, NetworkRouteChanged):
                    state, error = "unknown", "unconfirmed"
                if state != "retry" or attempt == 3:
                    await self._status(key, "failed" if state == "retry" else state, error, truncated=truncated)
                    return
                await self._status(key, "pending", error, truncated=truncated)
                await asyncio.sleep(attempt)
        except (ContractError, NetworkConfigurationError) as error:
            await self._status(
                key,
                "failed",
                "refused" if isinstance(error, ContractError) else "unreachable",
                truncated=truncated,
            )
        except asyncio.CancelledError:
            # Stopping: what was being sent may have reached the channel, so it is recorded as unknown, never resent.
            def stopped():
                status = self.db.execute(
                    "SELECT status FROM deliveries WHERE producer=? AND notification_id=? AND channel_id=?",
                    key,
                ).fetchone()["status"]
                if status == "sending":
                    with self.db:
                        self.db.execute(
                            "UPDATE deliveries SET status='unknown',updated_at=?,error=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                            (now(), "unconfirmed", int(truncated), *key),
                        )
            self.thread.submit(stopped).result()
            raise
