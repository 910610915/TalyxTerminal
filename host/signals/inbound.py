"""Inbound HTTP webhook parsing, validation, rate limiting, and audit-backed rejection."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import orjson
from fastapi import Request
from fastapi.responses import JSONResponse
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .models import (
    DEFAULT_SECRET_FIELD,
    MAX_BATCH_ITEMS,
    MAX_RECORD_BYTES,
    MAX_REQUEST_BYTES,
    extract_dedup_key,
    normalize_event_time,
    normalize_expires_at,
    now_ms,
    verify_body_secret_auth,
    verify_inbound_auth,
)

if TYPE_CHECKING:
    from .service import SignalService

_UNSET = object()
_UNKNOWN_404_BUCKET = "__unknown_404__"
_UNKNOWN_404_RATE = 60
_DISABLED_RATE = 60


def encode_json_item(value: Any) -> tuple[str, bytes, Any]:
    """Encode a parsed JSON value while ensuring wire compatibility with OPT_STRICT_INTEGER.

    If a JSON payload contains integers outside JavaScript's safe 53-bit range (e.g. 64-bit IDs or
    nanosecond timestamps), preserve the exact JSON text under ``content_type='text'`` rather than
    mutating numbers or poisoning downstream strict-integer wire frames.
    """
    try:
        encoded = orjson.dumps(value, option=orjson.OPT_STRICT_INTEGER)
        return "json", encoded, value
    except orjson.JSONEncodeError:
        encoded = orjson.dumps(value)
        text = encoded.decode("utf-8")
        return "text", encoded, text


def prepare_signal_items(
    *,
    raw_bytes: bytes,
    content_type_header: str,
    idempotency_key: str | None,
    fallback_id: str | None = None,
    dedup_mode: str = "header_only",
    parsed_override: Any = _UNSET,
) -> tuple[list[dict[str, Any]], int, bool, tuple[int, str, str] | None]:
    """Parse raw bytes (or pre-parsed secret-stripped object) into normalized record dicts.

    Returns ``(items, timestamp_fallback_count, is_batch, optional (http_status, code, detail))``.
    """
    parsed: Any = None
    is_json = False
    text = ""
    if parsed_override is not _UNSET:
        parsed = parsed_override
        is_json = True
    else:
        body = raw_bytes[3:] if raw_bytes.startswith(b"\xef\xbb\xbf") else raw_bytes
        try:
            text = body.decode("utf-8")
        except UnicodeDecodeError:
            return [], 0, False, (400, "invalid_payload", "Request body must be valid UTF-8")
        if not text.strip():
            return [], 0, False, (400, "invalid_payload", "Request body cannot be empty")
        media = content_type_header.split(";", 1)[0].strip().lower()
        explicit_json = media == "application/json" or media.endswith("+json")
        if explicit_json:
            try:
                parsed = orjson.loads(body)
                is_json = True
            except ValueError:
                return [], 0, False, (400, "invalid_payload", "Invalid JSON request body")
        else:
            try:
                candidate = orjson.loads(body)
            except ValueError:
                candidate = None
            if isinstance(candidate, (dict, list)):
                parsed = candidate
                is_json = True

    received = now_ms()
    items: list[dict[str, Any]] = []
    fallbacks = 0

    if is_json and isinstance(parsed, list):
        if not parsed:
            return [], 0, True, (400, "invalid_payload", "Batch array cannot be empty")
        if len(parsed) > MAX_BATCH_ITEMS:
            return [], 0, True, (400, "invalid_payload", f"Batch array exceeds {MAX_BATCH_ITEMS} items")
        for idx, entry in enumerate(parsed):
            content_type, encoded, payload_value = encode_json_item(entry)
            if len(encoded) > MAX_RECORD_BYTES:
                return [], 0, True, (413, "payload_too_large", "A batch item exceeds the 256 KB payload limit")
            event_time, fell_back = normalize_event_time(entry, received)
            if fell_back:
                fallbacks += 1
            items.append({
                "dedup_key": extract_dedup_key(
                    entry,
                    dedup_mode=dedup_mode,
                    idempotency_key=idempotency_key,
                    batch_index=idx,
                    fallback_id=f"{fallback_id}:{idx}" if fallback_id else None,
                ),
                "received_at": received,
                "event_time": event_time,
                "expires_at": normalize_expires_at(entry, received),
                "content_type": content_type,
                "payload_text": encoded.decode("utf-8"),
                "payload": payload_value,
            })
        return items, fallbacks, True, None

    if is_json:
        content_type, encoded, payload_value = encode_json_item(parsed)
        if len(encoded) > MAX_RECORD_BYTES:
            return [], 0, False, (413, "payload_too_large", "Payload exceeds the 256 KB limit")
        event_time, fell_back = normalize_event_time(parsed, received)
        if fell_back:
            fallbacks += 1
        items.append({
            "dedup_key": extract_dedup_key(
                parsed,
                dedup_mode=dedup_mode,
                idempotency_key=idempotency_key,
                fallback_id=fallback_id,
            ),
            "received_at": received,
            "event_time": event_time,
            "expires_at": normalize_expires_at(parsed, received),
            "content_type": content_type,
            "payload_text": encoded.decode("utf-8"),
            "payload": payload_value,
        })
        return items, fallbacks, False, None

    encoded_text = text.encode("utf-8")
    if len(encoded_text) > MAX_RECORD_BYTES:
        return [], 0, False, (413, "payload_too_large", "Payload exceeds the 256 KB limit")
    items.append({
        "dedup_key": extract_dedup_key(
            None,
            dedup_mode=dedup_mode,
            idempotency_key=idempotency_key,
            fallback_id=fallback_id,
        ),
        "received_at": received,
        "event_time": received,
        "expires_at": None,
        "content_type": "text",
        "payload_text": text,
        "payload": text,
    })
    return items, 0, False, None


async def _reject_webhook(
    service: SignalService,
    *,
    channel_id: str,
    channel_name: str | None,
    audit_code: str,
    audit_detail: str,
    status_code: int,
    error_code: str,
    error_message: str,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    await service.store.io(
        service.store.append_audit,
        channel_id=channel_id,
        channel_name=channel_name,
        direction="inbound",
        outcome="rejected",
        code=audit_code,
        detail=audit_detail,
        status_code=status_code,
    )
    return JSONResponse(
        {"error": ContractError(error_code, error_message).to_dict()},
        status_code=status_code,
        headers=headers,
    )


async def _read_bounded_body(request: Request) -> bytes | None:
    """Stream request bytes up to ``MAX_REQUEST_BYTES``; return ``None`` if the cap is exceeded."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                return None
        except ValueError:
            pass
    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total_bytes += len(chunk)
        if total_bytes > MAX_REQUEST_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def handle_webhook_request(service: SignalService, channel_id: str, request: Request) -> JSONResponse:
    """Handle POST /hooks/signals/{channel_id} with pre-auth flood guard, 1 MiB cap, auth, rate limit, and dedup."""
    probe_nonce = request.headers.get("x-talyx-probe-nonce")
    is_probe = bool(probe_nonce and service._has_pending_probe(probe_nonce, channel_id))

    cached = service._get_cached_webhook(channel_id)
    if cached is None:
        if not is_probe:
            allowed_404, retry_404 = service.preauth_limiter.allow(_UNKNOWN_404_BUCKET, _UNKNOWN_404_RATE)
            if not allowed_404:
                return JSONResponse(
                    {"error": ContractError("rate_limited", t("Rate limit exceeded")).to_dict()},
                    status_code=429,
                    headers={"Retry-After": str(retry_404)},
                )
        channel = await service.store.io(service.store.get_channel, channel_id)
        if channel is None or channel["kind"] != "webhook":
            return await _reject_webhook(
                service,
                channel_id=channel_id,
                channel_name=None,
                audit_code="channel_not_found",
                audit_detail="Unknown webhook channel",
                status_code=404,
                error_code="not_found",
                error_message=t("Signal channel was not found"),
            )
    else:
        channel = cached

    name = channel["name"]
    if not channel["enabled"]:
        if not is_probe:
            allowed_dis, retry_dis = service.preauth_limiter.allow(f"disabled:{channel_id}", _DISABLED_RATE)
            if not allowed_dis:
                return JSONResponse(
                    {"error": ContractError("rate_limited", t("Rate limit exceeded")).to_dict()},
                    status_code=429,
                    headers={"Retry-After": str(retry_dis)},
                )
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code="channel_disabled",
            audit_detail="Channel is disabled",
            status_code=403,
            error_code="channel_disabled",
            error_message=t("Signal channel is disabled"),
        )

    config = channel["config"]
    rate_limit = int(config.get("rateLimitPerMin", 60))
    if not is_probe:
        preauth_cap = max(rate_limit * 2, 120)
        allowed_pre, retry_pre = service.preauth_limiter.allow(channel_id, preauth_cap)
        if not allowed_pre:
            return JSONResponse(
                {"error": ContractError("rate_limited", t("Rate limit exceeded")).to_dict()},
                status_code=429,
                headers={"Retry-After": str(retry_pre)},
            )

    raw_body = await _read_bounded_body(request)
    if raw_body is None:
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code="payload_too_large",
            audit_detail="Request exceeded 1 MiB limit",
            status_code=413,
            error_code="too_large",
            error_message=t("Request body exceeds the 1 MiB limit"),
        )

    stored_secret = await asyncio.to_thread(service.secrets.read, channel_id)
    if not stored_secret:
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code="secret_missing",
            audit_detail="Channel secret is missing in credential store",
            status_code=503,
            error_code="secret_store_failed",
            error_message=t("Channel secret is missing; rotate it in settings"),
        )

    auth_mode = config.get("authMode", "header")
    parsed_override: Any = _UNSET
    if auth_mode == "body_secret":
        auth_ok, cleaned_parsed, auth_err_code = verify_body_secret_auth(
            secret_field=config.get("secretField") or DEFAULT_SECRET_FIELD,
            stored_secret=stored_secret,
            raw_body=raw_body,
        )
        if auth_ok:
            parsed_override = cleaned_parsed
    else:
        auth_ok, auth_err_code = verify_inbound_auth(
            auth_mode=auth_mode,
            header_name=config.get("headerName"),
            stored_secret=stored_secret,
            headers=dict(request.headers),
            raw_body=raw_body,
            query_token=request.query_params.get("token"),
        )
    if not auth_ok:
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code=auth_err_code or "invalid_secret",
            audit_detail="Authentication failed",
            status_code=401,
            error_code="permission_denied",
            error_message=t("Invalid webhook credentials"),
        )

    if is_probe and probe_nonce and service._consume_probe_nonce(probe_nonce, channel_id):
        await service.store.io(
            service.store.append_audit,
            channel_id=channel_id,
            channel_name=name,
            direction="inbound",
            outcome="info",
            code="probe_ok",
            detail="Webhook endpoint and credentials verified",
            status_code=200,
        )
        return JSONResponse({"ok": True, "probe": True}, status_code=200)

    allowed, retry_after = service.limiter.allow(channel_id, rate_limit)
    if not allowed:
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code="rate_limited",
            audit_detail=f"Rate limit exceeded ({rate_limit}/min)",
            status_code=429,
            error_code="rate_limited",
            error_message=t("Rate limit exceeded"),
            headers={"Retry-After": str(retry_after)},
        )

    prepared, fallbacks, is_batch, parse_error = prepare_signal_items(
        raw_bytes=raw_body,
        content_type_header=request.headers.get("content-type", ""),
        idempotency_key=request.headers.get("idempotency-key"),
        dedup_mode=config.get("dedupMode", "header_only"),
        parsed_override=parsed_override,
    )
    if parse_error is not None:
        status, code, detail = parse_error
        return await _reject_webhook(
            service,
            channel_id=channel_id,
            channel_name=name,
            audit_code=code,
            audit_detail=detail,
            status_code=status,
            error_code="too_large" if status == 413 else "invalid_input",
            error_message=detail,
        )

    def _commit():
        accepted, duplicates = service.store.insert_records(channel_id, name, prepared)
        if fallbacks:
            service.store.append_audit(
                channel_id=channel_id,
                channel_name=name,
                direction="inbound",
                outcome="info",
                code="timestamp_fallback",
                detail=f"Normalized {fallbacks} out-of-range timestamp(s) to receipt time",
                status_code=200,
            )
        if accepted:
            service.store.append_audit(
                channel_id=channel_id,
                channel_name=name,
                direction="inbound",
                outcome="accepted",
                code="accepted",
                detail=f"Accepted {len(accepted)} signal(s)" + (f" ({duplicates} duplicate)" if duplicates else ""),
                status_code=200,
            )
        elif duplicates:
            service.store.append_audit(
                channel_id=channel_id,
                channel_name=name,
                direction="inbound",
                outcome="duplicate",
                code="duplicate",
                detail=f"Ignored {duplicates} duplicate signal(s)",
                status_code=200,
            )
        return accepted, duplicates

    accepted, duplicates = await service.store.io(_commit)
    service._broadcast_records(accepted)
    body: dict[str, Any] = {
        "ok": True,
        "accepted": len(accepted),
        "duplicates": duplicates,
        "ids": [item["signalId"] for item in accepted],
        "seqs": [item["seq"] for item in accepted],
    }
    if not is_batch:
        body["duplicate"] = duplicates > 0 and len(accepted) == 0
    return JSONResponse(body, status_code=200)
