"""Notifications: the user's push channels with durable, idempotent deliveries, and Windows toasts."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import mark, t
from talyx_sdk.network import (
    NetworkConfigurationError,
    NetworkRouteChanged,
    await_network_route,
    proxy_fingerprint,
    system_client_session,
)

__all__ = ["ChannelSecrets", "Toasts", "NotificationService"]
NOTE = "\n\n[Full result in TALYX]"
TERMINAL = {"sent", "failed", "unknown", "cancelled"}


def now():
    return datetime.now(UTC).isoformat()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def clipped(text, limit):
    return (text, False) if len(text) <= limit else (text[:limit - len(NOTE)] + NOTE, True)


def validate_channel(kind, settings, credentials):
    if kind == "telegram":
        if set(credentials) != {"token"} or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", credentials["token"]):
            raise ContractError("invalid_input", t("Enter a Telegram bot token"))
        if set(settings) != {"chatId"} or not isinstance(settings["chatId"], str) or not settings["chatId"].strip():
            raise ContractError("invalid_input", t("Telegram requires a chat ID"))
        return
    if kind not in {"feishu", "discord"} or settings:
        raise ContractError("invalid_input", t("Unsupported notification channel or settings"))
    if set(credentials) - ({"webhook", "secret"} if kind == "feishu" else {"webhook"}) or "webhook" not in credentials:
        raise ContractError("invalid_input", t("Enter the channel webhook"))
    url = urlsplit(credentials["webhook"])
    valid = url.scheme == "https" and not url.username and not url.password and not url.query and not url.fragment
    if kind == "feishu":
        valid = valid and url.netloc == "open.feishu.cn" and re.fullmatch(r"/open-apis/bot/v2/hook/[A-Za-z0-9-]+", url.path)
    else:
        valid = valid and url.netloc == "discord.com" and re.fullmatch(r"/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_.-]+", url.path)
    if not valid:
        raise ContractError("invalid_input", t("Use the official channel webhook URL without query parameters"))


def request_body(kind, settings, credentials, title, body):
    text = title + "\n\n" + body
    if kind == "telegram":
        text, truncated = clipped(text, 4096)
        return "https://api.telegram.org/bot" + credentials["token"] + "/sendMessage", {
            "chat_id": settings["chatId"], "text": text,
        }, truncated
    if kind == "discord":
        text, truncated = clipped(text, 2000)
        return credentials["webhook"] + "?wait=true", {"content": text, "allowed_mentions": {"parse": []}}, truncated
    payload = {"msg_type": "text", "content": {"text": text}}
    if "secret" in credentials and credentials["secret"]:
        timestamp = str(int(time.time()))
        signature = hmac.new((timestamp + "\n" + credentials["secret"]).encode(), b"", hashlib.sha256).digest()
        payload.update(timestamp=timestamp, sign=base64.b64encode(signature).decode())
    truncated = len(encoded(payload).encode("utf-8")) > 20_000
    if truncated:
        low, high = 0, len(text)
        while low < high:
            middle = (low + high + 1) // 2
            payload["content"]["text"] = text[:middle] + NOTE
            if len(encoded(payload).encode("utf-8")) <= 20_000:
                low = middle
            else:
                high = middle - 1
        payload["content"]["text"] = text[:low] + NOTE
    return credentials["webhook"], payload, truncated


async def send_http(url, payload):
    fingerprint = proxy_fingerprint()

    async def post():
        async with system_client_session(timeout=aiohttp.ClientTimeout(total=20)) as session:
            async with session.post(url, data=encoded(payload).encode("utf-8"),
                                    headers={"Content-Type": "application/json"},
                                    allow_redirects=False) as response:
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

    return await await_network_route(post, fingerprint)


def delivery_error(code):
    if code == "unreachable":
        return t("Couldn't reach the channel. Check your network or proxy.")
    if code == "unconfirmed":
        return t("May have been delivered; no confirmation")
    if code == "refused":
        return t("The channel refused the message. Check its settings.")
    return None


def response_status(kind, status, result):
    if status == 429:
        return "retry", "refused"
    if not 200 <= status < 300:
        return ("unknown" if status >= 500 else "failed"), ("unconfirmed" if status >= 500 else "refused")
    if not isinstance(result, dict):
        return "unknown", "unconfirmed"
    if kind == "telegram":
        if result.get("ok") is True and isinstance(result.get("result"), dict) and "message_id" in result["result"]:
            return "sent", None
        code = result.get("error_code")
        if type(code) is not int:
            return "unknown", "unconfirmed"
        return ("retry" if code == 429 else "failed"), "refused"
    if kind == "feishu":
        code = result.get("code")
        if type(code) is not int:
            return "unknown", "unconfirmed"
        if code == 0:
            return "sent", None
        return ("retry" if code == 11232 else "failed"), "refused"
    if isinstance(result.get("id"), str):
        return "sent", None
    return "unknown", "unconfirmed"


class Toasts:
    """Windows toasts; ``activate`` runs (on another thread) when the user clicks one."""

    def __init__(self) -> None:
        self.toaster = self.kind = self.audio_kind = self.audio_default = None
        self.error_type = ""
        self.reason = mark("Windows toasts are not available on this system")
        self._lock = asyncio.Lock()
        if sys.platform == "win32":
            try:
                module = importlib.import_module("windows_toasts")
                self.kind, self.toaster = module.Toast, module.WindowsToaster("TALYX")
                self.audio_kind, self.audio_default = module.ToastAudio, module.AudioSource.Default
            except ImportError:
                self.reason = mark("The Windows-Toasts package is not installed")
            except Exception as exc:  # noqa: BLE001 - the WinRT runtime itself may be missing
                self.reason = mark("Windows toasts are unavailable: {reason}")
                self.error_type = type(exc).__name__

    async def show(self, title: str, message: str, *, activate=None, silent: bool = False) -> None:
        if self.toaster is None:
            raise ContractError("unavailable", t(self.reason, reason=self.error_type))

        def deliver():
            last_error: OSError | None = None
            for attempt in range(4):
                toast = self.kind()
                toast.text_fields = [title, message]
                if silent and self.audio_kind is not None:
                    toast.audio = self.audio_kind(self.audio_default, silent=True)
                if activate is not None:
                    toast.on_activated = lambda _event: activate()
                try:
                    self.toaster.show_toast(toast)
                    return
                except OSError as exc:
                    # Windows WpnService wpndatabase.db SQLITE_CONSTRAINT_UNIQUE (-2018572269 / 0x87AF0013)
                    last_error = exc
                    if getattr(exc, "winerror", None) != -2018572269 or attempt == 3:
                        raise
                    time.sleep(0.05 * (attempt + 1))
            if last_error is not None:
                raise last_error

        async with self._lock:
            try:
                await asyncio.to_thread(deliver)
            except OSError as exc:
                raise ContractError("unavailable", t("Windows toasts are unavailable: {reason}", reason=str(exc))) from exc


class ChannelSecrets:
    """Channel credentials kept as the platform's own secrets."""

    def __init__(self, secrets):
        self.secrets = secrets

    def exists(self, ref):
        return self.secrets.read("platform", ref) is not None

    def read(self, ref):
        value = self.secrets.read("platform", ref)
        if value is None:
            raise ContractError("secret_store_failed", t("The channel's credentials are missing; enter them again"))
        return value

    def write(self, ref, value):
        self.secrets.write("platform", ref, value)

    def delete(self, ref):
        self.secrets.write("platform", ref, None)


