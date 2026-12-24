"""Offline unit tests for Futu HTTP OpenAPI official source (A2 / Issue #21)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, NS, MarketError, ns_of_date
from modules.market.backend.routing import Gate
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.futu_openapi import (
    FutuOpenApiSource,
    _load_private_key,
    _normalize_pem,
    from_futu_openapi_code,
    futu_openapi_code,
)
from vocabulary.instruments import MarketInstrument


def _gen_ed25519_pem() -> tuple[ed25519.Ed25519PrivateKey, str]:
    priv = ed25519.Ed25519PrivateKey.generate()
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return priv, pem


def _gen_rsa_pem() -> tuple[rsa.RSAPrivateKey, str]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    return priv, pem


class _MemorySecrets:
    def __init__(self) -> None:
        self._data: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self._data.get(key)

    async def set(self, key: str, value: str) -> None:
        self._data[key] = value

    async def delete(self, key: str) -> None:
        self._data.pop(key, None)


class _MockEgress:
    """Deterministic offline Egress double matching Market's Egress interface."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[dict] = []

    def resolver_for(self, source_id: str):
        return lambda _url: None

    def set_source_policy(self, source_id: str, policy) -> None:
        return None

    def set_source_ssl(self, source_id: str, ssl_factory) -> None:
        return None

    def set_policy(self, policy) -> None:
        return None

    async def request(
        self,
        source_id: str,
        url: str,
        *,
        method: str = "GET",
        params: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        timeout: float = 30.0,
        accept_status: tuple[int, ...] = (),
    ) -> tuple[int, bytes, dict[str, str]]:
        full_url = url
        if params:
            qs = urllib.parse.urlencode(list(params.items()))
            full_url = f"{url}?{qs}"
        parsed = urllib.parse.urlsplit(full_url)
        query_dict = dict(urllib.parse.parse_qsl(parsed.query))
        rec = {
            "source_id": source_id,
            "method": method,
            "url": full_url,
            "path": parsed.path,
            "query": parsed.query,
            "params": query_dict,
            "headers": dict(headers or {}),
            "data": data,
            "timeout": timeout,
        }
        self.requests.append(rec)
        status, body, resp_headers = self.handler(rec)
        raw = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
        return status, raw, (resp_headers or {"Content-Type": "application/json"})

    async def close(self) -> None:
        return None


class _FakeRegistry:
    def __init__(self) -> None:
        self._gate = Gate(concurrency=4, rpm=600)

    def entry(self, _source_id: str):
        return type("_Entry", (), {"gate": self._gate})()


