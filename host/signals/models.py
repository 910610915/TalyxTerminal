"""Pure helpers for external signal validation, authentication, timestamps, rate limiting, and outbound URL guards."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import re
import secrets
import socket
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Any
from urllib.parse import urljoin, urlsplit

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

MAX_REQUEST_BYTES = 1024 * 1024  # 1 MiB streaming HTTP request cap
MAX_RECORD_BYTES = 256 * 1024  # 256 KiB per-record payload cap
MAX_BATCH_ITEMS = 100
RETENTION_DAYS = 90
MAX_RECORDS_PER_CHANNEL = 50_000
MAX_AUDIT_ENTRIES = 2_000
DEFAULT_RATE_LIMIT_PER_MIN = 60
MIN_RATE_LIMIT_PER_MIN = 1
MAX_RATE_LIMIT_PER_MIN = 600
MAX_REDIRECTS = 3
MAX_SUBSCRIBE_MESSAGE_BYTES = 8 * 1024
MODULE_PAGE_BUDGET_BYTES = 4 * 1024 * 1024
AI_PAGE_BUDGET_CHARS = 18_000
AI_SINGLE_PAYLOAD_CHARS = 14_000
MIN_I64 = -(1 << 63)
MAX_I64 = (1 << 63) - 1

MIN_EVENT_TIME_MS = int(datetime(2000, 1, 1, tzinfo=UTC).timestamp() * 1000)
MAX_FUTURE_DRIFT_MS = 86_400_000

WEBHOOK_AUTH_MODES = frozenset({"bearer", "header", "hmac_sha256", "body_secret", "query_token"})
OUTBOUND_AUTH_MODES = frozenset({"none", "bearer", "header"})
CHANNEL_KINDS = frozenset({"webhook", "websocket", "sse"})
DEDUP_MODES = frozenset({"header_only", "payload_id"})

DEFAULT_HEADER_NAME = "X-Talyx-Secret"
DEFAULT_HMAC_HEADER_NAME = "X-Talyx-Signature-256"
DEFAULT_SECRET_FIELD = "secret"

_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,99}$")
_SECRET_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_FORBIDDEN_OUTBOUND_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "upgrade",
    "sec-websocket-key",
    "sec-websocket-version",
    "sec-websocket-extensions",
})


class RedirectBlockedError(ValueError):
    """Raised when an outbound channel URL or redirect targets the Host's own loopback port."""


def now_ms() -> int:
    return int(time.time() * 1000)


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def generate_channel_id() -> str:
    return f"sig_{secrets.token_hex(4)}"


def generate_webhook_secret() -> str:
    return secrets.token_hex(32)


def secret_key(channel_id: str) -> str:
    return f"signal:{channel_id}:secret"


def validate_header_name(name: str, *, field_label: str = "headerName") -> str:
    clean = (name or "").strip()
    if not clean or not _HEADER_NAME_RE.match(clean):
        raise ContractError("invalid_input", t("Invalid HTTP header name for {field}", field=field_label))
    return clean


