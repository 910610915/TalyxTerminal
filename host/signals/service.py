"""Platform external signal service: inbound webhooks, outbound WS/SSE, persistence, and live streams."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import re
import secrets
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from ..secrets import MAX_BYTES, Secrets, redact_text
from .inbound import encode_json_item, handle_webhook_request, prepare_signal_items
from .models import (
    AI_PAGE_BUDGET_CHARS,
    CHANNEL_KINDS,
    DEFAULT_HEADER_NAME,
    DEFAULT_HMAC_HEADER_NAME,
    DEFAULT_SECRET_FIELD,
    TokenBucketLimiter,
    generate_webhook_secret,
    normalize_channel_config,
    secret_key,
    validate_i64,
)
from .outbound import OutboundManager, probe_outbound_channel
from .store import SignalStore

_STREAM_QUEUE_MAX = 2_000
_PROBE_NONCE_TTL = 10.0
_QUERY_TOKEN_RE = re.compile(r"([?&]token=)[^&\s'\"`]+", re.IGNORECASE)


class SignalSecrets:
    """External signal channel secrets stored under the platform namespace."""

    def __init__(self, secrets_store: Secrets):
        self.secrets = secrets_store

    def read(self, channel_id: str) -> str | None:
        return self.secrets.read("platform", secret_key(channel_id))

    def exists(self, channel_id: str) -> bool:
        return self.read(channel_id) is not None

    def validate(self, value: str) -> None:
        encoded = value.encode("utf-8")
        if not encoded or len(encoded) > MAX_BYTES:
            raise ContractError("invalid_input", t("A secret is 1 to {MAX_BYTES} bytes", MAX_BYTES=MAX_BYTES))

    def write(self, channel_id: str, value: str | None) -> None:
        if value is not None:
            self.validate(value)
        self.secrets.write("platform", secret_key(channel_id), value)

    def known_values(self) -> list[str]:
        return self.secrets.known_values("platform")


class SignalService:
    """Manages external signal channels, inbound webhook ingestion, outbound subscriptions, and live streams."""

    def __init__(
        self,
        root: Path | str,
        secrets_store: SignalSecrets,
        *,
        host_port: Callable[[], int | None],
        signal_port: Callable[[], int | None] | None = None,
        listener_status: Callable[[], dict[str, Any]] | None = None,
        redactor: Callable[[str], str] | None = None,
        initial_backoff: float = 1.0,
        max_backoff: float = 30.0,
        route_poll_seconds: float = 0.5,
    ):
        self.store = SignalStore(root)
        self.secrets = secrets_store
        self._host_port = host_port
        self._signal_port_fn = signal_port or host_port
        self._listener_status_fn = listener_status
        self._redactor = redactor or (lambda text: redact_text(text, self.secrets.known_values()))
        self.limiter = TokenBucketLimiter()
        self.preauth_limiter = TokenBucketLimiter()
        self._runtime_state: dict[str, tuple[str, str | None]] = {}
        self._webhook_meta: dict[str, dict[str, Any]] = {}
        self._webhook_meta_loaded = False
        self._probe_nonces: dict[str, tuple[str, float]] = {}
        self._event_listeners: set[tuple[str | None, asyncio.Queue]] = set()
        self._change_listeners: set[asyncio.Queue] = set()
        self._outbound = OutboundManager(
            host_port_fn=self._blocked_ports,
            read_secret=lambda cid: asyncio.to_thread(self.secrets.read, cid),
            on_message=self._ingest_outbound_message,
            on_last_event_id=self._persist_last_event_id,
            on_state=self._outbound_state_changed,
            redactor=self._redactor,
            initial_backoff=initial_backoff,
            max_backoff=max_backoff,
            route_poll_seconds=route_poll_seconds,
        )
        self._started = False

    def _blocked_ports(self) -> tuple[int, ...]:
        ports: list[int] = []
        main_p = self._host_port()
        if main_p is not None and main_p > 0:
            ports.append(main_p)
        sig_p = self._signal_port_fn()
        if sig_p is not None and sig_p > 0 and sig_p not in ports:
            ports.append(sig_p)
        return tuple(ports)

    def _listener_info(self) -> dict[str, Any]:
        if self._listener_status_fn is not None:
            return dict(self._listener_status_fn())
        port = self._signal_port_fn()
        return {
            "configuredPort": port or 8752,
            "boundPort": port,
            "state": "listening" if port else "stopped",
            "problem": None,
        }

    def _redact(self, text: str) -> str:
        return self._redactor(text)

    def _webhook_url(self, channel_id: str, auth_mode: str = "header") -> str | None:
        info = self._listener_info()
        if info.get("state") == "port_conflict":
            return None
        port = info.get("boundPort") or info.get("configuredPort") or self._host_port() or 8752
        base = f"http://127.0.0.1:{port}/hooks/signals/{channel_id}"
        if auth_mode == "query_token":
            return f"{base}?token=<secret>"
        return base

    def _get_cached_webhook(self, channel_id: str) -> dict[str, Any] | None:
        if not self._webhook_meta_loaded:
            return None
        return self._webhook_meta.get(channel_id)

    def _sync_webhook_cache_row(self, row: dict[str, Any] | None, channel_id: str) -> None:
        if row is not None and row.get("kind") == "webhook":
            self._webhook_meta[channel_id] = row
        else:
            self._webhook_meta.pop(channel_id, None)

    def _register_probe_nonce(self, channel_id: str) -> str:
        now = time.monotonic()
        expired = [k for k, (_, exp) in self._probe_nonces.items() if exp <= now]
        for k in expired:
            self._probe_nonces.pop(k, None)
        nonce = secrets.token_hex(16)
        self._probe_nonces[nonce] = (channel_id, now + _PROBE_NONCE_TTL)
        return nonce

    def _has_pending_probe(self, nonce: str | None, channel_id: str) -> bool:
        if not nonce:
            return False
        entry = self._probe_nonces.get(nonce)
        if entry is None:
            return False
        target_cid, expires = entry
        if time.monotonic() > expires:
            self._probe_nonces.pop(nonce, None)
            return False
        return target_cid == channel_id

    def _consume_probe_nonce(self, nonce: str | None, channel_id: str) -> bool:
        if not self._has_pending_probe(nonce, channel_id):
            return False
        assert nonce is not None
        self._probe_nonces.pop(nonce, None)
        return True

    def notify_network_changed(self) -> None:
        self._outbound.notify_network_changed()

    async def notify_listener_changed(self) -> None:
        rows = await self.store.io(self._list_rows_with_secrets_sync)
        for row, has_secret in rows:
            if row["kind"] == "webhook":
                projected = self._project_channel(row, has_secret=has_secret)
                self._broadcast_change("updated", row["channelId"], projected)

    def _project_channel(self, row: dict[str, Any], *, has_secret: bool) -> dict[str, Any]:
        channel_id = row["channelId"]
        kind = row["kind"]
        enabled = row["enabled"]
        config = row["config"]
        auth_mode = config.get("authMode", "header" if kind == "webhook" else "none")
        listener = self._listener_info() if kind == "webhook" else None
        if not enabled:
            state, problem = "disabled", None
        elif kind == "webhook":
            if listener is not None and listener.get("state") == "port_conflict":
                state, problem = "error", listener.get("problem")
            elif not has_secret:
                state, problem = "error", t("Channel secret is missing; rotate it in settings")
            else:
                state, problem = "listening", None
        else:
            state, problem = self._runtime_state.get(channel_id, ("connecting", None))
        configured = has_secret if (kind == "webhook" or auth_mode != "none") else True
        header_name = config.get("headerName") if kind == "webhook" else config.get("authHeaderName")
        return {
            "channelId": channel_id,
            "name": row["name"],
            "kind": kind,
            "enabled": enabled,
            "state": state,
            "problem": problem,
            "lastReceivedAt": row["lastReceivedAt"],
            "configured": configured,
            "hasSecret": has_secret,
            "webhookUrl": self._webhook_url(channel_id, auth_mode) if kind == "webhook" else None,
            "authMode": auth_mode,
            "headerName": header_name,
            "secretField": config.get("secretField") if (kind == "webhook" and auth_mode == "body_secret") else None,
            "dedupMode": config.get("dedupMode", "header_only"),
            "rateLimitPerMin": config.get("rateLimitPerMin") if kind == "webhook" else None,
            "url": config.get("url") if kind != "webhook" else None,
            "headers": dict(config.get("headers") or {}) if kind != "webhook" else {},
            "subscribeMessage": config.get("subscribeMessage") if kind == "websocket" else None,
            "lastEventId": row["lastEventId"] if kind == "sse" else None,
            "createdAt": row["createdAt"],
            "updatedAt": row["updatedAt"],
            "revision": row["revision"],
        }

    def _list_rows_with_secrets_sync(self) -> list[tuple[dict[str, Any], bool]]:
        rows = self.store.list_channels()
        return [(row, self.secrets.exists(row["channelId"])) for row in rows]

    def _get_row_with_secret_sync(self, channel_id: str) -> tuple[dict[str, Any], bool] | None:
        row = self.store.get_channel(channel_id)
        if row is None:
            return None
        return row, self.secrets.exists(channel_id)

    def _project_rows(self, rows: list[tuple[dict[str, Any], bool]]) -> list[dict[str, Any]]:
        return [self._project_channel(row, has_secret=has_secret) for row, has_secret in rows]

    async def start(self) -> None:
        self._started = True
        await self.store.io(self.store.sweep_all)
        rows_with_secrets = await self.store.io(self._list_rows_with_secrets_sync)
        self._webhook_meta = {
            row["channelId"]: row for row, _ in rows_with_secrets if row["kind"] == "webhook"
        }
        self._webhook_meta_loaded = True
        for row, has_secret in rows_with_secrets:
            if row["kind"] in ("websocket", "sse") and row["enabled"]:
                auth_mode = row["config"].get("authMode", "none")
                if auth_mode != "none" and not has_secret:
                    self._runtime_state[row["channelId"]] = (
                        "error",
                        t("Channel secret is missing; update it in settings"),
                    )
                    continue
                self._outbound.sync(row)

    async def close(self) -> None:
        self._started = False
        self._probe_nonces.clear()
        await self._outbound.close()
        await self.store.close()

    # ── public contract actions ──────────────────────────────────────────

    async def status(self) -> dict[str, Any]:
        rows = await self.store.io(self.store.list_channels)
        has_enabled_webhooks = any(r["kind"] == "webhook" and r["enabled"] for r in rows)
        info = self._listener_info()
        return {
            "configuredPort": int(info.get("configuredPort") or 8752),
            "boundPort": info.get("boundPort"),
            "state": info.get("state") or "stopped",
            "problem": info.get("problem"),
            "hasEnabledWebhooks": has_enabled_webhooks,
        }

    async def channels(self, *, is_ai: bool = False) -> list[dict[str, Any]]:
        rows = await self.store.io(self._list_rows_with_secrets_sync)
        projected = self._project_rows(rows)
        if is_ai and len(orjson.dumps(projected).decode("utf-8")) > AI_PAGE_BUDGET_CHARS:
            trimmed: list[dict[str, Any]] = []
            for item in projected:
                copy = dict(item)
                if copy.get("headers"):
                    copy["headers"] = {}
                sub_msg = copy.get("subscribeMessage")
                if isinstance(sub_msg, str) and len(sub_msg) > 120:
                    copy["subscribeMessage"] = sub_msg[:120] + "…"
                trimmed.append(copy)
            projected = trimmed
        return projected

    async def configure(self, args: dict[str, Any]) -> dict[str, Any]:
        operation = args["operation"]
        if operation == "create":
            return await self._create_channel(args)
        if operation == "update":
            return await self._update_channel(args)
        if operation == "rotate_secret":
            return await self._rotate_secret(args)
        if operation == "delete":
            return await self._delete_channel(args)
        if operation == "clear_records":
            return await self._clear_records(args)
        raise ContractError("invalid_input", t("Unsupported signal channel operation"))

    async def _create_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        name = (args.get("name") or "").strip()
        if not name or len(name) > 80:
            raise ContractError("invalid_input", t("Channel name must be 1 to 80 characters"))
        kind = args.get("kind")
        if kind not in CHANNEL_KINDS:
            raise ContractError("invalid_input", t("Unsupported signal channel kind"))
        enabled = True if args.get("enabled") is None else bool(args["enabled"])
        config = normalize_channel_config(kind, args)
        submitted_secret = args.get("secret")
        if kind == "webhook":
            secret_value = submitted_secret if (isinstance(submitted_secret, str) and submitted_secret) else generate_webhook_secret()
            returned_secret: str | None = secret_value
        else:
            if config["authMode"] != "none" and not (isinstance(submitted_secret, str) and submitted_secret):
                raise ContractError("invalid_input", t("Authentication secret is required for this mode"))
            secret_value = submitted_secret if config["authMode"] != "none" else None
            returned_secret = None

        if secret_value is not None:
            self.secrets.validate(secret_value)

        def _write():
            row = self.store.create_channel(name=name, kind=kind, enabled=enabled, config=config)
            if secret_value is not None:
                try:
                    self.secrets.write(row["channelId"], secret_value)
                except BaseException:
                    self.store.delete_channel(row["channelId"])
                    raise
            self.store.append_audit(
                channel_id=row["channelId"],
                channel_name=row["name"],
                direction="system",
                outcome="info",
                code="channel_created",
                detail=f"Created {kind} channel",
            )
            return row, self._list_rows_with_secrets_sync()

        row, rows_with_secrets = await self.store.io(_write)
        self._sync_webhook_cache_row(row, row["channelId"])
        if self._started and kind in ("websocket", "sse") and enabled:
            self._outbound.sync(row)
        projected = self._project_channel(row, has_secret=secret_value is not None)
        all_channels = self._project_rows(rows_with_secrets)
        self._broadcast_change("created", row["channelId"], projected)
        return {"channel": projected, "channels": all_channels, "secret": returned_secret}

    async def _update_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = args.get("channelId")
        if not channel_id:
            raise ContractError("invalid_input", t("Channel ID is required"))

        def _update():
            current = self.store.get_channel(channel_id)
            if current is None:
                raise ContractError("not_found", t("Signal channel was not found"))
            if args.get("kind") is not None and args["kind"] != current["kind"]:
                raise ContractError("invalid_input", t("Channel kind cannot be changed after creation"))
            name = current["name"] if args.get("name") is None else args["name"].strip()
            if not name or len(name) > 80:
                raise ContractError("invalid_input", t("Channel name must be 1 to 80 characters"))
            enabled = current["enabled"] if args.get("enabled") is None else bool(args["enabled"])
            config = normalize_channel_config(current["kind"], args, existing=current["config"])
            submitted_secret = args.get("secret")
            has_new_secret = isinstance(submitted_secret, str) and bool(submitted_secret)
            clear_secret = bool(args.get("clearSecret", False)) and not has_new_secret
            has_existing_secret = self.secrets.exists(channel_id)
            secret_op: tuple[str, str | None] | None = None
            if current["kind"] != "webhook":
                if clear_secret and config["authMode"] != "none":
                    raise ContractError(
                        "invalid_input",
                        t("Cannot clear secret while authentication is enabled; switch authentication to None or provide a new secret."),
                    )
                if config["authMode"] == "none":
                    secret_op = ("clear", None)
                    has_secret = False
                elif has_new_secret:
                    self.secrets.validate(submitted_secret)
                    secret_op = ("set", submitted_secret)
                    has_secret = True
                elif has_existing_secret:
                    has_secret = True
                elif not enabled:
                    has_secret = False
                else:
                    raise ContractError("invalid_input", t("Authentication secret is required for this mode"))
            else:
                if has_new_secret:
                    self.secrets.validate(submitted_secret)
                    secret_op = ("set", submitted_secret)
                    has_secret = True
                else:
                    has_secret = has_existing_secret
            reset_cursor = (
                current["kind"] == "sse"
                and config.get("url") != current["config"].get("url")
            )
            # Commit SQLite first so duplicate-name conflicts never mutate Credential Manager.
            updated = self.store.update_channel(
                channel_id,
                name=name,
                enabled=enabled,
                config=config,
                reset_last_event_id=reset_cursor,
            )
            if secret_op is not None:
                try:
                    self.secrets.write(channel_id, secret_op[1])
                except BaseException:
                    self.store.restore_channel(current)
                    raise
            self.store.append_audit(
                channel_id=channel_id,
                channel_name=updated["name"],
                direction="system",
                outcome="info",
                code="channel_updated",
                detail="Channel settings updated",
            )
            secret_changed = secret_op is not None
            return current, updated, has_secret, secret_changed, self._list_rows_with_secrets_sync()

        previous, updated, has_secret, secret_changed, rows_with_secrets = await self.store.io(_update)
        self._sync_webhook_cache_row(updated, channel_id)
        if not updated["enabled"]:
            self._runtime_state.pop(channel_id, None)
            self._outbound.stop_channel(channel_id)
            if previous["enabled"]:
                self._notify_channel_control(channel_id, "channel_disabled")
        elif self._started and updated["kind"] in ("websocket", "sse"):
            needs_restart = (
                not previous["enabled"]
                or previous["config"] != updated["config"]
                or secret_changed
                or not self._outbound.is_running(channel_id)
            )
            if needs_restart:
                self._runtime_state.pop(channel_id, None)
                self._outbound.sync(updated)
        projected = self._project_channel(updated, has_secret=has_secret)
        all_channels = self._project_rows(rows_with_secrets)
        self._broadcast_change("updated", channel_id, projected)
        return {"channel": projected, "channels": all_channels, "secret": None}

    async def _rotate_secret(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = args.get("channelId")
        if not channel_id:
            raise ContractError("invalid_input", t("Channel ID is required"))
        submitted_secret = args.get("secret")
        if isinstance(submitted_secret, str) and submitted_secret:
            self.secrets.validate(submitted_secret)

        def _rotate():
            current = self.store.get_channel(channel_id)
            if current is None:
                raise ContractError("not_found", t("Signal channel was not found"))
            if current["kind"] != "webhook":
                raise ContractError("invalid_input", t("Secret rotation is only supported for inbound webhook channels"))
            new_secret = submitted_secret if (isinstance(submitted_secret, str) and submitted_secret) else generate_webhook_secret()
            self.secrets.write(channel_id, new_secret)
            updated = self.store.bump_revision(channel_id)
            self.store.append_audit(
                channel_id=channel_id,
                channel_name=updated["name"],
                direction="system",
                outcome="info",
                code="secret_rotated",
                detail="Rotated inbound webhook secret",
            )
            return updated, new_secret, self._list_rows_with_secrets_sync()

        updated, new_secret, rows_with_secrets = await self.store.io(_rotate)
        self._sync_webhook_cache_row(updated, channel_id)
        projected = self._project_channel(updated, has_secret=True)
        all_channels = self._project_rows(rows_with_secrets)
        self._broadcast_change("updated", channel_id, projected)
        return {"channel": projected, "channels": all_channels, "secret": new_secret}

    async def _clear_records(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = args.get("channelId")
        if not channel_id:
            raise ContractError("invalid_input", t("Channel ID is required"))

        def _clear():
            current = self.store.get_channel(channel_id)
            if current is None:
                raise ContractError("not_found", t("Signal channel was not found"))
            cleared = self.store.clear_channel_records(channel_id)
            updated = self.store.bump_revision(channel_id)
            has_secret = self.secrets.exists(channel_id)
            self.store.append_audit(
                channel_id=channel_id,
                channel_name=updated["name"],
                direction="system",
                outcome="info",
                code="records_cleared",
                detail=f"Cleared {cleared} stored signal(s)",
            )
            return updated, has_secret, cleared, self._list_rows_with_secrets_sync()

        updated, has_secret, cleared, rows_with_secrets = await self.store.io(_clear)
        self._sync_webhook_cache_row(updated, channel_id)
        projected = self._project_channel(updated, has_secret=has_secret)
        all_channels = self._project_rows(rows_with_secrets)
        self._broadcast_change("updated", channel_id, projected)
        return {"channel": projected, "channels": all_channels, "secret": None, "clearedCount": cleared}

    async def _delete_channel(self, args: dict[str, Any]) -> dict[str, Any]:
        channel_id = args.get("channelId")
        if not channel_id:
            raise ContractError("invalid_input", t("Channel ID is required"))

        def _delete():
            deleted = self.store.delete_channel(channel_id)
            if deleted is None:
                raise ContractError("not_found", t("Signal channel was not found"))
            self.secrets.write(channel_id, None)
            self.store.append_audit(
                channel_id=channel_id,
                channel_name=deleted["name"],
                direction="system",
                outcome="info",
                code="channel_deleted",
                detail="Deleted signal channel",
            )
            return deleted, self._list_rows_with_secrets_sync()

        _, rows_with_secrets = await self.store.io(_delete)
        self._webhook_meta.pop(channel_id, None)
        self._outbound.stop_channel(channel_id)
        self._runtime_state.pop(channel_id, None)
        self.limiter.reset(channel_id)
        self.preauth_limiter.reset(channel_id)
        all_channels = self._project_rows(rows_with_secrets)
        self._notify_channel_control(channel_id, "channel_deleted")
        self._broadcast_change("deleted", channel_id, None)
        return {"channel": None, "channels": all_channels, "secret": None}

    async def test(self, channel_id: str) -> dict[str, Any]:
        row = await self.store.io(self.store.get_channel, channel_id)
        if row is None:
            raise ContractError("not_found", t("Signal channel was not found"))
        kind = row["kind"]
        config = row["config"]
        if kind == "webhook":
            if not row["enabled"]:
                return {
                    "ok": False,
                    "channelId": channel_id,
                    "kind": kind,
                    "latencyMs": None,
                    "status": None,
                    "signalId": None,
                    "seq": None,
                    "message": t("Signal channel is disabled"),
                }
            listener = self._listener_info()
            bound_port = listener.get("boundPort")
            if listener.get("state") != "listening" or not bound_port:
                msg = listener.get("problem") or t("Signal webhook listener is not running")
                await self.store.io(
                    self.store.append_audit,
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="inbound",
                    outcome="error",
                    code="listener_unavailable",
                    detail=self._redact(msg),
                )
                return {
                    "ok": False,
                    "channelId": channel_id,
                    "kind": kind,
                    "latencyMs": None,
                    "status": None,
                    "signalId": None,
                    "seq": None,
                    "message": msg,
                }
            stored_secret = await asyncio.to_thread(self.secrets.read, channel_id)
            if not stored_secret:
                msg = t("Channel secret is missing; rotate it in settings")
                await self.store.io(
                    self.store.append_audit,
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="inbound",
                    outcome="rejected",
                    code="secret_missing",
                    detail="Channel secret is missing in credential store",
                    status_code=503,
                )
                return {
                    "ok": False,
                    "channelId": channel_id,
                    "kind": kind,
                    "latencyMs": None,
                    "status": 503,
                    "signalId": None,
                    "seq": None,
                    "message": msg,
                }
            nonce = self._register_probe_nonce(channel_id)
            auth_mode = config.get("authMode", "header")
            url = f"http://127.0.0.1:{bound_port}/hooks/signals/{channel_id}"
            req_headers: dict[str, str] = {"X-Talyx-Probe-Nonce": nonce}
            if auth_mode == "body_secret":
                secret_field = config.get("secretField") or DEFAULT_SECRET_FIELD
                raw_body = orjson.dumps({"probe": True, secret_field: stored_secret})
                req_headers["Content-Type"] = "text/plain; charset=utf-8"
            else:
                raw_body = b'{"probe":true}'
                req_headers["Content-Type"] = "application/json"
                if auth_mode == "bearer":
                    req_headers["Authorization"] = f"Bearer {stored_secret}"
                elif auth_mode == "header":
                    req_headers[config.get("headerName") or DEFAULT_HEADER_NAME] = stored_secret
                elif auth_mode == "hmac_sha256":
                    sig = hmac.new(stored_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
                    req_headers[config.get("headerName") or DEFAULT_HMAC_HEADER_NAME] = f"sha256={sig}"
                elif auth_mode == "query_token":
                    url = f"{url}?token={quote(stored_secret, safe='')}"
            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=5.0) as client:
                    response = await client.post(url, content=raw_body, headers=req_headers)
                latency_ms = max(1, int((time.perf_counter() - started) * 1000))
                if response.status_code == 200:
                    return {
                        "ok": True,
                        "channelId": channel_id,
                        "kind": kind,
                        "latencyMs": latency_ms,
                        "status": 200,
                        "signalId": None,
                        "seq": None,
                        "message": t("Webhook endpoint and credentials verified ({ms} ms)", ms=latency_ms),
                    }
                return {
                    "ok": False,
                    "channelId": channel_id,
                    "kind": kind,
                    "latencyMs": latency_ms,
                    "status": response.status_code,
                    "signalId": None,
                    "seq": None,
                    "message": t("Webhook probe failed with HTTP {status}", status=response.status_code),
                }
            except (httpx.HTTPError, OSError, TimeoutError) as exc:
                raw_detail = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", str(exc))
                if stored_secret:
                    encoded_secret = quote(stored_secret, safe="")
                    if encoded_secret:
                        raw_detail = raw_detail.replace(encoded_secret, "[REDACTED]")
                    raw_detail = raw_detail.replace(stored_secret, "[REDACTED]")
                detail = self._redact(raw_detail) or t("Webhook probe failed")
                return {
                    "ok": False,
                    "channelId": channel_id,
                    "kind": kind,
                    "latencyMs": None,
                    "status": None,
                    "signalId": None,
                    "seq": None,
                    "message": detail,
                }
            finally:
                self._probe_nonces.pop(nonce, None)

        secret = await asyncio.to_thread(self.secrets.read, channel_id)
        if config.get("authMode", "none") != "none" and not secret:
            msg = t("Channel secret is missing; update it in settings")
            await self.store.io(
                self.store.append_audit,
                channel_id=channel_id,
                channel_name=row["name"],
                direction="outbound",
                outcome="error",
                code="secret_missing",
                detail=msg,
            )
            return {
                "ok": False,
                "channelId": channel_id,
                "kind": kind,
                "latencyMs": None,
                "status": None,
                "signalId": None,
                "seq": None,
                "message": msg,
            }
        probe = await probe_outbound_channel(
            kind,
            config,
            secret,
            host_port_fn=self._blocked_ports,
            redactor=self._redact,
        )
        await self.store.io(
            self.store.append_audit,
            channel_id=channel_id,
            channel_name=row["name"],
            direction="outbound",
            outcome="connected" if probe["ok"] else "error",
            code=probe.get("code", "probe_ok" if probe["ok"] else "connection_error"),
            detail=self._redact(probe["message"]),
            status_code=probe.get("status"),
        )
        return {
            "ok": bool(probe["ok"]),
            "channelId": channel_id,
            "kind": kind,
            "latencyMs": probe.get("latencyMs"),
            "status": probe.get("status"),
            "signalId": None,
            "seq": None,
            "message": probe["message"],
        }

    async def simulate(
        self,
        *,
        channel_id: str,
        payload: Any,
        content_type: str = "json",
    ) -> dict[str, Any]:
        row = await self.store.io(self.store.get_channel, channel_id)
        if row is None:
            raise ContractError("not_found", t("Signal channel was not found"))
        if not row["enabled"]:
            raise ContractError("channel_disabled", t("Signal channel is disabled"))

        dedup_mode = row["config"].get("dedupMode", "header_only")
        if content_type == "text":
            text_payload = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
            prepared, fallbacks, _is_batch, parse_error = self._prepare_items(
                raw_bytes=text_payload.encode("utf-8"),
                content_type_header="text/plain",
                idempotency_key=None,
                dedup_mode=dedup_mode,
            )
        elif isinstance(payload, str):
            prepared, fallbacks, _is_batch, parse_error = self._prepare_items(
                raw_bytes=payload.encode("utf-8"),
                content_type_header="application/json",
                idempotency_key=None,
                dedup_mode=dedup_mode,
            )
        else:
            prepared, fallbacks, _is_batch, parse_error = self._prepare_items(
                raw_bytes=b"",
                content_type_header="application/json",
                idempotency_key=None,
                dedup_mode=dedup_mode,
                parsed_override=payload,
            )
        if parse_error is not None:
            status, _code, detail = parse_error
            raise ContractError("too_large" if status == 413 else "invalid_input", detail)

        def _commit():
            accepted, duplicates = self.store.insert_records(channel_id, row["name"], prepared)
            if fallbacks:
                self.store.append_audit(
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="inbound",
                    outcome="info",
                    code="timestamp_fallback",
                    detail=f"Normalized {fallbacks} out-of-range timestamp(s) to receipt time",
                    status_code=200,
                )
            if accepted:
                self.store.append_audit(
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="inbound",
                    outcome="accepted",
                    code="simulate",
                    detail=f"Sent {len(accepted)} simulated signal(s)" + (f" ({duplicates} duplicate)" if duplicates else ""),
                    status_code=200,
                )
            elif duplicates:
                self.store.append_audit(
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="inbound",
                    outcome="duplicate",
                    code="duplicate",
                    detail=f"Ignored {duplicates} duplicate simulated signal(s)",
                    status_code=200,
                )
            return accepted, duplicates

        accepted, duplicates = await self.store.io(_commit)
        self._broadcast_records(accepted)
        ids = [item["signalId"] for item in accepted]
        seqs = [item["seq"] for item in accepted]
        if accepted:
            message = t("Simulated signal recorded (seq {seq})", seq=seqs[-1])
        else:
            message = t("Simulated signal was deduplicated")
        return {
            "ok": True,
            "channelId": channel_id,
            "accepted": len(accepted),
            "duplicates": duplicates,
            "ids": ids,
            "seqs": seqs,
            "message": message,
        }

    async def read(
        self,
        *,
        channel_id: str | None = None,
        since: int | None = None,
        until: int | None = None,
        after_seq: int | None = None,
        before_seq: int | None = None,
        seq: int | None = None,
        order: str = "asc",
        payload_offset: int = 0,
        cursor: str | None = None,
        limit: int = 100,
        is_ai: bool = False,
    ) -> dict[str, Any]:
        validate_i64(since, "since")
        validate_i64(until, "until")
        validate_i64(after_seq, "afterSeq")
        validate_i64(before_seq, "beforeSeq")
        validate_i64(seq, "seq")
        effective_after = after_seq
        effective_before = before_seq
        if cursor is not None:
            try:
                parsed_cursor = int(cursor)
            except ValueError as exc:
                raise ContractError("invalid_input", t("Invalid stream cursor")) from exc
            validate_i64(parsed_cursor, "cursor")
            if order == "desc":
                effective_before = parsed_cursor if effective_before is None else min(effective_before, parsed_cursor)
            else:
                effective_after = parsed_cursor if effective_after is None else max(effective_after, parsed_cursor)
        return await self.store.io(
            self.store.read_records,
            channel_id=channel_id,
            since=since,
            until=until,
            after_seq=effective_after,
            before_seq=effective_before,
            seq=seq,
            order=order,
            payload_offset=payload_offset,
            limit=limit,
            is_ai=is_ai,
        )

    async def log(
        self,
        *,
        channel_id: str | None = None,
        outcome: str | None = None,
        before_id: int | None = None,
        cursor: str | None = None,
        limit: int = 50,
        is_ai: bool = False,
    ) -> dict[str, Any]:
        validate_i64(before_id, "beforeId")
        effective_before = before_id
        if cursor is not None:
            try:
                parsed_cursor = int(cursor)
            except ValueError as exc:
                raise ContractError("invalid_input", t("Invalid log cursor")) from exc
            validate_i64(parsed_cursor, "cursor")
            effective_before = parsed_cursor if effective_before is None else min(effective_before, parsed_cursor)
        return await self.store.io(
            self.store.read_audit,
            channel_id=channel_id,
            outcome=outcome,
            before_id=effective_before,
            limit=limit,
            is_ai=is_ai,
        )

    # ── streams ──────────────────────────────────────────────────────────

    async def events(self, channel_id: str | None, cursor: Any) -> AsyncIterator[tuple[dict[str, Any], str]]:
        if cursor is not None:
            try:
                parsed_cursor: int | None = int(cursor)
            except (TypeError, ValueError) as exc:
                raise ContractError("invalid_input", t("Invalid stream cursor")) from exc
            validate_i64(parsed_cursor, "cursor")
            if parsed_cursor < 0:
                raise ContractError("invalid_input", t("Invalid stream cursor"))
        else:
            parsed_cursor = None

        queue: asyncio.Queue = asyncio.Queue(maxsize=_STREAM_QUEUE_MAX)
        entry = (channel_id, queue)
        self._event_listeners.add(entry)
        try:
            def _open_snapshot() -> tuple[str | None, int, int]:
                if channel_id is not None:
                    row = self.store.get_channel(channel_id)
                    if row is None:
                        return "channel_deleted", 0, 0
                    if not row["enabled"]:
                        return "channel_disabled", 0, 0
                hwm = self.store.sequence_high_water_mark()
                if parsed_cursor is not None and parsed_cursor > hwm:
                    return "cursor_out_of_range", parsed_cursor, hwm
                tail = self.store.latest_seq(channel_id) if parsed_cursor is None else parsed_cursor
                return None, tail, hwm

            err_code, last_seq, hwm = await self.store.io(_open_snapshot)
            if err_code == "channel_deleted":
                raise ContractError("channel_deleted", t("Signal channel was deleted"))
            if err_code == "channel_disabled":
                raise ContractError("channel_disabled", t("Signal channel is disabled"))
            if err_code == "cursor_out_of_range":
                raise ContractError(
                    "cursor_out_of_range",
                    t(
                        "Signal stream cursor ({cursor}) is ahead of stored signals ({latest})",
                        cursor=last_seq,
                        latest=hwm,
                    ),
                )

            if parsed_cursor is not None:
                while True:
                    batch = await self.store.io(
                        self.store.read_after_seq,
                        channel_id=channel_id,
                        after_seq=last_seq,
                        limit=500,
                    )
                    if not batch:
                        break
                    for record in batch:
                        last_seq = record["seq"]
                        yield record, str(last_seq)
                    if len(batch) < 500:
                        break

            while True:
                kind, payload = await queue.get()
                if kind == "control":
                    if payload == "channel_deleted":
                        raise ContractError("channel_deleted", t("Signal channel was deleted"))
                    if payload == "channel_disabled":
                        raise ContractError("channel_disabled", t("Signal channel is disabled"))
                    if payload == "overflow":
                        raise ContractError(
                            "stream_overflow",
                            t("Signal stream consumer fell behind; reconnect using the last cursor"),
                        )
                    continue
                if payload["seq"] <= last_seq:
                    continue
                last_seq = payload["seq"]
                yield payload, str(last_seq)
        finally:
            self._event_listeners.discard(entry)

    async def changes(self) -> AsyncIterator[dict[str, Any]]:
        queue: asyncio.Queue = asyncio.Queue(maxsize=_STREAM_QUEUE_MAX)
        self._change_listeners.add(queue)
        try:
            while True:
                yield await queue.get()
        finally:
            self._change_listeners.discard(queue)

    @staticmethod
    def _enqueue_control(queue: asyncio.Queue, code: str) -> None:
        while True:
            try:
                queue.put_nowait(("control", code))
                return
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    return

    @staticmethod
    def _enqueue_overflow(queue: asyncio.Queue) -> None:
        preserved: list[tuple[str, Any]] = []
        while True:
            try:
                kind, payload = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if kind == "control" and payload in ("channel_deleted", "channel_disabled"):
                preserved.append((kind, payload))
        for item in preserved:
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(item)
        SignalService._enqueue_control(queue, "overflow")

    def _broadcast_records(self, records: list[dict[str, Any]]) -> None:
        if not records or not self._event_listeners:
            return
        for record in records:
            cid = record["channelId"]
            for filter_id, queue in list(self._event_listeners):
                if filter_id is None or filter_id == cid:
                    try:
                        queue.put_nowait(("record", record))
                    except asyncio.QueueFull:
                        self._enqueue_overflow(queue)

    def _notify_channel_control(self, channel_id: str, code: str) -> None:
        for filter_id, queue in list(self._event_listeners):
            if filter_id == channel_id:
                self._enqueue_control(queue, code)

    def _broadcast_change(self, kind: str, channel_id: str, channel: dict[str, Any] | None) -> None:
        event = {"kind": kind, "channelId": channel_id, "channel": channel}
        for queue in list(self._change_listeners):
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                try:
                    queue.get_nowait()
                    queue.put_nowait(event)
                except (asyncio.QueueEmpty, asyncio.QueueFull):
                    pass

    # ── outbound callbacks ───────────────────────────────────────────────

    async def _persist_last_event_id(self, channel_id: str, last_event_id: str) -> None:
        await self.store.io(self.store.set_last_event_id, channel_id, last_event_id)

    async def _outbound_state_changed(
        self,
        channel_id: str,
        state: str,
        problem: str | None,
        audit_code: str | None,
        status_code: int | None,
    ) -> None:
        loaded = await self.store.io(self._get_row_with_secret_sync, channel_id)
        if loaded is None:
            self._runtime_state.pop(channel_id, None)
            return
        row, has_secret = loaded
        if not row["enabled"]:
            self._runtime_state.pop(channel_id, None)
            return
        previous = self._runtime_state.get(channel_id)
        self._runtime_state[channel_id] = (state, problem)
        projected = self._project_channel(row, has_secret=has_secret)
        if audit_code is not None:
            outcome = (
                "connected" if audit_code == "connected"
                else "disconnected" if audit_code == "disconnected"
                else "reconnecting" if audit_code == "reconnecting"
                else "rejected" if audit_code in ("payload_too_large", "invalid_payload")
                else "error"
            )
            detail = problem or ("Connected" if outcome == "connected" else state)
            await self.store.io(
                self.store.append_audit,
                channel_id=channel_id,
                channel_name=projected["name"],
                direction="outbound",
                outcome=outcome,
                code=audit_code,
                detail=self._redact(detail),
                status_code=status_code,
            )
        if previous != (state, problem):
            self._broadcast_change("state", channel_id, projected)

    async def _ingest_outbound_message(self, channel_id: str, text: str, fallback_id: str | None) -> None:
        row = await self.store.io(self.store.get_channel, channel_id)
        if row is None or not row["enabled"]:
            return
        stripped = text.strip()
        if not stripped:
            return
        prepared, fallbacks, _is_batch, error = self._prepare_items(
            raw_bytes=stripped.encode("utf-8"),
            content_type_header="",
            idempotency_key=None,
            fallback_id=fallback_id,
            dedup_mode=row["config"].get("dedupMode", "header_only"),
        )
        if error is not None:
            status, code, detail = error
            await self.store.io(
                self.store.append_audit,
                channel_id=channel_id,
                channel_name=row["name"],
                direction="outbound",
                outcome="rejected",
                code=code,
                detail=self._redact(detail),
                status_code=status,
            )
            return

        def _commit():
            accepted, duplicates = self.store.insert_records(channel_id, row["name"], prepared)
            if fallbacks:
                self.store.append_audit(
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="outbound",
                    outcome="info",
                    code="timestamp_fallback",
                    detail=f"Normalized {fallbacks} out-of-range timestamp(s) to receipt time",
                )
            if duplicates:
                self.store.append_audit(
                    channel_id=channel_id,
                    channel_name=row["name"],
                    direction="outbound",
                    outcome="duplicate",
                    code="duplicate",
                    detail=f"Ignored {duplicates} duplicate message(s)",
                )
            return accepted

        accepted = await self.store.io(_commit)
        self._broadcast_records(accepted)
        current_state = self._runtime_state.get(channel_id)
        if current_state is not None and current_state[0] == "connected" and current_state[1] is not None:
            await self._outbound_state_changed(channel_id, "connected", None, None, None)

    # ── inbound HTTP webhook ─────────────────────────────────────────────

    _encode_json_item = staticmethod(encode_json_item)
    _prepare_items = staticmethod(prepare_signal_items)

    async def handle_webhook(self, channel_id: str, request: Request) -> JSONResponse:
        """Handle POST /hooks/signals/{channel_id} with streaming 1 MiB cap, auth, rate limit, and dedup."""
        return await handle_webhook_request(self, channel_id, request)