class NotificationService:
    """The database and the credential store are reached on one thread of their own, never on the event loop."""

    def __init__(self, root, secret_store, *, sender=send_http):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.secrets, self.sender = secret_store, sender
        self.db = sqlite3.connect(self.root / "notifications.sqlite", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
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
        """)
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

    def _channels(self):
        result = []
        for row in self.db.execute("SELECT * FROM channels ORDER BY name,id"):
            configured = self.secrets.exists(row["secret_ref"])
            last = self.db.execute("SELECT * FROM deliveries WHERE channel_id=? ORDER BY updated_at DESC LIMIT 1", (row["id"],)).fetchone()
            result.append({"id": row["id"], "kind": row["kind"], "name": row["name"], "enabled": bool(row["enabled"]),
                           "revision": row["revision"], "settings": json.loads(row["settings"]),
                           "configured": configured, "credentialMask": "••••" if configured else None,
                           "lastDelivery": {"producer": last["producer"], "notificationId": last["notification_id"],
                                            "status": last["status"], "error": delivery_error(last["error"]), "updatedAt": last["updated_at"]} if last else None})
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
        if "credentials" in args:
            credentials = args["credentials"]
        elif current is not None:
            credentials = json.loads(self.secrets.read(current["secret_ref"]))
        else:
            raise ContractError("invalid_input", t("Channel credentials are required"))
        validate_channel(args["kind"], args["settings"], credentials)
        channel_id = channel_id or uuid4().hex
        revision = current["revision"] + 1 if current else 1
        secret_ref = f"notifications/{channel_id}/{revision}"
        self.secrets.write(secret_ref, encoded(credentials))
        with self.db:
            self._cancel_pending(channel_id)
            self.db.execute("INSERT OR REPLACE INTO channels VALUES (?,?,?,?,?,?,?)",
                            (channel_id, args["kind"], args["name"], int(args["enabled"]), revision,
                             encoded(args["settings"]), secret_ref))
        if current is not None:
            self.secrets.delete(current["secret_ref"])
        return self._channels()

    def _cancel_pending(self, channel_id):
        self.db.execute("UPDATE deliveries SET status='cancelled',updated_at=?,error=? WHERE channel_id=? AND status='pending'",
                        (now(), None, channel_id))

    def _send(self, producer, args):
        if set(args) - {"notificationId", "channelIds", "title", "body", "navigation"}:
            raise ContractError("invalid_input", t("Notifications accept configured channel IDs, not destinations"))
        ids = args["channelIds"]
        if not ids or len(ids) != len(set(ids)):
            raise ContractError("invalid_input", t("Choose distinct configured notification channels"))
        payload = encoded(args)
        previous = self.db.execute("SELECT body FROM notifications WHERE producer=? AND id=?",
                                   (producer, args["notificationId"])).fetchone()
        if previous is not None:
            if json.loads(previous["body"]) != args:
                raise ContractError("conflict", t("Notification ID already belongs to different content"))
            return self._read_delivery(producer, args["notificationId"])
        channels = []
        for channel_id in ids:
            channel = self.db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
            if channel is None or not channel["enabled"] or not self.secrets.exists(channel["secret_ref"]):
                raise ContractError("unavailable", t("A selected notification channel is unavailable"), {"channelId": channel_id})
            channels.append(channel)
        timestamp = now()
        with self.db:
            self.db.execute("INSERT INTO notifications VALUES (?,?,?)", (producer, args["notificationId"], payload))
            self.db.executemany("INSERT INTO deliveries VALUES (?,?,?,?,'pending',0,?,?,NULL,0)",
                               [(producer, args["notificationId"], item["id"], item["revision"], timestamp, timestamp) for item in channels])
        return self._read_delivery(producer, args["notificationId"])

    def _read_delivery(self, producer, notification_id):
        rows = list(self.db.execute("SELECT * FROM deliveries WHERE producer=? AND notification_id=? ORDER BY channel_id",
                                    (producer, notification_id)))
        if not rows:
            raise ContractError("not_found", t("Notification does not belong to this producer"))
        return {"producer": producer, "notificationId": notification_id, "deliveries": [
            {"channelId": row["channel_id"], "status": row["status"], "attempts": row["attempts"],
             "createdAt": row["created_at"], "updatedAt": row["updated_at"], "error": delivery_error(row["error"]),
             "truncated": bool(row["truncated"])} for row in rows]}

    async def test(self, channel_id):
        """Send a test message and answer once its delivery ended, or as it stands after 25 s."""
        identity = uuid4().hex
        await self.send("platform", {"notificationId": identity, "channelIds": [channel_id],
                                     "title": t("TALYX test notification"),
                                     "body": t("Your notification channel is connected. Results will be delivered here.")})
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
                self.db.execute("UPDATE deliveries SET status='unknown',updated_at=?,error=? WHERE status='sending'",
                                (now(), "unconfirmed"))
        await self._io(unknown)
        self.worker = asyncio.create_task(self._run(), name="notification-delivery")

    async def close(self):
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
                "SELECT * FROM deliveries WHERE status='pending' ORDER BY created_at LIMIT 4")))
            if not rows:
                await self.changed.wait()
                continue
            await asyncio.gather(*(self._deliver(row) for row in rows))

    async def _status(self, key, status, error=None, *, truncated=False):
        def write():
            with self.db:
                self.db.execute("UPDATE deliveries SET status=?,updated_at=?,error=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                                (status, now(), error, int(truncated), *key))
        await self._io(write)
        self.progressed.set()

    def _prepare(self, key, row, attempt):
        """What to send for one attempt (and the delivery marked as sending), or None when the channel changed."""
        channel = self.db.execute("SELECT * FROM channels WHERE id=?", (row["channel_id"],)).fetchone()
        if channel is None or not channel["enabled"] or channel["revision"] != row["channel_revision"]:
            return None
        message = json.loads(self.db.execute("SELECT body FROM notifications WHERE producer=? AND id=?", key[:2]).fetchone()["body"])
        credentials = json.loads(self.secrets.read(channel["secret_ref"]))
        url, payload, truncated = request_body(channel["kind"], json.loads(channel["settings"]), credentials,
                                               message["title"], message["body"])
        with self.db:
            self.db.execute("UPDATE deliveries SET status='sending',attempts=?,updated_at=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                            (attempt, now(), int(truncated), *key))
        return channel["kind"], url, payload, truncated

    async def _deliver(self, row):
        key = (row["producer"], row["notification_id"], row["channel_id"])
        truncated = False
        try:
            for attempt in range(row["attempts"] + 1, 4):
                prepared = await self._io(self._prepare, key, row, attempt)
                if prepared is None:
                    await self._status(key, "cancelled", None)
                    return
                kind, url, payload, truncated = prepared
                try:
                    status, result = await self.sender(url, payload)
                    state, error = response_status(kind, status, result)
                except aiohttp.ClientConnectorError:
                    state, error = "retry", "unreachable"
                except (TimeoutError, aiohttp.ClientConnectionError, aiohttp.ClientPayloadError, NetworkRouteChanged):
                    state, error = "unknown", "unconfirmed"
                if state != "retry" or attempt == 3:
                    await self._status(key, "failed" if state == "retry" else state, error, truncated=truncated)
                    return
                await self._status(key, "pending", error, truncated=truncated)
                await asyncio.sleep(attempt)
        except (ContractError, NetworkConfigurationError) as error:
            await self._status(key, "failed", "refused" if isinstance(error, ContractError) else "unreachable", truncated=truncated)
        except asyncio.CancelledError:
            # Stopping: what was being sent may have reached the channel, so it is recorded as unknown, never resent.
            def stopped():
                status = self.db.execute("SELECT status FROM deliveries WHERE producer=? AND notification_id=? AND channel_id=?", key).fetchone()["status"]
                if status == "sending":
                    with self.db:
                        self.db.execute("UPDATE deliveries SET status='unknown',updated_at=?,error=?,truncated=? WHERE producer=? AND notification_id=? AND channel_id=?",
                                        (now(), "unconfirmed", int(truncated), *key))
            self.thread.submit(stopped).result()
            raise