def validate_secret_field(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not _SECRET_FIELD_RE.match(clean):
        raise ContractError("invalid_input", t("Invalid JSON secret field name"))
    return clean


def validate_i64(value: int | None, field_name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not (MIN_I64 <= value <= MAX_I64):
        raise ContractError("invalid_input", t("{field} is out of valid 64-bit integer range", field=field_name))
    return value


def validate_outbound_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    if not headers:
        return {}
    if not isinstance(headers, dict):
        raise ContractError("invalid_input", t("Custom headers must be a mapping of header names to strings"))
    cleaned: dict[str, str] = {}
    seen_lower: set[str] = set()
    for raw_key, raw_value in headers.items():
        if not isinstance(raw_key, str) or not isinstance(raw_value, str):
            raise ContractError("invalid_input", t("Custom headers must be a mapping of header names to strings"))
        key = validate_header_name(raw_key, field_label="headers")
        key_lower = key.lower()
        if key_lower in seen_lower:
            raise ContractError("invalid_input", t("Duplicate HTTP header name: {name}", name=key))
        if key_lower in _FORBIDDEN_OUTBOUND_HEADERS:
            raise ContractError("invalid_input", t("Header {name} cannot be overridden", name=key))
        if "\r" in raw_value or "\n" in raw_value or "\x00" in raw_value:
            raise ContractError("invalid_input", t("Header value for {name} contains invalid control characters", name=key))
        if len(raw_value) > 2000:
            raise ContractError("invalid_input", t("Header value for {name} is too long", name=key))
        seen_lower.add(key_lower)
        cleaned[key] = raw_value.strip()
    if len(cleaned) > 32:
        raise ContractError("invalid_input", t("At most 32 custom headers are allowed"))
    return cleaned


def validate_channel_url(kind: str, url: str) -> str:
    clean = (url or "").strip()
    if not clean or len(clean) > 2000 or any(ch.isspace() for ch in clean):
        raise ContractError("invalid_input", t("Enter a valid endpoint URL"))
    try:
        parsed = urlsplit(clean)
        port = parsed.port
    except ValueError as exc:
        raise ContractError("invalid_input", t("Enter a valid endpoint URL")) from exc
    if parsed.username is not None or parsed.password is not None:
        raise ContractError("invalid_input", t("Endpoint URL cannot contain embedded credentials"))
    allowed_schemes = ("ws", "wss") if kind == "websocket" else ("http", "https")
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        raise ContractError(
            "invalid_input",
            t("URL scheme must be {schemes}", schemes=" or ".join(f"{scheme}://" for scheme in allowed_schemes)),
        )
    if port is not None and not (1 <= port <= 65535):
        raise ContractError("invalid_input", t("Endpoint URL port is invalid"))
    return clean


def normalize_channel_config(kind: str, raw: dict[str, Any], *, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Validate and normalize non-secret channel settings."""
    prev = existing or {}
    dedup_mode = raw.get("dedupMode", prev.get("dedupMode", "header_only"))
    if dedup_mode not in DEDUP_MODES:
        raise ContractError("invalid_input", t("Unsupported deduplication mode"))

    if kind == "webhook":
        auth_mode = raw.get("authMode", prev.get("authMode", "header"))
        if auth_mode not in WEBHOOK_AUTH_MODES:
            raise ContractError("invalid_input", t("Unsupported authentication mode"))
        default_header = DEFAULT_HMAC_HEADER_NAME if auth_mode == "hmac_sha256" else DEFAULT_HEADER_NAME
        if auth_mode == "bearer":
            header_name: str | None = "Authorization"
        elif auth_mode in ("body_secret", "query_token"):
            header_name = None
        elif "headerName" in raw and raw["headerName"] is not None:
            header_name = validate_header_name(raw["headerName"])
        elif existing is not None and prev.get("authMode") == auth_mode and prev.get("headerName"):
            header_name = prev["headerName"]
        else:
            header_name = default_header

        if auth_mode == "body_secret":
            raw_field = raw["secretField"] if "secretField" in raw and raw["secretField"] is not None else prev.get("secretField", DEFAULT_SECRET_FIELD)
            secret_field: str | None = validate_secret_field(raw_field)
        else:
            secret_field = None

        rate_limit = raw.get("rateLimitPerMin", prev.get("rateLimitPerMin", DEFAULT_RATE_LIMIT_PER_MIN))
        if isinstance(rate_limit, bool) or not isinstance(rate_limit, int) or not (
            MIN_RATE_LIMIT_PER_MIN <= rate_limit <= MAX_RATE_LIMIT_PER_MIN
        ):
            raise ContractError(
                "invalid_input",
                t("Rate limit must be between {low} and {high} requests per minute", low=MIN_RATE_LIMIT_PER_MIN, high=MAX_RATE_LIMIT_PER_MIN),
            )
        return {
            "authMode": auth_mode,
            "headerName": header_name,
            "secretField": secret_field,
            "rateLimitPerMin": rate_limit,
            "dedupMode": dedup_mode,
        }

    if kind in ("websocket", "sse"):
        url = validate_channel_url(kind, raw.get("url") if "url" in raw and raw["url"] is not None else prev.get("url", ""))
        auth_mode = raw.get("authMode", prev.get("authMode", "none"))
        if auth_mode not in OUTBOUND_AUTH_MODES:
            raise ContractError("invalid_input", t("Unsupported authentication mode"))
        if "headerName" in raw and raw["headerName"] is not None:
            auth_header_name = validate_header_name(raw["headerName"]) if auth_mode == "header" else "Authorization"
        elif auth_mode == "header" and prev.get("authMode") == "header" and prev.get("authHeaderName"):
            auth_header_name = prev["authHeaderName"]
        else:
            auth_header_name = DEFAULT_HEADER_NAME if auth_mode == "header" else "Authorization"
        headers = validate_outbound_headers(raw["headers"] if "headers" in raw and raw["headers"] is not None else prev.get("headers", {}))
        subscribe_message: str | None = None
        if kind == "websocket":
            raw_sub = raw["subscribeMessage"] if "subscribeMessage" in raw else prev.get("subscribeMessage")
            if raw_sub is not None:
                if not isinstance(raw_sub, str):
                    raise ContractError("invalid_input", t("Initial subscribe message must be a string"))
                if raw_sub.strip():
                    if len(raw_sub.encode("utf-8")) > MAX_SUBSCRIBE_MESSAGE_BYTES:
                        raise ContractError("invalid_input", t("Initial subscribe message exceeds the 8 KB limit"))
                    subscribe_message = raw_sub
        return {
            "url": url,
            "headers": headers,
            "authMode": auth_mode,
            "authHeaderName": auth_header_name,
            "dedupMode": dedup_mode,
            "subscribeMessage": subscribe_message,
        }

    raise ContractError("invalid_input", t("Unsupported signal channel kind"))


def verify_inbound_auth(
    *,
    auth_mode: str,
    header_name: str | None,
    stored_secret: str,
    headers: dict[str, str],
    raw_body: bytes,
    query_token: str | None = None,
) -> tuple[bool, str | None]:
    """Constant-time verification of header/bearer/hmac/query_token inbound webhook credentials."""
    lowered = {k.lower(): v for k, v in headers.items()}
    if auth_mode == "bearer":
        raw_auth = lowered.get("authorization", "").strip()
        if not raw_auth.lower().startswith("bearer "):
            return False, "invalid_secret"
        provided = raw_auth[7:].strip()
        if not provided:
            return False, "invalid_secret"
        ok = secrets.compare_digest(provided.encode("utf-8"), stored_secret.encode("utf-8"))
        return (True, None) if ok else (False, "invalid_secret")

    if auth_mode == "header":
        if not header_name:
            return False, "invalid_secret"
        provided = lowered.get(header_name.lower(), "").strip()
        if not provided:
            return False, "invalid_secret"
        ok = secrets.compare_digest(provided.encode("utf-8"), stored_secret.encode("utf-8"))
        return (True, None) if ok else (False, "invalid_secret")

    if auth_mode == "hmac_sha256":
        if not header_name:
            return False, "invalid_signature"
        provided = lowered.get(header_name.lower(), "").strip()
        if not provided:
            return False, "invalid_signature"
        if provided.lower().startswith("sha256="):
            provided = provided[7:].strip()
        expected = hmac.new(stored_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        ok = secrets.compare_digest(provided.lower().encode("utf-8"), expected.encode("utf-8"))
        return (True, None) if ok else (False, "invalid_signature")

    if auth_mode == "query_token":
        provided = (query_token or "").strip()
        if not provided:
            return False, "invalid_secret"
        ok = secrets.compare_digest(provided.encode("utf-8"), stored_secret.encode("utf-8"))
        return (True, None) if ok else (False, "invalid_secret")

    return False, "invalid_secret"


def verify_body_secret_auth(
    *,
    secret_field: str,
    stored_secret: str,
    raw_body: bytes,
) -> tuple[bool, Any, str | None]:
    """Parse JSON body (regardless of Content-Type), verify ``secret_field`` on every object, and return stripped payload."""
    import orjson

    body = raw_body[3:] if raw_body.startswith(b"\xef\xbb\xbf") else raw_body
    try:
        parsed = orjson.loads(body)
    except ValueError:
        return False, None, "invalid_secret"
    secret_bytes = stored_secret.encode("utf-8")
    if isinstance(parsed, dict):
        val = parsed.get(secret_field)
        if not isinstance(val, str) or not val:
            return False, None, "invalid_secret"
        if not secrets.compare_digest(val.encode("utf-8"), secret_bytes):
            return False, None, "invalid_secret"
        cleaned = {k: v for k, v in parsed.items() if k != secret_field}
        return True, cleaned, None
    if isinstance(parsed, list):
        if not parsed:
            return False, None, "invalid_secret"
        cleaned_list: list[dict[str, Any]] = []
        for entry in parsed:
            if not isinstance(entry, dict):
                return False, None, "invalid_secret"
            val = entry.get(secret_field)
            if not isinstance(val, str) or not val:
                return False, None, "invalid_secret"
            if not secrets.compare_digest(val.encode("utf-8"), secret_bytes):
                return False, None, "invalid_secret"
            cleaned_list.append({k: v for k, v in entry.items() if k != secret_field})
        return True, cleaned_list, None
    return False, None, "invalid_secret"


def _scale_epoch_ms(num: float) -> int | None:
    if not math.isfinite(num):
        return None
    mag = abs(num)
    if mag < 1e11:
        return int(round(num * 1000))
    if mag < 1e14:
        return int(round(num))
    if mag < 1e17:
        return int(round(num / 1000))
    if mag < 1e20:
        return int(round(num / 1_000_000))
    return None


def _parse_timestamp_value(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return _scale_epoch_ms(float(raw))
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
            dt = datetime.fromisoformat(iso)
        except ValueError:
            try:
                numeric = float(text)
            except ValueError:
                return None
            return _scale_epoch_ms(numeric)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return int(round(dt.timestamp() * 1000))
    return None


def normalize_event_time(payload: Any, received_at: int) -> tuple[int, bool]:
    """Normalize event_time (UTC ms) from payload. Returns (event_time_ms, fell_back)."""
    if not isinstance(payload, dict):
        return received_at, False
    if "time" in payload and payload["time"] is not None:
        raw = payload["time"]
    elif "timestamp" in payload and payload["timestamp"] is not None:
        raw = payload["timestamp"]
    else:
        return received_at, False
    parsed = _parse_timestamp_value(raw)
    if parsed is None:
        return received_at, True
    if MIN_EVENT_TIME_MS <= parsed <= received_at + MAX_FUTURE_DRIFT_MS:
        return parsed, False
    return received_at, True


def normalize_expires_at(payload: Any, received_at: int) -> int | None:
    if not isinstance(payload, dict):
        return None
    raw = payload.get("expiresAt")
    if raw is None:
        raw = payload.get("expires_at")
    if raw is None:
        return None
    parsed = _parse_timestamp_value(raw)
    if parsed is None or parsed < MIN_EVENT_TIME_MS or parsed > received_at + 365 * 86_400_000:
        return None
    return parsed


def extract_dedup_key(
    payload: Any,
    *,
    dedup_mode: str = "header_only",
    idempotency_key: str | None = None,
    batch_index: int | None = None,
    fallback_id: str | None = None,
) -> str | None:
    if dedup_mode == "payload_id" and isinstance(payload, dict) and "id" in payload:
        raw_id = payload["id"]
        if isinstance(raw_id, (str, int)) and not isinstance(raw_id, bool):
            text = str(raw_id).strip()
            if text:
                return text[:256]
    if idempotency_key:
        clean = idempotency_key.strip()[:220]
        if clean:
            return f"{clean}:{batch_index}" if batch_index is not None else clean
    if fallback_id:
        clean_fb = fallback_id.strip()[:256]
        if clean_fb:
            return clean_fb
    return None


@dataclass
class _Bucket:
    tokens: float
    updated_at: float
    rate_per_min: int


class TokenBucketLimiter:
    """In-memory per-channel token bucket rate limiter."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}

    def allow(self, channel_id: str, rate_per_min: int) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        now = self._clock()
        capacity = float(max(1, rate_per_min))
        refill_per_sec = capacity / 60.0
        bucket = self._buckets.get(channel_id)
        if bucket is None or bucket.rate_per_min != rate_per_min:
            bucket = _Bucket(tokens=capacity, updated_at=now, rate_per_min=rate_per_min)
            self._buckets[channel_id] = bucket
        else:
            elapsed = max(0.0, now - bucket.updated_at)
            bucket.tokens = min(capacity, bucket.tokens + elapsed * refill_per_sec)
            bucket.updated_at = now
        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            return True, 0
        needed = 1.0 - bucket.tokens
        retry_after = max(1, math.ceil(needed / refill_per_sec))
        return False, retry_after

    def reset(self, channel_id: str) -> None:
        self._buckets.pop(channel_id, None)


def _is_loopback_or_unspecified_ip(value: str) -> bool:
    bare = value.strip().strip("[]")
    if "%" in bare:
        bare = bare.split("%", 1)[0]
    try:
        parsed = ip_address(bare)
    except ValueError:
        try:
            packed = socket.inet_aton(bare)
        except OSError:
            return False
        parsed = ip_address(socket.inet_ntoa(packed))
    if parsed.version == 6 and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    return parsed.is_loopback or parsed.is_unspecified


def is_local_host_literal(hostname: str) -> bool:
    host = (hostname or "").strip().rstrip(".").casefold()
    if not host:
        return True
    if host in ("localhost", "0.0.0.0", "::", "::1") or host.endswith(".localhost"):
        return True
    return _is_loopback_or_unspecified_ip(host)


def _resolve_host_ips(hostname: str, port: int) -> list[str]:
    ips: list[str] = []
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError:
        return ips
    for info in infos:
        sockaddr = info[4]
        if sockaddr:
            ips.append(str(sockaddr[0]))
    return ips


def _normalize_blocked_ports(host_port: int | Iterable[int] | None) -> set[int]:
    if host_port is None:
        return set()
    if isinstance(host_port, int):
        return {host_port} if host_port > 0 else set()
    return {int(p) for p in host_port if p is not None and int(p) > 0}


async def validate_outbound_target(
    url: str,
    *,
    host_port: int | Iterable[int] | None,
    allowed_schemes: tuple[str, ...],
    resolve_dns: bool = True,
) -> str:
    """Validate an outbound URL or redirect target and block requests targeting the Host's own listening ports."""
    try:
        parsed = urlsplit(url)
        raw_port = parsed.port
    except ValueError as exc:
        raise RedirectBlockedError(f"Invalid outbound URL: {exc}") from exc
    if parsed.username is not None or parsed.password is not None:
        raise RedirectBlockedError("Outbound URL cannot contain embedded credentials")
    scheme = (parsed.scheme or "").lower()
    if scheme not in allowed_schemes or not parsed.hostname:
        raise RedirectBlockedError(f"Unsupported redirect scheme or missing host: {scheme or '<empty>'}")
    port = raw_port or (443 if scheme in ("https", "wss") else 80)
    if not (1 <= port <= 65535):
        raise RedirectBlockedError(f"Invalid outbound port: {port}")
    blocked = _normalize_blocked_ports(host_port)
    if port in blocked:
        if is_local_host_literal(parsed.hostname):
            raise RedirectBlockedError(f"Blocked loopback connection to local Host port {port}")
        if resolve_dns:
            resolved_ips = await asyncio.to_thread(_resolve_host_ips, parsed.hostname, port)
            if any(_is_loopback_or_unspecified_ip(ip) for ip in resolved_ips):
                raise RedirectBlockedError(f"Blocked loopback resolution to local Host port {port}")
    return url


def resolve_redirect_url(current_url: str, location: str) -> str:
    clean = (location or "").strip()
    if not clean:
        raise RedirectBlockedError("Redirect response had an empty Location header")
    try:
        joined = urljoin(current_url, clean)
        parsed = urlsplit(joined)
        _ = parsed.port
    except ValueError as exc:
        raise RedirectBlockedError(f"Malformed redirect Location header: {exc}") from exc
    return joined


def same_origin(url_a: str, url_b: str) -> bool:
    try:
        a, b = urlsplit(url_a), urlsplit(url_b)
        port_a = a.port or (443 if a.scheme.lower() in ("https", "wss") else 80)
        port_b = b.port or (443 if b.scheme.lower() in ("https", "wss") else 80)
    except ValueError:
        return False
    return (
        a.scheme.lower() == b.scheme.lower()
        and (a.hostname or "").casefold() == (b.hostname or "").casefold()
        and port_a == port_b
    )