class _FakeMarket:
    def __init__(self, egress: _MockEgress) -> None:
        self.egress = egress
        self.registry = _FakeRegistry()
        self._secrets: dict[str, str] = {}

    async def secret_get(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def secrets_set(self, key: str, value: str | None) -> None:
        if value is None:
            self._secrets.pop(key, None)
        else:
            self._secrets[key] = value

    async def secrets_delete(self, key: str) -> None:
        self._secrets.pop(key, None)

    async def secret_configured(self, key: str) -> bool:
        return bool(self._secrets.get(key))

    def source_ref(self, source_id: str) -> dict:
        return {"sourceId": source_id, "name": "Futu OpenAPI"}


def _make_source(eg: _MockEgress) -> FutuOpenApiSource:
    return FutuOpenApiSource(_FakeMarket(eg))


def _target(symbol: str, venue: str, asset_class: str = "equity", calendar_id: str = "XNYS") -> Target:
    iid = f"vi2_{hashlib.md5(f'{venue}:{symbol}'.encode()).hexdigest()}"
    wire = MarketInstrument(
        instrumentId=iid,
        identityVersion=2,
        venueId=venue,
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass=asset_class,
        contractOrientation="none",
        calendarId=calendar_id,
        adjustmentEligible=(asset_class == "equity"),
    ).wire_dict()
    return Target(wire, [])


# ── 1 & 2. Ed25519 and RSA-SHA256 signing verification ────────────────────────


def test_ed25519_signing_format_and_verification():
    priv, pem = _gen_ed25519_pem()
    pub = priv.public_key()

    def handler(req):
        return 200, {
            "code": 0,
            "data": {
                "kline_list": [
                    {"time": "2026-04-15 00:00:00", "open": 100.0, "high": 102.0, "low": 99.5, "close": 101.25, "volume": 12000, "turnover": 1215000.0}
                ]
            },
        }, None

    async def scenario():
        eg = _MockEgress(handler)
        src = _make_source(eg)
        await src.configure("futu_openapi", {"appKey": "my-app-key", "privateKey": pem})
        hist = await src.history("futu_openapi", _target("AAPL", "US"), "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert hist.columns["close"].tolist() == [101.25]
        assert len(eg.requests) == 1

        req = eg.requests[0]
        hdr = req["headers"]
        assert req["source_id"] == "futu_openapi"
        assert hdr["X-Api-Key"] == "my-app-key"
        assert hdr["X-Timestamp"].isdigit()
        assert len(hdr["X-Nonce"]) >= 16
        assert not hdr["Authorization"].startswith("Bearer ")

        expected_msg = f"{hdr['X-Timestamp']}\nGET\n{req['path']}\n{req['query']}\n".encode()
        sig = base64.b64decode(hdr["Authorization"])
        pub.verify(sig, expected_msg)

    asyncio.run(scenario())


def test_rsa_sha256_signing_format_and_verification():
    priv, pem = _gen_rsa_pem()
    pub = priv.public_key()

    def handler(req):
        return 200, {
            "ret_type": 0,
            "data": {
                "snapshot_list": [
                    {"code": "US.AAPL", "last_price": 215.5, "prev_close_price": 210.0, "volume": 500, "turnover": 107750.0}
                ]
            },
        }, None

    async def scenario():
        eg = _MockEgress(handler)
        src = _make_source(eg)
        await src.configure("futu_openapi", {"appKey": "rsa-app-key", "privateKey": pem})
        tgt = _target("AAPL", "US")
        quotes = await src.quotes("futu_openapi", [tgt], "last")
        iid = tgt.instrument["instrumentId"]
        assert quotes[iid]["quote"]["price"] == "215.5"

        req = eg.requests[0]
        hdr = req["headers"]
        body_sha = hashlib.sha256(req["data"] or b"").hexdigest()
        expected_msg = f"{hdr['X-Timestamp']}\nPOST\n{req['path']}\n{req['query']}\n{body_sha}".encode()
        sig = base64.b64decode(hdr["Authorization"])
        pub.verify(sig, expected_msg, padding.PKCS1v15(), hashes.SHA256())

    asyncio.run(scenario())


# ── 3. _normalize_pem edge cases ──────────────────────────────────────────────


def test_normalize_pem_handles_single_line_escaped_headerless_and_invalid():
    _, pem = _gen_ed25519_pem()
    lines = [ln.strip() for ln in pem.strip().splitlines()]
    body_b64 = "".join(lines[1:-1])

    # Single-line space-separated paste
    single_line = f"{lines[0]} {body_b64} {lines[-1]}"
    assert isinstance(_load_private_key(single_line), ed25519.Ed25519PrivateKey)

    # Literal \n escaped paste
    escaped = "\\n".join(lines)
    assert isinstance(_load_private_key(escaped), ed25519.Ed25519PrivateKey)

    # Raw base64 without BEGIN/END headers
    assert isinstance(_load_private_key(body_b64), ed25519.Ed25519PrivateKey)

    # Empty key -> unauthorized
    with pytest.raises(MarketError) as exc_empty:
        _normalize_pem("   ")
    assert exc_empty.value.code == "unauthorized"

    # Garbage PEM -> unauthorized
    bad_pem = f"{'-' * 5}BEGIN {'PRIVATE KEY'}{'-' * 5}\nnot-valid-key\n{'-' * 5}END {'PRIVATE KEY'}{'-' * 5}"
    with pytest.raises(MarketError) as exc_bad:
        _load_private_key(bad_pem)
    assert exc_bad.value.code == "unauthorized"


# ── 4. Code mapping & unsupported markets ─────────────────────────────────────


def test_code_mapping_preserves_brk_b_dxy_hk_cn_and_rejects_bj():
    assert futu_openapi_code("US", "BRK.B") == "US.BRK.B"
    assert futu_openapi_code("US", "AAPL") == "US.AAPL"
    assert futu_openapi_code("HK", "00700.HK") == "HK.00700"
    assert futu_openapi_code("HK", "700.HK") == "HK.00700"
    assert futu_openapi_code("CN", "600519.SH") == "SH.600519"
    assert futu_openapi_code("CN", "000001.SZ") == "SZ.000001"
    assert futu_openapi_code("HK", "^HSI") == "HK.800000"
    assert futu_openapi_code("CN", "000001.SH") == "SH.000001"
    assert futu_openapi_code("FX", "DX-Y.NYB") == "FX.USDindex"

    assert from_futu_openapi_code("US.BRK.B") == ("US", "BRK.B", "equity")
    assert from_futu_openapi_code("HK.00700") == ("HK", "00700.HK", "equity")
    assert from_futu_openapi_code("SH.600519") == ("CN", "600519.SH", "equity")
    assert from_futu_openapi_code("FX.USDindex") == ("FX", "DX-Y.NYB", "index")

    with pytest.raises(MarketError) as exc_bj:
        futu_openapi_code("CN", "920000.BJ")
    assert exc_bj.value.code == "unsupported"

    with pytest.raises(MarketError) as exc_mkt:
        futu_openapi_code("TW", "2330.TW")
    assert exc_mkt.value.code == "unsupported"

    with pytest.raises(MarketError) as exc_idx:
        futu_openapi_code("US", "^UNKNOWN")
    assert exc_idx.value.code == "unsupported"


# ── 5. DX-Y.NYB 24_7 UTC daily boundary & float64 full precision ──────────────


def test_dxy_daily_uses_24_7_utc_boundary_and_float64_precision():
    _, pem = _gen_ed25519_pem()
    seen_urls: list[str] = []

    def handler(req):
        seen_urls.append(req["url"])
        return 200, {
            "code": 0,
            "data": {
                "kline_list": [
                    {
                        "time": "2026-04-14 00:00:00",
                        "open": 104.123456,
                        "high": 104.987654,
                        "low": 103.876543,
                        "close": 104.567891,
                        "volume": 0,
                        "turnover": 0.0,
                    }
                ]
            },
        }, None

    async def scenario():
        src = _make_source(_MockEgress(handler))
        await src.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        tgt = _target("DX-Y.NYB", "FX", "index", calendar_id="24_7")
        hist = await src.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-13"), ns_of_date("2026-04-16"))
        assert "/quote/FX.USDindex/history-kline" in seen_urls[0]
        assert len(hist.columns["time"]) == 1
        assert hist.columns["time"].dtype == np.int64
        assert hist.columns["close"].dtype == np.float64
        # Exact UTC midnight boundary (24_7 calendar) matching Yahoo DX-Y.NYB
        expected_open = int(datetime(2026, 4, 14, 0, 0, tzinfo=UTC).timestamp()) * NS
        assert int(hist.columns["time"][0]) == expected_open
        assert int(hist.columns["close_time"][0]) == expected_open + DAY_NS
        # No 4-decimal truncation
        assert float(hist.columns["close"][0]) == pytest.approx(104.567891, rel=0, abs=1e-9)

    asyncio.run(scenario())


# ── 6. Intraday bar_grid alignment, end+1 day query, and close_time <= now_ns ─


def test_intraday_alignment_end_exclusive_and_future_bar_clipping():
    _, pem = _gen_ed25519_pem()
    seen_params: list[dict] = []

    def handler(req):
        seen_params.append(req["params"])
        return 200, {
            "code": 0,
            "data": {
                "kline_list": [
                    {"time": "2026-04-15 09:30:00", "open": 10.0, "high": 10.2, "low": 9.9, "close": 10.1, "volume": 1000, "turnover": 10100.0},
                    {"time": "2026-04-15 09:35:00", "open": 10.1, "high": 10.3, "low": 10.0, "close": 10.2, "volume": 1200, "turnover": 12240.0},
                    # Future bar well beyond now_ns() -> must be clipped out
                    {"time": "2099-01-02 09:35:00", "open": 99.0, "high": 99.0, "low": 99.0, "close": 99.0, "volume": 10, "turnover": 990.0},
                ]
            },
        }, None

    async def scenario():
        src = _make_source(_MockEgress(handler))
        await src.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        tgt = _target("600519.SH", "CN", "equity", calendar_id="XSHG")
        hist = await src.history("futu_openapi", tgt, "bars", "5m", "last", ns_of_date("2026-04-15"), ns_of_date("2026-04-16"))
        assert seen_params[0]["ktype"] == "6"
        assert seen_params[0]["autype"] == "0"
        # Exclusive end_date + 1 day passed for intraday
        assert seen_params[0]["end"] == "2026-04-17"
        assert len(hist.columns["time"]) == 2
        assert int(hist.columns["close_time"][0] - hist.columns["time"][0]) == 5 * 60 * NS

    asyncio.run(scenario())


# ── 7. HTTP 401 / -12006 server-time sync retry once via egress ──────────────


def test_401_and_12006_sync_server_time_via_egress_and_retry_once():
    _, pem = _gen_ed25519_pem()
    state = {"kline_calls": 0, "time_calls": 0}

    def handler(req):
        if "/server-time" in req["url"]:
            state["time_calls"] += 1
            return 200, {"server_time_ms": str(int(datetime.now(UTC).timestamp() * 1000) + 12000)}, None
        state["kline_calls"] += 1
        if state["kline_calls"] == 1:
            return 401, {"code": -12006, "message": "timestamp expired"}, None
        return 200, {
            "code": 0,
            "data": {"kline_list": [{"time": "2026-04-15 00:00:00", "open": 50.0, "high": 51.0, "low": 49.0, "close": 50.5, "volume": 100, "turnover": 5050.0}]},
        }, None

    async def scenario():
        eg = _MockEgress(handler)
        src = _make_source(eg)
        await src.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        tgt = _target("AAPL", "US")
        hist = await src.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert state["time_calls"] == 1
        assert state["kline_calls"] == 2
        assert len(hist.columns["time"]) == 1
        # Server-time call went through egress with source_id="futu_openapi"
        time_reqs = [r for r in eg.requests if "/server-time" in r["url"]]
        assert len(time_reqs) == 1 and time_reqs[0]["source_id"] == "futu_openapi"

        # Persistent 401 fails after 1 retry with unauthorized
        def always_401(req):
            if "/server-time" in req["url"]:
                return 200, {"server_time_ms": "1700000000000"}, None
            return 401, {"ret_type": -12006, "ret_msg": "bad signature"}, None

        src2 = _make_source(_MockEgress(always_401))
        await src2.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        with pytest.raises(MarketError) as exc:
            await src2.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert exc.value.code == "unauthorized"

    asyncio.run(scenario())


# ── 8 & 9. 429 throttle & error classification ────────────────────────────────


def test_http_429_403_404_and_business_error_classification():
    _, pem = _gen_ed25519_pem()
    tgt = _target("AAPL", "US")

    async def scenario():
        # 429 rate limited
        src_429 = _make_source(_MockEgress(lambda _r: (429, {"ret_msg": "too fast"}, {"Retry-After": "12"})))
        await src_429.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        with pytest.raises(MarketError) as exc_429:
            await src_429.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert exc_429.value.code == "rate_limited"
        assert exc_429.value.retry_at is not None

        # 403 forbidden
        src_403 = _make_source(_MockEgress(lambda _r: (403, {"ret_msg": "no entitlement"}, None)))
        await src_403.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        with pytest.raises(MarketError) as exc_403:
            await src_403.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert exc_403.value.code == "forbidden"

        # 404 returns empty history with empty_reason="source_has_none"
        src_404 = _make_source(_MockEgress(lambda _r: (404, {"ret_msg": "not found"}, None)))
        await src_404.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        h_404 = await src_404.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert len(h_404.columns["time"]) == 0
        assert h_404.empty_reason == "source_has_none"

        # Unknown non-zero Futu business code
        src_biz = _make_source(_MockEgress(lambda _r: (200, {"code": -9999, "message": "internal"}, None)))
        await src_biz.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        with pytest.raises(MarketError) as exc_biz:
            await src_biz.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert exc_biz.value.code == "source_unavailable"

    asyncio.run(scenario())


# ── 10 & 11. Pagination (page_token vs next_time) & multi-window History.next ─


def test_pagination_page_token_and_next_time_mutual_exclusion_and_window_next():
    _, pem = _gen_ed25519_pem()
    seen_params: list[dict] = []

    def handler(req):
        p = dict(req["params"])
        seen_params.append(p)
        if len(seen_params) == 1:
            return 200, {
                "code": 0,
                "data": {
                    "kline_list": [{"time": "2026-04-13 00:00:00", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 10, "turnover": 105.0}],
                    "next_page_token": "tok-page-2",
                    "next_time": 1776124800,
                },
            }, None
        if len(seen_params) == 2:
            # Verify page_token and next_time are NEVER sent together
            assert "page_token" in p and "next_time" not in p
            return 200, {
                "code": 0,
                "data": {
                    "kline_list": [{"time": "2026-04-14 00:00:00", "open": 10.5, "high": 11.5, "low": 10.0, "close": 11.0, "volume": 20, "turnover": 220.0}],
                    "next_time": 1776211200,
                },
            }, None
        # Third call uses next_time only (since page_token wasn't present on page 2)
        assert "next_time" in p and "page_token" not in p
        return 200, {
            "code": 0,
            "data": {
                "kline_list": [{"time": "2026-04-15 00:00:00", "open": 11.0, "high": 12.0, "low": 10.5, "close": 11.8, "volume": 30, "turnover": 354.0}],
            },
        }, None

    async def scenario():
        src = _make_source(_MockEgress(handler))
        await src.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        tgt = _target("AAPL", "US")
        hist = await src.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-13"), ns_of_date("2026-04-16"))
        assert len(seen_params) == 3
        assert hist.columns["close"].tolist() == [10.5, 11.0, 11.8]

        # Long intraday request (> 30d for 1m) emits History.next continuation cursor
        src_win = _make_source(_MockEgress(lambda _r: (200, {"ret_type": 0, "data": {"list": []}}, None)))
        await src_win.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        hist_win = await src_win.history("futu_openapi", tgt, "bars", "1m", "last", ns_of_date("2026-01-01"), ns_of_date("2026-03-15"))
        assert hist_win.next is not None
        assert hist_win.next > ns_of_date("2026-01-01")
        assert hist_win.next < ns_of_date("2026-03-15")

    asyncio.run(scenario())


# ── 12 & 13. Quotes & Search for DXY / DX-Y.NYB ───────────────────────────────


def test_quotes_and_search_dxy():
    _, pem = _gen_ed25519_pem()

    def handler(req):
        body = json.loads((req["data"] or b"{}").decode())
        assert body["code_list"] == ["FX.USDindex", "US.BRK.B"]
        return 200, {
            "ret_type": 0,
            "data": {
                "snapshot_list": [
                    {"code": "FX.USDindex", "last_price": 104.3215, "prev_close_price": 104.0, "volume": 0, "turnover": 0},
                    {"code": "US.BRK.B", "last_price": 420.5, "prev_close_price": 418.0, "volume": 1000, "turnover": 420500},
                ]
            },
        }, None

    async def scenario():
        src = _make_source(_MockEgress(handler))
        await src.configure("futu_openapi", {"appKey": "k", "privateKey": pem})

        # Search finds DX-Y.NYB offline
        hits = await src.search("futu_openapi", "DXY", {}, 10)
        assert len(hits) == 1
        assert hits[0]["code"] == "DX-Y.NYB"
        assert hits[0]["market"] == "FX"

        # Quotes maps FX.USDindex and US.BRK.B back to instrumentIds
        t_dxy = _target("DX-Y.NYB", "FX", "index", calendar_id="24_7")
        t_brk = _target("BRK.B", "US")
        res = await src.quotes("futu_openapi", [t_dxy, t_brk], "last")
        assert res[t_dxy.instrument["instrumentId"]]["quote"]["price"] == "104.3215"
        assert res[t_brk.instrument["instrumentId"]]["quote"]["price"] == "420.5"

    asyncio.run(scenario())


# ── 14. SourceAdmin coexistence, manifest parity, and conformance test ────────


def test_source_admin_coexistence_manifest_parity_and_conformance(tmp_path):
    _, pem = _gen_ed25519_pem()

    def handler(req):
        if "/history-kline" in req["url"]:
            if "US.AAPL" in req["url"] or "HK.00700" in req["url"] or "SH.600519" in req["url"] or "FX.USDindex" in req["url"]:
                return 200, {
                    "code": 0,
                    "data": {
                        "kline_list": [
                            {"time": "2026-04-14 00:00:00", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 500, "turnover": 50500.0},
                            {"time": "2026-04-15 00:00:00", "open": 101.0, "high": 103.0, "low": 100.0, "close": 102.5, "volume": 600, "turnover": 61500.0},
                        ]
                    },
                }, None
            # Unknown test symbol -> 404
            return 404, {"ret_type": -1, "ret_msg": "symbol not found"}, None
        return 200, {"ret_type": 0, "data": {"snapshot_list": []}}, None

    async def scenario():
        eg = _MockEgress(handler)
        market = Market(None, tmp_path, egress=eg)
        await market.start(load_catalogs=False)
        try:
            # Both Futu (OpenD) and Futu OpenAPI coexist as separate official sources
            assert "futu" in market.registry.entries
            assert "futu_openapi" in market.registry.entries
            assert market.registry.entries["futu"].source.descriptor["name"] == "Futu (OpenD)"
            assert market.registry.entries["futu_openapi"].source.descriptor["name"] == "Futu OpenAPI"

            # Verify manifest talyx.module.json parity for futu_openapi settings
            manifest = json.loads(Path("modules/market/talyx.module.json").read_text(encoding="utf-8"))
            decl = next(s["descriptor"] for s in manifest["provides"]["market.data_source"] if s["id"] == "futu_openapi")
            live = market.registry.entries["futu_openapi"].source.descriptor
            assert decl["name"] == live["name"]
            assert decl["settings"] == live["settings"]
            priv_field = next(f for f in live["settings"] if f["name"] == "privateKey")
            assert priv_field["multiline"] is True
            assert priv_field["secret"] is True

            # Configure both secrets and run SourceAdmin conformance test
            await market.admin.configure("futu_openapi", {"appKey": "test-app", "privateKey": pem}, allow_secrets=True)
            report = await market.admin.test("futu_openapi")
            assert report["unreachable"] is None
            assert report["failed"] == []
            assert report["passed"] > 0
        finally:
            await market.close()

    asyncio.run(scenario())


def test_futu_openapi_response_and_value_guards():
    """HTTP 200 with ret_type != 0 fails cleanly; 'list' kline rows, bad dates, and non-numeric quotes are guarded."""
    _, pem = _gen_ed25519_pem()

    async def scenario():
        # 1. HTTP 200 with ret_type=-1 must raise MarketError instead of treating as success.
        src_err = _make_source(_MockEgress(lambda _r: (200, {"ret_type": -1, "ret_msg": "internal failure"}, None)))
        await src_err.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        tgt = _target("AAPL", "US")
        with pytest.raises(MarketError):
            await src_err.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))

        # 2. 'list' kline fallback + malformed daily date skipped without crashing valid rows.
        src_list = _make_source(
            _MockEgress(
                lambda _r: (
                    200,
                    {
                        "ret_type": 0,
                        "data": {
                            "list": [
                                {"date": "bad-date-xx", "open": 10.0, "high": 11.0, "low": 9.0, "close": 10.5, "volume": 10},
                                {"date": "2026-04-14", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.5, "volume": 50},
                            ]
                        },
                    },
                    None,
                )
            )
        )
        await src_list.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        hist = await src_list.history("futu_openapi", tgt, "bars", "1d", "last", ns_of_date("2026-04-14"), ns_of_date("2026-04-16"))
        assert hist.columns["close"].tolist() == [101.5]

        # 3. Malformed / NaN / non-positive quote values return clean problem instead of ValueError.
        src_q = _make_source(
            _MockEgress(
                lambda _r: (
                    200,
                    {
                        "code": 0,
                        "data": {
                            "snapshot_list": [
                                {"code": "US.AAPL", "last_price": "NaN", "prev_close_price": "bad"},
                                {"code": "US.MSFT", "last_price": 410.25, "prev_close_price": "invalid", "bid_price": 0, "ask_price": "nan"},
                            ]
                        },
                    },
                    None,
                )
            )
        )
        await src_q.configure("futu_openapi", {"appKey": "k", "privateKey": pem})
        t_aapl = _target("AAPL", "US")
        t_msft = _target("MSFT", "US")
        q_res = await src_q.quotes("futu_openapi", [t_aapl, t_msft], "last")
        assert "problem" in q_res[t_aapl.instrument["instrumentId"]]
        assert q_res[t_msft.instrument["instrumentId"]]["quote"]["price"] == "410.25"
        assert q_res[t_msft.instrument["instrumentId"]]["quote"]["bid"] is None
        assert q_res[t_msft.instrument["instrumentId"]]["quote"]["ask"] is None

    asyncio.run(scenario())
