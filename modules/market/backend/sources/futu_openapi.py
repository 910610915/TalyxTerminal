"""Futu HTTP OpenAPI data source (``futu_openapi``) — no local OpenD gateway required.

Connects to ``https://webapi.futunn.com`` through Market's unified ``Egress`` using asymmetric
API Key signatures (Ed25519 or RSA-SHA256 PKCS#1 v1.5). Coexists with local gateway
``Futu (OpenD)`` (``id = "futu"``).

Protocol details:
- Signed headers: ``X-Api-Key``, ``X-Timestamp`` (Unix ms), ``X-Nonce``, and ``Authorization``
  (raw Base64 signature without ``Bearer`` prefix).
- Signing payload (5 newline-delimited fields):
  ``{timestamp_ms}\\n{METHOD}\\n{path}\\n{query_string}\\n{sha256_hex(raw_body_or_empty)}``.
- Clock skew recovery: HTTP 401 or Futu error code ``-12006`` fetches
  ``GET /api/v1.0/server-time`` via ``self.egress``, records the millisecond offset, and
  retries the signed request once.
- Pagination: ``page_token`` and ``next_time`` are mutually exclusive and never sent together.
- Symbols: preserves class-share dots (``BRK.B`` -> ``US.BRK.B``) and maps US Dollar Index
  ``DX-Y.NYB`` -> ``FX.USDindex`` (case-sensitive, ``24_7`` UTC daily boundary matching Yahoo).
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
import urllib.parse
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from cryptography.hazmat.primitives.serialization import load_pem_private_key
from talyx_sdk.i18n import mark, t

from vocabulary.identity import timeframe_nanoseconds

from .. import bars, calendars
from ..common import DAY_NS, NS, MarketError, now_ns
from ..network import retry_at_of
from .base import History, MeteredSource, Target, coverage, empty_history, row, rpm_setting
from .quotes import make_quote

BASE_URL = "https://webapi.futunn.com"
SERVER_TIME_PATH = "/api/v1.0/server-time"
SNAPSHOT_PATH = "/api/v1.0/quote/snapshot"
BASICINFO_PATH = "/api/v1.0/quote/stock-basicinfo"
HISTORY_KLINE_PATH = "/api/v1.0/quote/{symbol}/history-kline"

_KTYPE = {
    "1m": 1,
    "5m": 6,
    "15m": 7,
    "30m": 8,
    "1h": 9,
    "1d": 2,
}

_CHUNK_SPAN = {
    "1m": 7 * DAY_NS,
    "5m": 30 * DAY_NS,
    "15m": 60 * DAY_NS,
    "30m": 60 * DAY_NS,
    "1h": 180 * DAY_NS,
    "1d": 1000 * DAY_NS,
}

_US_INDEX_TO_FUTU = {
    "^GSPC": "US..SPX",
    "^IXIC": "US..IXIC",
    "^DJI": "US..DJI",
    "^NDX": "US..NDX",
}

_HK_INDEX_TO_FUTU = {
    "^HSI": "HK.800000",
    "^HSCE": "HK.800100",
    "^HSTECH": "HK.800700",
}

_DXY_ALIASES = frozenset({"DX-Y.NYB", "DXY", "USDINDEX", "FX.USDINDEX", "US DOLLAR INDEX"})

_PEM_RE = re.compile(
    r"-----BEGIN ([A-Z0-9 ]+?)-----\s*(.*?)\s*-----END \1-----",
    re.DOTALL,
)

_AUTH_CODES = frozenset({-12001, -12002, -12003, -12004, -12005, -12006, -12007, -12008, 401})
_CLOCK_SKEW_CODES = frozenset({-12006})
_RATE_LIMIT_CODES = frozenset({-12009, -10004, 429})
_FORBIDDEN_CODES = frozenset({-12010, -10002, 403})
_NOT_FOUND_CODES = frozenset({-10001, -20001, 404})

_MAX_PAGES_PER_CHUNK = 25
_MAX_SNAPSHOT_BATCH = 400


def _normalize_pem(raw: str) -> bytes:
    """Normalize single-line, escaped-newline, or headerless PEM text into canonical 64-col PEM bytes."""
    if not isinstance(raw, str):
        raise MarketError("unauthorized", t("Invalid Futu OpenAPI private key"), source_id="futu_openapi")
    text = raw.strip().replace("\\r\\n", "\n").replace("\\n", "\n").replace("\r\n", "\n").replace("\r", "\n")
    if not text:
        raise MarketError("unauthorized", t("Futu OpenAPI private key is empty"), source_id="futu_openapi")

    match = _PEM_RE.search(text)
    if match:
        label = match.group(1).strip()
        body = re.sub(r"\s+", "", match.group(2))
    else:
        label = "PRIVATE KEY"
        body = re.sub(r"\s+", "", text)

    if not body or not re.fullmatch(r"[A-Za-z0-9+/=]+", body):
        raise MarketError("unauthorized", t("Invalid Futu OpenAPI private key"), source_id="futu_openapi")

    wrapped = "\n".join(body[i:i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {label}-----\n{wrapped}\n-----END {label}-----\n".encode("ascii")


def _load_private_key(pem_raw: str) -> ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey:
    """Parse PEM text and return an Ed25519 or RSA private key object."""
    pem_bytes = _normalize_pem(pem_raw)
    try:
        key = load_pem_private_key(pem_bytes, password=None)
    except (ValueError, TypeError) as exc:
        raise MarketError("unauthorized", t("Invalid Futu OpenAPI private key"), source_id="futu_openapi") from exc
    if not isinstance(key, (ed25519.Ed25519PrivateKey, rsa.RSAPrivateKey)):
        raise MarketError(
            "unauthorized",
            t("Futu OpenAPI requires an Ed25519 or RSA PEM private key"),
            source_id="futu_openapi",
        )
    return key


def _sign_payload(key: ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey, payload: bytes) -> str:
    """Sign ``payload`` with Ed25519 or RSA-SHA256 (PKCS#1 v1.5) and return raw Base64."""
    if isinstance(key, ed25519.Ed25519PrivateKey):
        sig = key.sign(payload)
    else:
        sig = key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return base64.b64encode(sig).decode("ascii")


def futu_openapi_code(market: str, code: str) -> str:
    """Map Market ``(market, code)`` to Futu HTTP OpenAPI ``MARKET.CODE`` spelling."""
    mkt = (market or "").strip().upper()
    sym = (code or "").strip()
    upper = sym.upper()
    if upper in ("DX-Y.NYB", "USDINDEX", "FX.USDINDEX"):
        return "FX.USDindex"
    if mkt == "FX":
        raise MarketError(
            "unsupported",
            t("Futu OpenAPI does not cover {code}", code=sym),
            source_id="futu_openapi",
        )
    if mkt == "US":
        if upper in _US_INDEX_TO_FUTU:
            return _US_INDEX_TO_FUTU[upper]
        if upper.startswith("^"):
            raise MarketError(
                "unsupported",
                t("Futu OpenAPI does not cover index {code}", code=sym),
                source_id="futu_openapi",
            )
        # Preserve class-share dots (e.g. BRK.B -> US.BRK.B).
        return f"US.{upper}"
    if mkt == "HK":
        if upper in _HK_INDEX_TO_FUTU:
            return _HK_INDEX_TO_FUTU[upper]
        if upper.startswith("^"):
            raise MarketError(
                "unsupported",
                t("Futu OpenAPI does not cover index {code}", code=sym),
                source_id="futu_openapi",
            )
        number = upper.split(".", 1)[0]
        if not number.isdigit():
            raise MarketError(
                "unsupported",
                t("Unsupported Hong Kong code {code}", code=sym),
                source_id="futu_openapi",
            )
        return f"HK.{number.zfill(5)}"
    if mkt == "CN":
        number, dot, exchange = upper.partition(".")
        if dot and exchange in ("SH", "SZ") and number.isdigit():
            return f"{exchange}.{number}"
        raise MarketError(
            "unsupported",
            t("Futu OpenAPI does not cover {code}", code=sym),
            source_id="futu_openapi",
        )
    raise MarketError(
        "unsupported",
        t("Futu OpenAPI does not cover market {market}", market=market),
        source_id="futu_openapi",
    )


def from_futu_openapi_code(fcode: str) -> tuple[str, str, str] | None:
    """Map Futu OpenAPI code back to ``(market, code, asset_class)``."""
    raw = (fcode or "").strip()
    if raw == "FX.USDindex" or raw.upper() == "FX.USDINDEX":
        return ("FX", "DX-Y.NYB", "index")
    prefix, dot, rest = raw.partition(".")
    if not dot or not rest:
        return None
    p_up = prefix.upper()
    if p_up == "US":
        inv = {v: k for k, v in _US_INDEX_TO_FUTU.items()}
        if raw.upper() in inv:
            return ("US", inv[raw.upper()], "index")
        return ("US", rest.upper(), "equity")
    if p_up == "HK":
        inv = {v: k for k, v in _HK_INDEX_TO_FUTU.items()}
        if raw.upper() in inv:
            return ("HK", inv[raw.upper()], "index")
        return ("HK", f"{rest.zfill(5)}.HK", "equity")
    if p_up in ("SH", "SZ"):
        return ("CN", f"{rest}.{p_up}", "equity")
    return None


def _parse_int_code(payload: dict[str, Any]) -> int | None:
    for key in ("ret_code", "code", "ret_type"):
        val = payload.get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            return int(val)
        except (ValueError, TypeError):
            continue
    return None


def _opt_pos_float(raw: Any) -> float | None:
    if raw is None or raw == "" or isinstance(raw, bool):
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(val) or val <= 0:
        return None
    return val


def _parse_bar_timestamp_ns(raw: Any, calendar: str) -> int | None:
    """Parse a Futu bar timestamp (Unix ms, Unix s, or local/ISO string) into UTC nanoseconds."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = int(raw)
        if val <= 0:
            return None
        if val > 10**14:  # already ns
            return val
        if val > 10**11:  # Unix ms
            return val * 1_000_000
        return val * NS
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_bar_timestamp_ns(int(text), calendar)
    # ISO / YYYY-MM-DD[ HH:MM:SS]
    try:
        iso_text = text.replace(" ", "T")
        if iso_text.endswith("Z"):
            iso_text = iso_text[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            tz_name = calendars.timezone(calendar)
            dt = dt.replace(tzinfo=ZoneInfo(tz_name))
        return int(dt.astimezone(UTC).timestamp()) * NS
    except ValueError:
        return None


def _extract_kline_rows(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None, int | None]:
    """Extract ``(kline_rows, next_page_token, next_time)`` from a Futu ``history-kline`` response."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    rows = data.get("kline_list")
    if not isinstance(rows, list):
        rows = data.get("klines")
    if not isinstance(rows, list):
        rows = data.get("list")
    if not isinstance(rows, list):
        rows = []

    pagination = data.get("pagination") if isinstance(data.get("pagination"), dict) else (
        payload.get("pagination") if isinstance(payload.get("pagination"), dict) else {}
    )
    raw_token = pagination.get("next_page_token") or data.get("next_page_token") or payload.get("next_page_token")
    next_token = str(raw_token).strip() if raw_token not in (None, "") else None

    raw_nt = data.get("next_time")
    if raw_nt in (None, "", 0, "0"):
        raw_nt = pagination.get("next_time")
    if raw_nt in (None, "", 0, "0"):
        raw_nt = payload.get("next_time")
    next_time: int | None = None
    if raw_nt not in (None, "", 0, "0"):
        try:
            nt_int = int(raw_nt)
            if nt_int > 0:
                next_time = nt_int
        except (ValueError, TypeError):
            next_time = None

    return rows, next_token, next_time


def _align_bars(
    records: list[dict[str, Any]],
    calendar: str,
    timeframe: str,
) -> bars.Columns:
    """Convert raw Futu bar dicts into calendar-aligned, closed ``float64`` Market columns."""
    if not records:
        return bars.empty()

    times_raw: list[int] = []
    dates_raw: list[Any] = []
    opens: list[float] = []
    highs: list[float] = []
    lows: list[float] = []
    closes: list[float] = []
    volumes: list[float] = []
    turnovers: list[float] = []
    has_turnover = False

    cal_tz = ZoneInfo(calendars.timezone(calendar))
    is_daily = timeframe == "1d"

    for item in records:
        if not isinstance(item, dict):
            continue
        raw_t = item.get("time_key")
        if raw_t in (None, ""):
            raw_t = item.get("timestamp")
        if raw_t in (None, ""):
            raw_t = item.get("time")
        try:
            o = float(item["open"])
            h = float(item["high"])
            lo = float(item["low"])
            c = float(item["close"])
            v = float(item.get("volume") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
        if not (np.isfinite(o) and np.isfinite(h) and np.isfinite(lo) and np.isfinite(c)):
            continue
        ts_ns = _parse_bar_timestamp_ns(raw_t, calendar)
        if ts_ns is None:
            if is_daily and isinstance(item.get("date"), str) and len(item["date"]) >= 10:
                day_str = item["date"][:10]
            else:
                continue
        else:
            if is_daily:
                if isinstance(raw_t, str) and len(raw_t) >= 10 and raw_t[4:5] == "-":
                    day_str = raw_t[:10]
                elif isinstance(item.get("date"), str) and len(item["date"]) >= 10:
                    day_str = item["date"][:10]
                else:
                    day_str = datetime.fromtimestamp(ts_ns / NS, tz=UTC).astimezone(cal_tz).date().isoformat()
            else:
                day_str = ""
        if is_daily:
            try:
                day_val = np.datetime64(day_str, "D")
            except ValueError:
                continue
        else:
            day_val = None
        tv_raw = item.get("turnover")
        if tv_raw is not None and tv_raw != "":
            try:
                tv_val = float(tv_raw)
                if np.isfinite(tv_val):
                    has_turnover = True
                else:
                    tv_val = float("nan")
            except (TypeError, ValueError):
                tv_val = float("nan")
        else:
            tv_val = float("nan")

        times_raw.append(ts_ns or 0)
        dates_raw.append(day_val)
        opens.append(o)
        highs.append(h)
        lows.append(lo)
        closes.append(c)
        volumes.append(v if np.isfinite(v) else 0.0)
        turnovers.append(tv_val)

    if not opens:
        return bars.empty()

    values: dict[str, np.ndarray] = {
        "open": np.asarray(opens, dtype=np.float64),
        "high": np.asarray(highs, dtype=np.float64),
        "low": np.asarray(lows, dtype=np.float64),
        "close": np.asarray(closes, dtype=np.float64),
        "volume": np.asarray(volumes, dtype=np.float64),
    }
    if has_turnover:
        values["turnover"] = np.asarray(turnovers, dtype=np.float64)

    now = now_ns()
    if is_daily:
        day_arr = np.asarray(dates_raw, dtype="datetime64[D]")
        grid_open, grid_close = calendars.daily_times(calendar, day_arr)
        cols = bars.sort_unique({"time": grid_open, "close_time": grid_close, **values})
        return bars.take(cols, cols["close_time"] <= now)

    t_arr = np.asarray(times_raw, dtype=np.int64)
    step = timeframe_nanoseconds(timeframe)
    if step is None or not len(t_arr):
        return bars.empty()

    grid_open, grid_close = calendars.bar_grid(calendar, timeframe, int(t_arr.min()) - step, int(t_arr.max()) + step)
    if not len(grid_open):
        return bars.empty()

    # Match exact bar open timestamps first; if Futu returned bar-end timestamps (like OpenD time_key),
    # align shifted opens (t_arr - step) cleanly when that matches strictly more slots.
    slot_start = np.searchsorted(grid_open, t_arr)
    hit_start = (slot_start < len(grid_open)) & (grid_open[np.minimum(slot_start, len(grid_open) - 1)] == t_arr)

    shifted = t_arr - step
    slot_end = np.searchsorted(grid_open, shifted)
    hit_end = (slot_end < len(grid_open)) & (grid_open[np.minimum(slot_end, len(grid_open) - 1)] == shifted)

    if int(hit_end.sum()) > int(hit_start.sum()):
        inside, slot, matched_t = hit_end, slot_end[hit_end], shifted[hit_end]
    else:
        inside, slot, matched_t = hit_start, slot_start[hit_start], t_arr[hit_start]

    if not inside.any():
        return bars.empty()

    cols = {
        "time": matched_t,
        "close_time": grid_close[slot],
        **{name: arr[inside] for name, arr in values.items()},
    }
    cols = bars.sort_unique(cols)
    return bars.take(cols, cols["close_time"] <= now)


class FutuOpenApiSource(MeteredSource):
    """Official Futu HTTP OpenAPI data source (US / HK / CN equities & indices + USD Index DX-Y.NYB)."""

    id = "futu_openapi"
    default_rpm = 60
    base_url = BASE_URL
    secret_settings = ("appKey", "privateKey")
    descriptor = {
        "name": "Futu OpenAPI",
        "sourceIds": ["futu_openapi"],
        "kinds": ["bars", "quotes"],
        "assetClasses": ["equity", "fund", "index", "fx"],
        "credentials": "required",
        "paid": False,
        "supports": ["history", "quotes", "search", "configure"],
        "settings": [
            rpm_setting(60),
            {"name": "appKey", "label": mark("App Key"), "type": "string", "secret": True, "required": True},
            {
                "name": "privateKey",
                "label": mark("Private Key (PEM)"),
                "type": "string",
                "secret": True,
                "multiline": True,
                "required": True,
            },
        ],
    }

    def __init__(self, market):
        super().__init__(market)
        self._time_offset_ms: int = 0
        self._cached_key_raw: str | None = None
        self._cached_key_obj: ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey | None = None

    async def describe(self, source_id: str) -> dict:
        periods = [
            ("1m", "P180D", 1000),
            ("5m", "P365D", 1000),
            ("15m", "P365D", 1000),
            ("30m", "P365D", 1000),
            ("1h", "P365D", 1000),
            ("1d", "P3650D", 1000),
        ]
        eq_scope = {"markets": ["US", "HK", "CN"], "assetClasses": ["equity", "fund", "index"]}
        fx_scope = {"markets": ["FX"], "assetClasses": ["index"]}
        return coverage(
            [
                row(eq_scope, "bars", periods),
                row(fx_scope, "bars", periods),
                row(eq_scope, "quotes", live="realtime"),
                row(fx_scope, "quotes", live="realtime"),
            ],
            concurrency=2,
            rpm=self.rpm,
        )

    async def _credentials(self) -> tuple[str, ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey]:
        app_key = (await self.secret(self.id, "appKey") or "").strip()
        priv_raw = await self.secret(self.id, "privateKey") or ""
        if not app_key or not priv_raw.strip():
            raise MarketError(
                "unauthorized",
                t("Futu OpenAPI needs both App Key and Private Key in its settings"),
                source_id=self.id,
                status=401,
            )
        if priv_raw != self._cached_key_raw or self._cached_key_obj is None:
            self._cached_key_obj = _load_private_key(priv_raw)
            self._cached_key_raw = priv_raw
        return app_key, self._cached_key_obj

    async def _sync_server_time(self) -> int:
        """Fetch Futu server time strictly via ``self.egress`` and update local clock offset."""
        url = f"{self.base_url}{SERVER_TIME_PATH}"
        status, body, _headers = await self.request(
            self.egress.request,
            url,
            method="GET",
            timeout=15.0,
            accept_status=(),
        )
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketError(
                "source_unavailable",
                t("{Source} sent data TALYX can't read", Source=self.descriptor["name"]),
                source_id=self.id,
                status=status,
                details={"reason": "unreadable_json"},
            ) from exc
        data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else payload
        raw_ms = data.get("server_time_ms") if isinstance(data, dict) else None
        if raw_ms is None and isinstance(data, dict):
            raw_ms = data.get("server_time")
        try:
            server_ms = int(raw_ms)
        except (TypeError, ValueError) as exc:
            raise MarketError(
                "source_unavailable",
                t("{Source} sent data TALYX can't read", Source=self.descriptor["name"]),
                source_id=self.id,
                details={"reason": "unreadable_json"},
            ) from exc
        if server_ms < 10**11:
            server_ms *= 1000
        self._time_offset_ms = server_ms - int(time.time() * 1000)
        return server_ms

    def _classify_error(
        self,
        status: int,
        code: int | None,
        message: str,
        headers: Any,
    ) -> MarketError:
        name = self.descriptor["name"]
        if status == 429 or code in _RATE_LIMIT_CODES:
            return MarketError(
                "rate_limited",
                t("Rate limited"),
                source_id=self.id,
                status=429,
                retry_at=retry_at_of(headers),
            )
        if status == 401 or code in _AUTH_CODES:
            return MarketError(
                "unauthorized",
                t("{Source} rejected the key", Source=name),
                source_id=self.id,
                status=401,
                details={"retCode": code, "upstreamMessage": message[:200]} if code is not None else None,
            )
        if status == 403 or code in _FORBIDDEN_CODES:
            return MarketError(
                "forbidden",
                t("{Source} denied access for this request", Source=name),
                source_id=self.id,
                status=403,
                details={"retCode": code, "upstreamMessage": message[:200]} if code is not None else None,
            )
        if status == 404 or code in _NOT_FOUND_CODES:
            return MarketError(
                "not_found",
                t("{Source} has no data for this symbol", Source=name),
                source_id=self.id,
                status=404,
                details={"retCode": code, "upstreamMessage": message[:200]} if code is not None else None,
            )
        return MarketError(
            "source_unavailable",
            t("{Source} returned an error ({code})", Source=name, code=code if code is not None else status),
            source_id=self.id,
            status=status if status >= 400 else None,
            details={"retCode": code, "upstreamMessage": message[:200]} if message else None,
        )

    async def _signed_json(
        self,
        method: str,
        path: str,
        *,
        params: list[tuple[str, str]] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Execute a signed Futu HTTP OpenAPI request through ``self.egress``, syncing time once on 401/-12006."""
        app_key, private_key = await self._credentials()
        upper_method = method.upper()
        query_string = urllib.parse.urlencode(params or [], doseq=False)
        url = f"{self.base_url}{path}?{query_string}" if query_string else f"{self.base_url}{path}"
        body_bytes = (
            json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            if json_body is not None
            else b""
        )
        body_part = hashlib.sha256(body_bytes).hexdigest() if body_bytes else ""

        for attempt in range(2):
            ts_ms = str(int(time.time() * 1000) + self._time_offset_ms)
            nonce = uuid.uuid4().hex
            payload_bytes = f"{ts_ms}\n{upper_method}\n{path}\n{query_string}\n{body_part}".encode()
            signature = _sign_payload(private_key, payload_bytes)
            headers = {
                "X-Api-Key": app_key,
                "X-Timestamp": ts_ms,
                "X-Nonce": nonce,
                "Authorization": signature,
            }
            if json_body is not None:
                headers["Content-Type"] = "application/json"

            status, raw_body, resp_headers = await self.request(
                self.egress.request,
                url,
                method=upper_method,
                headers=headers,
                data=body_bytes if json_body is not None else None,
                timeout=timeout,
                accept_status=(400, 401, 403, 404, 429),
            )

            parsed: dict[str, Any] | None = None
            if raw_body:
                try:
                    loaded = json.loads(raw_body.decode("utf-8"))
                    if isinstance(loaded, dict):
                        parsed = loaded
                except (UnicodeDecodeError, json.JSONDecodeError):
                    parsed = None

            ret_code = _parse_int_code(parsed) if parsed is not None else None
            msg = str((parsed or {}).get("ret_msg") or (parsed or {}).get("message") or "").strip()

            is_clock_auth_fail = status == 401 or (ret_code in _CLOCK_SKEW_CODES)
            if is_clock_auth_fail and attempt == 0:
                await self._sync_server_time()
                continue

            if status >= 400:
                raise self._classify_error(status, ret_code, msg, resp_headers)

            if parsed is None:
                raise MarketError(
                    "source_unavailable",
                    t("{Source} sent data TALYX can't read", Source=self.descriptor["name"]),
                    source_id=self.id,
                    details={"reason": "unreadable_json"},
                )

            if ret_code is not None and ret_code != 0:
                raise self._classify_error(status, ret_code, msg, resp_headers)

            return parsed

        raise MarketError(
            "unauthorized",
            t("{Source} rejected the key", Source=self.descriptor["name"]),
            source_id=self.id,
            status=401,
        )

    # ── search ──────────────────────────────────────────────────────────────

    async def search(self, source_id: str, query: str, scope: dict, limit: int) -> list[dict]:
        q = (query or "").strip()
        if not q:
            return []
        upper = q.upper()
        markets = set(scope.get("markets") or ())
        if upper in _DXY_ALIASES and (not markets or "FX" in markets):
            return [{
                "type": "listing",
                "market": "FX",
                "code": "DX-Y.NYB",
                "name": "US Dollar Index",
                "assetClass": "index",
                "securityType": "index",
                "currency": "USD",
                "calendarId": "24_7",
            }]
        return []

    # ── history ─────────────────────────────────────────────────────────────

    async def history(
        self,
        source_id: str,
        target: Target,
        kind: str,
        timeframe: str | None,
        price_basis: str,
        start: int,
        end: int,
        archive: tuple[str, int] | None = None,
    ) -> History:
        if kind != "bars" or timeframe not in _KTYPE:
            raise MarketError(
                "unsupported",
                t("{Source} doesn't provide {kind}", Source=self.descriptor["name"], kind=t(kind.replace("_", " "))),
                source_id=self.id,
            )
        if price_basis != "last":
            raise MarketError(
                "unsupported",
                t("{Source} only provides last price bars", Source=self.descriptor["name"]),
                source_id=self.id,
            )

        stop = min(end, now_ns())
        if stop <= start:
            return empty_history("source_has_none")

        chunk_end = min(stop, start + _CHUNK_SPAN[timeframe])
        spans = target.code_spans(start, chunk_end)
        code, span_start, span_end = spans[0]
        chunk_end = span_end

        fcode = futu_openapi_code(target.market, code)
        calendar = "24_7" if fcode == "FX.USDindex" else str(target.instrument.get("calendarId") or "24_7")
        cal_tz = ZoneInfo(calendars.timezone(calendar))

        start_date = datetime.fromtimestamp(span_start / NS, tz=UTC).astimezone(cal_tz).date()
        end_date = datetime.fromtimestamp(max(span_start, chunk_end - 1) / NS, tz=UTC).astimezone(cal_tz).date()
        # For intraday minute/hour bars, Futu OpenAPI treats `end` as exclusive 00:00 of that date.
        query_end_date = end_date + timedelta(days=1) if timeframe != "1d" else end_date

        path = HISTORY_KLINE_PATH.format(symbol=urllib.parse.quote(fcode, safe=""))
        ktype = str(_KTYPE[timeframe])

        collected: list[dict[str, Any]] = []
        page_token: str | None = None
        next_time: int | None = None
        seen_cursors: set[tuple[str, str]] = set()

        for _ in range(_MAX_PAGES_PER_CHUNK):
            query_params: list[tuple[str, str]] = [
                ("ktype", ktype),
                ("autype", "0"),
                ("start", start_date.isoformat()),
                ("end", query_end_date.isoformat()),
            ]
            # Strict mutual exclusion: NEVER send page_token and next_time together.
            if page_token is not None:
                query_params.append(("page_token", page_token))
            elif next_time is not None:
                query_params.append(("next_time", str(next_time)))

            try:
                payload = await self._signed_json("GET", path, params=query_params)
            except MarketError as exc:
                if exc.code == "not_found" and not collected:
                    return empty_history("source_has_none")
                raise

            rows, new_token, new_next_time = _extract_kline_rows(payload)
            if rows:
                collected.extend(rows)

            if new_token:
                cursor_key = ("page_token", new_token)
                if cursor_key in seen_cursors:
                    break
                seen_cursors.add(cursor_key)
                page_token = new_token
                next_time = None
            elif new_next_time is not None:
                cursor_key = ("next_time", str(new_next_time))
                if cursor_key in seen_cursors:
                    break
                seen_cursors.add(cursor_key)
                next_time = new_next_time
                page_token = None
            else:
                break

        columns = _align_bars(collected, calendar, timeframe)
        columns = bars.window(columns, start, chunk_end)
        next_cursor = chunk_end if chunk_end < stop else None
        result = History(columns, next=next_cursor)
        if not bars.length(columns) and result.next is None:
            result.empty_reason = "source_has_none"
        return result

    # ── quotes ──────────────────────────────────────────────────────────────

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        out: dict[str, dict] = {}
        mapping: list[tuple[Target, str]] = []
        for target in targets:
            iid = target.instrument["instrumentId"]
            try:
                fcode = futu_openapi_code(target.market, target.code_at())
            except MarketError as exc:
                out[iid] = {"problem": exc.problem()}
                continue
            mapping.append((target, fcode))

        for idx in range(0, len(mapping), _MAX_SNAPSHOT_BATCH):
            batch = mapping[idx:idx + _MAX_SNAPSHOT_BATCH]
            codes = [fcode for _target, fcode in batch]
            payload = await self._signed_json("POST", SNAPSHOT_PATH, json_body={"code_list": codes})
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            snaps = data.get("snapshot_list") if isinstance(data.get("snapshot_list"), list) else []
            by_code = {str(s.get("code") or ""): s for s in snaps if isinstance(s, dict)}
            for target, fcode in batch:
                iid = target.instrument["instrumentId"]
                snap = by_code.get(fcode)
                if snap is None:
                    out[iid] = {
                        "problem": MarketError(
                            "no_data",
                            t("No quote returned for {symbol}", symbol=target.instrument["symbol"]),
                            source_id=self.id,
                        ).problem()
                    }
                    continue
                price_f = _opt_pos_float(snap.get("last_price"))
                if price_f is None:
                    out[iid] = {
                        "problem": MarketError(
                            "no_data",
                            t("No quote returned for {symbol}", symbol=target.instrument["symbol"]),
                            source_id=self.id,
                        ).problem()
                    }
                    continue
                as_of = _parse_bar_timestamp_ns(
                    snap.get("update_time"),
                    str(target.instrument.get("calendarId") or "24_7"),
                ) or now_ns()
                prev_f = _opt_pos_float(snap.get("prev_close_price"))
                bid_f = _opt_pos_float(snap.get("bid_price"))
                ask_f = _opt_pos_float(snap.get("ask_price"))
                change_val = (price_f - prev_f) if prev_f is not None else None
                change_pct = ((change_val / prev_f) * 100.0) if (change_val is not None and prev_f) else None
                out[iid] = {
                    "quote": make_quote(
                        price=price_f,
                        last=price_f,
                        bid=bid_f,
                        ask=ask_f,
                        change=change_val,
                        change_percent=change_pct,
                        as_of=as_of,
                        delayed=False,
                        basis="previous_session_close" if prev_f is not None else None,
                    )
                }
        return out
