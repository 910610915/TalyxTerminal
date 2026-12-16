"""Tests for SourceTarget schema conformance, ExtensionSource robustness, restart key_configured sync,
and nullable/optional wire-payload boundary handling across Market backend modules."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from talyx_sdk import ContractError
from talyx_sdk.process import Codec

from modules.market.backend import admin, bars
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, MarketError, now_ns
from modules.market.backend.live import live_periods
from modules.market.backend.models import (
    SourceConfigureInput,
    SourceHistoryInput,
    SourceLiveParams,
    SourceTarget,
)
from modules.market.backend.planner import Layers
from modules.market.backend.routing import SourceEntry, _in_scope, period_start
from modules.market.backend.sources import official
from modules.market.backend.sources.base import History, Source, Target
from modules.market.backend.sources.extension import ExtensionSource
from vocabulary.instruments import MarketInstrument

TARGET_CODEC = Codec(SourceTarget)
HISTORY_INPUT_CODEC = Codec(SourceHistoryInput)
CONFIGURE_INPUT_CODEC = Codec(SourceConfigureInput)
LIVE_PARAMS_CODEC = Codec(SourceLiveParams)


def _ext_descriptor(
    source_id: str,
    *,
    credentials: str = "required",
    supports: list[str] | None = None,
    settings: list[dict] | None = None,
    with_key: dict | None = None,
) -> dict:
    return {
        "name": source_id.title(),
        "sourceIds": [source_id],
        "kinds": ["bars"],
        "assetClasses": ["crypto"],
        "credentials": credentials,
        "paid": False,
        "supports": supports if supports is not None else ["history", "configure"],
        "localGateway": False,
        "settings": settings
        if settings is not None
        else [
            {"name": "apiKey", "label": "API Key", "type": "string", "secret": True, "required": True},
            {"name": "tier", "label": "Tier", "type": "choice", "choices": ["free", "pro"], "secret": False, "required": False},
        ],
        "withKey": with_key,
    }


def _ext_item(
    module_id: str,
    impl_id: str,
    source_id: str,
    **descriptor_kwargs: Any,
) -> dict:
    return {
        "moduleId": module_id,
        "id": impl_id,
        "descriptor": _ext_descriptor(source_id, **descriptor_kwargs),
    }


class _FakeSubscription:
    def __init__(self, items: list[Any]):
        self._items = list(items)
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for item in self._items:
            if isinstance(item, BaseException):
                raise item
            yield item

    async def close(self) -> None:
        self.closed = True


class _FakePlatform:
    def __init__(self):
        self._secrets: dict[str, str] = {}

    async def secret(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def set_secret(self, key: str, value: str | None) -> None:
        if value is None:
            self._secrets.pop(key, None)
        else:
            self._secrets[key] = value

    async def secret_configured(self, key: str) -> bool:
        return key in self._secrets


class _FakeCtx:
    def __init__(self, *, call_handler=None, subscribe_handler=None):
        self.platform = _FakePlatform()
        self.calls: list[tuple[str, str, str, str, dict]] = []
        self.subscribes: list[tuple[str, str, str, str, dict]] = []
        self._call_handler = call_handler
        self._subscribe_handler = subscribe_handler

    async def call_extension(self, point: str, module_id: str, impl_id: str, method: str, value: dict):
        self.calls.append((point, module_id, impl_id, method, value))
        if method == "history":
            HISTORY_INPUT_CODEC.check(value)
        elif method == "configure":
            CONFIGURE_INPUT_CODEC.check(value)
        if self._call_handler is None:
            raise AssertionError(f"Unexpected call_extension: {module_id}:{impl_id}.{method}")
        return await self._call_handler(module_id, impl_id, method, value)

    async def subscribe_extension(self, point: str, module_id: str, impl_id: str, method: str, params: dict):
        self.subscribes.append((point, module_id, impl_id, method, params))
        LIVE_PARAMS_CODEC.check(params)
        if self._subscribe_handler is None:
            raise AssertionError(f"Unexpected subscribe_extension: {module_id}:{impl_id}.{method}")
        return await self._subscribe_handler(module_id, impl_id, method, params)


class _DummySource(Source):
    def __init__(self, market, source_id: str, descriptor: dict, coverage_doc: dict | None = None):
        super().__init__(market)
        self.id = source_id
        self.descriptor = descriptor
        self._coverage = coverage_doc
        self.calls: list[tuple[str, Any]] = []

    async def describe(self, source_id: str) -> dict:
        self.calls.append(("describe", source_id))
        return self._coverage or {
            "rows": [],
            "concurrency": 1,
            "requestsPerMinute": None,
            "plan": None,
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        self.calls.append(("catalog", (source_id, scope, environment, cursor)))
        return [], None

    async def search(self, source_id: str, query: str, scope: dict, limit: int):
        self.calls.append(("search", (source_id, query, scope, limit)))
        return []

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int, archive: tuple[str, int] | None = None) -> History:
        self.calls.append(("history", (source_id, target, kind, timeframe, price_basis, start, end, archive)))
        return History(bars.empty())

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict]:
        self.calls.append(("research", (source_id, target, kind)))
        return []

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str = "last",
                   depth: int | None = None):
        self.calls.append(("live", (source_id, target, kind, timeframe, price_basis, depth)))
        yield {"type": "subscribed"}


def _make_entry(source_id: str, scope: dict, *, with_key: bool = False) -> SourceEntry:
    cov = {
        "rows": [{"scope": scope, "kind": "bars", "periods": [{"timeframe": "1d", "depth": "P30D"}], "live": "none"}],
        "concurrency": 1,
        "requestsPerMinute": None,
        "plan": None,
        "requestsPerDay": None,
        "subscriptionsPerConnection": None,
    }
    desc = {
        "name": source_id,
        "sourceIds": [source_id],
        "kinds": ["bars"],
        "assetClasses": scope.get("assetClasses") or ["equity"],
        "credentials": "none",
        "paid": False,
        "supports": ["history"],
        "withKey": cov if with_key else None,
    }
    return SourceEntry(source_id, object(), desc, coverage=None if with_key else cov)


def _check_target_wire(target: Target | None) -> dict:
    assert target is not None
    wire = target.wire()
    TARGET_CODEC.check(wire)
    MarketInstrument.from_wire(wire["instrument"])
    return wire


# ── 1. sample_target(), _sample(), and _checks() wire conformance ────────────


@pytest.mark.parametrize(
    ("market", "asset_classes", "expected_symbol", "expected_class", "expected_cal", "expected_adj"),
    [
        ("US", None, "AAPL", "equity", "XNYS", True),
        ("CN", None, "600519.SH", "equity", "XSHG", True),
        ("HK", None, "00700.HK", "equity", "XHKG", True),
        ("TW", None, "2330.TW", "equity", "XTAI", False),
        ("FX", None, "EURUSD=X", "fx", "24_7", False),
        ("FX", ["precious_metal"], "XAUUSD", "precious_metal", "FX_24_5", False),
    ],
)
def test_sample_target_markets_pass_source_target_codec(
    market: str,
    asset_classes: list[str] | None,
    expected_symbol: str,
    expected_class: str,
    expected_cal: str,
    expected_adj: bool,
):
    scope: dict[str, Any] = {"markets": [market], "venues": None, "assetClasses": asset_classes, "marketTypes": None}
    entry = _make_entry(f"src_{market}", scope)
    wire = _check_target_wire(admin.sample_target(entry))
    inst = wire["instrument"]
    assert inst["identityVersion"] == 2
    assert inst["venueId"] == market
    assert inst["symbol"] == expected_symbol
    assert inst["displaySymbol"] == expected_symbol
    assert inst["assetClass"] == expected_class
    assert inst["contractOrientation"] == "none"
    assert inst["calendarId"] == expected_cal
    assert inst["adjustmentEligible"] is expected_adj


def test_sample_target_venue_synthetic_fallbacks_and_scope_respect():
    spot_entry = _make_entry("assetfeed", {"markets": None, "venues": ["assetfeed"]})
    spot_wire = _check_target_wire(admin.sample_target(spot_entry))
    spot_inst = spot_wire["instrument"]
    assert spot_inst["instrumentId"].startswith("vi1_")
    assert len(spot_inst["instrumentId"]) == 68
    assert spot_inst["instrumentId"] != "vi1_sample"
    assert spot_inst["marketType"] == "spot"
    assert spot_inst["contractOrientation"] == "none"
    assert spot_inst["adjustmentEligible"] is False

    perp_swap_entry = _make_entry("hyperliquid", {"venues": ["hyperliquid"], "marketTypes": ["swap"]})
    perp_swap_wire = _check_target_wire(admin.sample_target(perp_swap_entry))
    assert perp_swap_wire["instrument"]["marketType"] == "swap"
    assert perp_swap_wire["instrument"]["contractOrientation"] == "linear"
    assert perp_swap_wire["instrument"]["settle"] == "USDT"

    perp_alias_entry = _make_entry(
        "perpfeed",
        {"venues": ["perpfeed"], "marketTypes": ["perpetual"], "assetClasses": ["crypto"]},
    )
    perp_alias_wire = _check_target_wire(admin.sample_target(perp_alias_entry))
    assert perp_alias_wire["instrument"]["marketType"] == "swap"
    assert perp_alias_wire["instrument"]["contractOrientation"] == "linear"

    cfd_entry = _make_entry(
        "metalfeed",
        {"venues": ["metalfeed"], "marketTypes": ["cfd"], "assetClasses": ["commodity"]},
    )
    cfd_wire = _check_target_wire(admin.sample_target(cfd_entry, sample="WTI"))
    assert cfd_wire["instrument"]["assetClass"] == "commodity"
    assert cfd_wire["instrument"]["marketType"] == "cfd"
    assert cfd_wire["instrument"]["symbol"] == "WTI"
    assert cfd_wire["instrument"]["base"] is None


def test_sample_target_uses_listed_catalog_contract_when_no_btc_match(tmp_path: Path):
    market = Market(None, tmp_path, sources=[])
    try:
        market.identity.upsert_contracts(
            "assetfeed",
            [
                {
                    "venueId": "assetfeed",
                    "symbol": "ETH/USDT",
                    "displaySymbol": "ETH/USDT",
                    "base": "ETH",
                    "quote": "USDT",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "contractOrientation": "none",
                    "calendarId": "24_7",
                    "adjustmentEligible": False,
                    "nativeId": "ETHUSDT",
                }
            ],
        )
        market.identity.upsert_contracts(
            "hyperliquid",
            [
                {
                    "venueId": "hyperliquid",
                    "symbol": "SOL/USDC:USDC",
                    "displaySymbol": "SOL/USDC:USDC",
                    "base": "SOL",
                    "quote": "USDC",
                    "settle": "USDC",
                    "marketType": "swap",
                    "assetClass": "crypto",
                    "contractOrientation": "linear",
                    "calendarId": "24_7",
                    "adjustmentEligible": False,
                    "nativeId": "SOL-PERP",
                }
            ],
        )

        af_entry = _make_entry("assetfeed", {"venues": ["assetfeed"]})
        af_wire = _check_target_wire(admin.sample_target(af_entry, identity=market.identity))
        assert af_wire["instrument"]["symbol"] == "ETH/USDT"

        hl_entry = _make_entry("hyperliquid", {"venues": ["hyperliquid"], "marketTypes": ["swap"]})
        hl_wire = _check_target_wire(admin.sample_target(hl_entry, identity=market.identity))
        assert hl_wire["instrument"]["symbol"] == "SOL/USDC:USDC"
        assert hl_wire["instrument"]["marketType"] == "swap"

        # Explicit user sample not in catalog still constructs a valid synthetic target for that sample.
        explicit_wire = _check_target_wire(admin.sample_target(af_entry, sample="DOGE/USDT", identity=market.identity))
        assert explicit_wire["instrument"]["symbol"] == "DOGE/USDT"
    finally:
        asyncio.run(market.close())


def test_sample_research_and_catalog_empty_rows_pass_codec(tmp_path: Path):
    market = Market(None, tmp_path, sources=[])
    try:
        members_desc = _ext_descriptor("sp_members", credentials="none", supports=["research"], settings=[])
        members_cov = {
            "rows": [{"scope": {"markets": ["US"]}, "kind": "members", "periods": None, "live": "none"}],
            "concurrency": 1, "requestsPerMinute": None, "plan": None, "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }
        members_src = _DummySource(market, "sp_members", members_desc, members_cov)
        market.registry.add(members_src)
        market.registry.entry("sp_members").coverage = members_cov

        filings_desc = _ext_descriptor("sec_test", credentials="none", supports=["research"], settings=[])
        filings_cov = {
            "rows": [{"scope": {"markets": ["US"]}, "kind": "financials", "periods": None, "live": "none"}],
            "concurrency": 1, "requestsPerMinute": None, "plan": None, "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }
        filings_src = _DummySource(market, "sec_test", filings_desc, filings_cov)
        market.registry.add(filings_src)
        market.registry.entry("sec_test").coverage = filings_cov

        empty_cat_desc = _ext_descriptor("empty_cat", credentials="none", supports=["catalog"], settings=[])
        empty_cat_cov = {
            "rows": [], "concurrency": 1, "requestsPerMinute": None, "plan": None,
            "requestsPerDay": None, "subscriptionsPerConnection": None,
        }
        empty_cat_src = _DummySource(market, "empty_cat", empty_cat_desc, empty_cat_cov)
        market.registry.add(empty_cat_src)
        market.registry.entry("empty_cat").coverage = empty_cat_cov

        asyncio.run(market.admin._sample("sp_members", market.registry.entry("sp_members")))
        asyncio.run(market.admin._sample("sec_test", market.registry.entry("sec_test")))
        asyncio.run(market.admin._sample("empty_cat", market.registry.entry("empty_cat")))

        members_target = members_src.calls[-1][1][1]
        members_wire = _check_target_wire(members_target)
        assert members_wire["instrument"]["symbol"] == "^GSPC"
        assert members_wire["instrument"]["contractOrientation"] == "none"
        assert members_wire["instrument"]["adjustmentEligible"] is False

        filings_target = filings_src.calls[-1][1][1]
        filings_wire = _check_target_wire(filings_target)
        assert filings_wire["instrument"]["symbol"] == "AAPL"
        assert filings_wire["instrument"]["contractOrientation"] == "none"
        assert filings_wire["instrument"]["adjustmentEligible"] is True

        assert empty_cat_src.calls[-1] == ("catalog", ("empty_cat", {}, "production", None))
    finally:
        asyncio.run(market.close())


def test_checks_extension_source_and_unknown_symbol_target_codec(tmp_path: Path):
    seen_targets: list[dict] = []
    now = now_ns()
    bar_open = ((now - 2 * DAY_NS) // DAY_NS) * DAY_NS
    bar_close = bar_open + DAY_NS

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        if method == "describe":
            return {
                "rows": [
                    {"scope": {"venues": ["assetfeed"]}, "kind": "quotes", "periods": None, "live": "none"},
                    {
                        "scope": {"venues": ["assetfeed"]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1d", "depth": "P30D", "requestRows": 100}],
                        "live": "none",
                    },
                ],
                "concurrency": 2,
                "requestsPerMinute": 60,
                "plan": "Free",
                "requestsPerDay": None,
                "subscriptionsPerConnection": None,
            }
        if method == "history":
            seen_targets.append(value["target"])
            inst = value["target"]["instrument"]
            if inst["symbol"] == "ZZZZQ.NOSUCH":
                raise ContractError("not_found", "Unknown symbol")
            return {
                "columns": {
                    "time": [str(bar_open)],
                    "closeTime": [str(bar_close)],
                    "open": ["100"],
                    "high": ["105"],
                    "low": ["99"],
                    "close": ["104"],
                    "volume": ["10"],
                },
                "next": None,
                "emptyReason": None,
                "none": None,
            }
        raise AssertionError(f"Unexpected method {method}")

    ctx = _FakeCtx(call_handler=handle_call)
    market = Market(ctx, tmp_path, sources=[])
    try:
        item = _ext_item("ext_assetfeed", "main", "assetfeed", credentials="none", supports=["history"], settings=[])
        src = ExtensionSource(market, item)
        market.registry.add(src)
        result = asyncio.run(market.admin.test("assetfeed"))
        assert result["unreachable"] is None
        assert result["failed"] == []
        assert result["passed"] >= 6
        assert len(seen_targets) == 2

        sample_inst = seen_targets[0]["instrument"]
        unknown_inst = seen_targets[1]["instrument"]
        # Both passed HISTORY_INPUT_CODEC.check inside _FakeCtx; verify v1 hash & cleared nativeId.
        TARGET_CODEC.check(seen_targets[0])
        TARGET_CODEC.check(seen_targets[1])
        MarketInstrument.from_wire(sample_inst)
        MarketInstrument.from_wire(unknown_inst)
        assert unknown_inst["symbol"] == "ZZZZQ.NOSUCH"
        assert unknown_inst.get("nativeId") is None
        assert unknown_inst["instrumentId"] != sample_inst["instrumentId"]
        assert unknown_inst["instrumentId"].startswith("vi1_")

        # Unknown-symbol targets for v2 CN and US listings also pass SourceTarget codec.
        cn_sample = admin.sample_target(_make_entry("cn_src", {"markets": ["CN"]}))
        us_sample = admin.sample_target(_make_entry("us_src", {"markets": ["US"]}))
        assert cn_sample is not None and us_sample is not None
        cn_unknown = _check_target_wire(admin._unknown_target(cn_sample))
        us_unknown = _check_target_wire(admin._unknown_target(us_sample))
        assert cn_unknown["instrument"]["symbol"] == "699999.SH"
        assert us_unknown["instrument"]["symbol"] == "ZZZZQ.NOSUCH"
    finally:
        asyncio.run(market.close())


# ── 2. ExtensionSource history(none=None), configure(), and live() ──────────


def test_extension_source_history_none_null_configure_settings_and_live_errors(tmp_path: Path):
    received_configure: list[dict] = []

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        if method == "history":
            return {
                "columns": {
                    "time": ["1704067200000000000"],
                    "closeTime": ["1704153600000000000"],
                    "open": ["10"],
                    "high": ["12"],
                    "low": ["9"],
                    "close": ["11"],
                    "volume": ["5"],
                },
                "next": None,
                "emptyReason": None,
                "none": None,
            }
        if method == "configure":
            received_configure.append(value["values"])
            return {"keyConfigured": True}
        raise AssertionError(method)

    sub_mode = {"mode": "stream_error"}
    created_subs: list[_FakeSubscription] = []

    async def handle_sub(_module_id: str, _impl_id: str, _method: str, _params: dict):
        if sub_mode["mode"] == "open_error":
            raise ContractError("unauthorized", "Bad key", details={"status": 401})
        sub = _FakeSubscription(
            [
                {"type": "status", "state": "subscribed", "problem": None},
                ContractError("rate_limited", "Slow down", details={"status": 429, "retryAt": "1704153600000000000"}),
            ]
        )
        created_subs.append(sub)
        return sub

    ctx = _FakeCtx(call_handler=handle_call, subscribe_handler=handle_sub)
    market = Market(ctx, tmp_path, sources=[])
    try:
        item = _ext_item("ext_mod", "feed", "feed_src", supports=["history", "configure", "live"])
        src = ExtensionSource(market, item)
        market.registry.add(src)
        target = admin.sample_target(_make_entry("feed_src", {"venues": ["feed_src"]}))
        assert target is not None

        # history() accepts explicit "none": None without crashing.
        hist = asyncio.run(src.history("feed_src", target, "bars", "1d", "last", 1704067200000000000, 1704240000000000000))
        assert bars.length(hist.columns) == 1
        assert hist.none == []

        # configure() syncs plain non-secret settings into self.settings and never stores secrets there.
        res = asyncio.run(src.configure("feed_src", {"apiKey": "sk-secret", "tier": "pro"}))
        assert res == {"keyConfigured": True}
        assert src.key_configured is True
        assert src.settings == {"tier": "pro"}
        assert "apiKey" not in src.settings

        # live() translates mid-stream ContractError into MarketError and closes the subscription.
        async def consume_stream():
            events = []
            async for ev in src.live("feed_src", target, "bars", "1m"):
                events.append(ev)
            return events

        with pytest.raises(MarketError) as exc_info:
            asyncio.run(consume_stream())
        assert exc_info.value.code == "rate_limited"
        assert exc_info.value.source_id == "feed_src"
        assert exc_info.value.status == 429
        assert exc_info.value.retry_at == 1704153600000000000
        assert created_subs[-1].closed is True

        # live() translates subscribe_extension ContractError into MarketError as well.
        sub_mode["mode"] = "open_error"
        with pytest.raises(MarketError) as open_exc:
            asyncio.run(consume_stream())
        assert open_exc.value.code == "unauthorized"
        assert open_exc.value.source_id == "feed_src"
        assert open_exc.value.status == 401
    finally:
        asyncio.run(market.close())


# ── 3. Restart key_configured sync on startup & extensions_changed ──────────


def test_extension_source_restart_restores_key_configured_and_persisted_settings(tmp_path: Path):
    """Simulate saving secret + non-secret settings, restarting Market, and restoring via both
    Market.start() and Market.extensions_changed() without ever passing secret keys."""
    secret_store = {"assetfeed": False}
    configure_payloads: list[tuple[str, dict]] = []

    def make_handler():
        async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
            sid = value["sourceId"]
            if method == "configure":
                vals = dict(value["values"])
                configure_payloads.append((sid, vals))
                if "apiKey" in vals:
                    secret_store[sid] = bool(vals["apiKey"] and str(vals["apiKey"]).strip())
                return {"keyConfigured": secret_store.get(sid, False)}
            if method == "describe":
                return {
                    "rows": [
                        {
                            "scope": {"venues": [sid]},
                            "kind": "bars",
                            "periods": [{"timeframe": "1d", "depth": "P30D"}],
                            "live": "none",
                        }
                    ],
                    "concurrency": 2,
                    "requestsPerMinute": 60,
                    "plan": "Pro" if secret_store.get(sid) else None,
                    "requestsPerDay": None,
                    "subscriptionsPerConnection": None,
                }
            raise AssertionError(method)
        return handle_call

    item = _ext_item("ext_assetfeed", "main", "assetfeed")

    # Session 1: user configures API key and non-secret setting via admin.configure.
    m1 = Market(_FakeCtx(call_handler=make_handler()), tmp_path, sources=[])
    try:
        src1 = ExtensionSource(m1, item)
        m1.registry.add(src1)
        asyncio.run(m1.admin.configure("assetfeed", {"apiKey": "sk-live-123", "tier": "pro"}, allow_secrets=True))
        assert secret_store["assetfeed"] is True
        assert src1.key_configured is True
        assert src1.settings == {"tier": "pro"}
        # Corrupt persisted settings on disk with a secret key to prove startup strips it.
        m1.registry.preferences.write("assetfeed", "settings", {"tier", "apiKey"}, {"tier": "pro", "apiKey": ""})
    finally:
        asyncio.run(m1.close())

    # Session 2: restart via Market.start() with ExtensionSource already registered.
    configure_payloads.clear()
    m2 = Market(_FakeCtx(call_handler=make_handler()), tmp_path, sources=[])

    async def run_startup():
        try:
            src2 = ExtensionSource(m2, item)
            m2.registry.add(src2)
            assert src2.key_configured is False
            assert "apiKey" not in src2.settings
            await m2.start(load_catalogs=False)
            assert configure_payloads == [("assetfeed", {"tier": "pro"})]
            assert secret_store["assetfeed"] is True
            assert src2.key_configured is True
            assert src2.settings == {"tier": "pro"}
            assert m2.registry.usable(m2.registry.entry("assetfeed")) is True
            row = m2.admin.row("assetfeed")
            assert row["keyConfigured"] is True
            assert row["state"] == "untested"
        finally:
            await m2.close()

    asyncio.run(run_startup())

    # Session 3: restart via Market.extensions_changed() (entry.py startup & hot-reload path).
    configure_payloads.clear()
    m3 = Market(_FakeCtx(call_handler=make_handler()), tmp_path, sources=[])

    async def run_hot_reload():
        try:
            tasks = m3.extensions_changed([item])
            assert len(tasks) == 1
            await asyncio.gather(*tasks)
            entry = m3.registry.entry("assetfeed")
            assert configure_payloads == [("assetfeed", {"tier": "pro"})]
            assert secret_store["assetfeed"] is True
            assert entry.source.key_configured is True
            assert entry.source.settings == {"tier": "pro"}
            assert entry.coverage is not None
            assert m3.registry.usable(entry) is True
            # Removing the extension unregisters it.
            m3.extensions_changed([])
            assert "assetfeed" not in m3.registry.entries
        finally:
            await m3.close()

    asyncio.run(run_hot_reload())


def test_extension_source_restart_empty_settings_and_failure_isolation(tmp_path: Path):
    """One failing extension must never block Market.start(), extensions_changed(), or sibling sources."""
    configure_calls: list[tuple[str, dict]] = []

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        sid = value["sourceId"]
        if method == "configure":
            configure_calls.append((sid, dict(value["values"])))
            if sid == "broken_ext":
                raise ContractError("source_unavailable", "Daemon crashed")
            if sid == "crash_ext":
                raise RuntimeError("Unexpected IPC breakdown")
            if sid == "unauth_ext":
                raise ContractError("unauthorized", "Revoked key", details={"status": 401})
            return {"keyConfigured": True}
        if method == "describe":
            return {
                "rows": [
                    {
                        "scope": {"venues": [sid]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1d", "depth": "P7D"}],
                        "live": "none",
                    }
                ],
                "concurrency": 1,
                "requestsPerMinute": None,
                "plan": None,
                "requestsPerDay": None,
                "subscriptionsPerConnection": None,
            }
        raise AssertionError(method)

    broken_item = _ext_item("mod_broken", "main", "broken_ext")
    crash_item = _ext_item("mod_crash", "main", "crash_ext")
    unauth_item = _ext_item("mod_unauth", "main", "unauth_ext")
    healthy_item = _ext_item("mod_good", "main", "good_ext")
    no_cfg_item = _ext_item("mod_open", "main", "open_ext", credentials="none", supports=["history"], settings=[])

    # Verify isolation on Market.start().
    m1 = Market(_FakeCtx(call_handler=handle_call), tmp_path / "start", sources=[])

    async def run_start_isolation():
        try:
            for it in (broken_item, crash_item, unauth_item, healthy_item, no_cfg_item):
                m1.registry.add(ExtensionSource(m1, it))
            await m1.start(load_catalogs=False)
            assert ("good_ext", {}) in configure_calls
            assert not any(sid == "open_ext" for sid, _ in configure_calls)
            assert m1.registry.usable(m1.registry.entry("good_ext")) is True
            assert m1.registry.usable(m1.registry.entry("open_ext")) is True
            assert m1.registry.entry("broken_ext").problem is not None
            assert m1.registry.entry("broken_ext").coverage is None
            assert m1.registry.usable(m1.registry.entry("broken_ext")) is False
            assert m1.registry.entry("crash_ext").problem is not None
            assert m1.registry.usable(m1.registry.entry("crash_ext")) is False
            assert m1.registry.entry("unauth_ext").rejected == "unauthorized"
        finally:
            await m1.close()

    asyncio.run(run_start_isolation())

    # Verify isolation on Market.extensions_changed().
    configure_calls.clear()
    m2 = Market(_FakeCtx(call_handler=handle_call), tmp_path / "hot", sources=[])

    async def run_extensions():
        try:
            tasks = m2.extensions_changed([broken_item, crash_item, unauth_item, healthy_item, no_cfg_item])
            await asyncio.gather(*tasks)
            assert ("good_ext", {}) in configure_calls
            assert not any(sid == "open_ext" for sid, _ in configure_calls)
            assert m2.registry.usable(m2.registry.entry("good_ext")) is True
            assert m2.registry.usable(m2.registry.entry("open_ext")) is True
            assert m2.registry.entry("broken_ext").problem is not None
            assert m2.registry.usable(m2.registry.entry("broken_ext")) is False
            assert m2.registry.entry("crash_ext").problem is not None
            assert m2.registry.usable(m2.registry.entry("crash_ext")) is False
            assert m2.registry.entry("unauth_ext").rejected == "unauthorized"
        finally:
            await m2.close()

    asyncio.run(run_extensions())


# ── 4. Nullable / omitted optional wire-payload boundary reads ──────────────


def test_nullable_and_omitted_optional_wire_fields_across_market_backend(tmp_path: Path):
    market = Market(None, tmp_path, sources=[])
    try:
        # Coverage row omitting publishDelay and setting optional fields to explicit null.
        cov_nullable = {
            "rows": [
                {
                    "scope": {"markets": ["US"], "venues": None, "assetClasses": None, "marketTypes": None},
                    "kind": "bars",
                    "periods": [
                        {"timeframe": "1d", "depth": "P30D", "requestRows": None, "basisRows": None, "archives": None}
                    ],
                    "live": "realtime",
                    "livePeriods": None,
                },
                {
                    "scope": {"markets": None, "venues": ["ext_venue"], "assetClasses": None, "marketTypes": None},
                    "kind": "quotes",
                    "periods": None,
                    "live": "none",
                    "livePeriods": None,
                },
                {
                    "scope": {"markets": None, "venues": ["ext_venue"], "assetClasses": None, "marketTypes": None},
                    "kind": "listings",
                    "periods": None,
                    "live": "none",
                },
            ],
            "concurrency": 1,
            "requestsPerMinute": None,
            "plan": None,
            "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }
        desc = _ext_descriptor(
            "nullable_src",
            credentials="none",
            supports=["history", "catalog", "configure"],
            settings=[
                {"name": "mode", "label": "Mode", "type": "choice", "choices": None, "secret": False, "required": False}
            ],
        )
        src = _DummySource(market, "nullable_src", desc, cov_nullable)
        market.registry.add(src)
        market.registry.entry("nullable_src").coverage = cov_nullable

        us_inst = MarketInstrument(
            instrumentId="vi2_" + "1" * 32,
            identityVersion=2,
            venueId="US",
            symbol="AAPL",
            displaySymbol="AAPL",
            marketType="spot",
            assetClass="equity",
            contractOrientation="none",
            calendarId="XNYS",
            adjustmentEligible=True,
        ).wire_dict()
        v1_inst = MarketInstrument(
            identityVersion=1,
            venueId="ext_venue",
            symbol="BTC/USDT",
            displaySymbol="BTC/USDT",
            marketType="spot",
            assetClass="crypto",
            contractOrientation="none",
            calendarId="24_7",
            adjustmentEligible=False,
        ).wire_dict()

        # routing.py: _in_scope, period_start, rank, periods, row
        assert _in_scope({"markets": ["US"], "venues": None}, v1_inst) is False
        assert _in_scope({"markets": None, "venues": ["ext_venue"]}, us_inst) is False
        assert _in_scope({"markets": None, "venues": ["ext_venue"]}, v1_inst) is True
        now = now_ns()
        assert period_start({"timeframe": "1d", "depth": "P10D", "archives": None}, "last", now) < now
        assert market.registry.rank(us_inst, "bars", "1d") != []
        assert market.registry.periods("nullable_src", v1_inst, "quotes") == []
        assert market.registry.row("nullable_src", v1_inst, "quotes", "1d") is None
        assert market.registry.row("nullable_src", v1_inst, "quotes", None) is not None

        # data.py: publish_delay (omitted publishDelay) & coverage_items (periods=None)
        assert market.data.publish_delay("nullable_src", us_inst, "bars", "1d") == 0
        cov_items = market.data.coverage_items(v1_inst)
        assert any(item["capability"] == "quotes" and item["available"]["periods"] == [] for item in cov_items)

        # planner.py: Layers with archives=None and basisRows=None
        layers = Layers(
            {"timeframe": "1d", "depth": "P10D", "requestRows": 100, "archives": None, "basisRows": None},
            "last",
            now,
            2,
            lambda a, b: 10,
            DAY_NS,
        )
        assert layers.archives == []
        assert layers.rows == 100
        assert len(layers.reach()) == 1

        # live.py: live_periods with livePeriods=None and periods=None
        assert live_periods({"livePeriods": None, "periods": [{"timeframe": "1m"}]}) == ["1m"]
        assert live_periods({"livePeriods": None, "periods": None}) == []
        assert live_periods({"livePeriods": [], "periods": [{"timeframe": "1m"}]}) == []

        # instruments.py: directories() with venues=None and markets=None
        dirs = market.instruments.directories()
        assert ("nullable_src", "ext_venue", "contracts") in dirs

        # admin.py: reason() with periods=None, configure() with choices=None
        reason_text = market.admin.reason(
            [("nullable_src", {"periods": None, "live": "none"}), ("nullable_src", {"periods": None, "live": "none"})],
            us_inst,
            "quotes",
            None,
        )
        assert isinstance(reason_text, str) and reason_text
        with pytest.raises(MarketError) as choice_exc:
            asyncio.run(market.admin.configure("nullable_src", {"mode": "anything"}, allow_secrets=False))
        assert choice_exc.value.code == "invalid_input"

        # sources/official.py: handlers() with explicit null optional wire fields
        adapter = official.handlers(src)
        asyncio.run(adapter["actions"]["search"]({"sourceId": "nullable_src", "query": "AA", "scope": None, "limit": 5}, None))
        assert src.calls[-1] == ("search", ("nullable_src", "AA", {}, 5))

        asyncio.run(
            adapter["actions"]["catalog"](
                {"sourceId": "nullable_src", "scope": None, "environment": None, "cursor": None},
                None,
            )
        )
        assert src.calls[-1] == ("catalog", ("nullable_src", {}, "production", None))

        asyncio.run(
            adapter["actions"]["history"](
                {
                    "sourceId": "nullable_src",
                    "target": {"instrument": us_inst, "codes": [], "sourceKey": None, "environment": None},
                    "kind": "bars",
                    "timeframe": "1d",
                    "priceBasis": None,
                    "start": "1704067200000000000",
                    "end": "1704153600000000000",
                    "archive": None,
                },
                None,
            )
        )
        hist_call = src.calls[-1][1]
        assert hist_call[1].environment == "production"
        assert hist_call[4] == "last"
        assert hist_call[7] is None

        # Expose live stream in descriptor for adapter["streams"] test.
        src.descriptor = {**desc, "supports": ["history", "live"]}
        adapter_live = official.handlers(src)

        async def drain_live():
            events = []
            async for ev in adapter_live["streams"]["live"](
                {
                    "sourceId": "nullable_src",
                    "target": {"instrument": us_inst, "codes": [], "sourceKey": None, "environment": None},
                    "kind": "bars",
                    "timeframe": "1m",
                    "priceBasis": None,
                    "depth": None,
                },
                None,
            ):
                events.append(ev)
            return events

        events = asyncio.run(drain_live())
        assert events == [{"type": "status", "state": "subscribed", "problem": None}]
        live_call = src.calls[-1][1]
        assert live_call[1].environment == "production"
        assert live_call[4] == "last"
    finally:
        asyncio.run(market.close())


def test_admin_moves_tolerates_null_periods(tmp_path: Path):
    market = Market(None, tmp_path, sources=[])
    try:
        inst = MarketInstrument(
            identityVersion=1,
            venueId="ext_v",
            symbol="BTC/USDT",
            displaySymbol="BTC/USDT",
            marketType="spot",
            assetClass="crypto",
            contractOrientation="none",
            calendarId="24_7",
            adjustmentEligible=False,
        ).wire_dict()
        market.identity.upsert_contracts("ext_v", [inst])
        key = market.data._key(inst, _dummy_series(inst), "1d", "production")
        t0 = 1704067200000000000
        cols = {
            "time": np.asarray([t0], dtype=np.int64),
            "close_time": np.asarray([t0 + DAY_NS], dtype=np.int64),
            "open": np.asarray([10.0]),
            "high": np.asarray([11.0]),
            "low": np.asarray([9.0]),
            "close": np.asarray([10.5]),
            "volume": np.asarray([1.0]),
        }
        market.store.write(key, cols, fetched=[(t0, t0 + DAY_NS)], none=[], source="old_src", revision=1)
        desc = _ext_descriptor("new_src", credentials="none", supports=["history"], settings=[])
        cov = {
            "rows": [{"scope": {"venues": ["ext_v"]}, "kind": "bars", "periods": None, "live": "none"}],
            "concurrency": 1, "requestsPerMinute": None, "plan": None, "requestsPerDay": None,
            "subscriptionsPerConnection": None,
        }
        src = _DummySource(market, "new_src", desc, cov)
        market.registry.add(src)
        market.registry.entry("new_src").coverage = cov
        assert market.admin.moves() == []
    finally:
        asyncio.run(market.close())


def _dummy_series(inst: dict):
    from vocabulary.instruments import ohlcv_series

    return ohlcv_series(MarketInstrument.from_wire(inst), "1d")


def test_extension_source_hot_reload_loads_catalogs_and_same_descriptor_recovers(tmp_path: Path):
    """Hot-reloading a catalog-capable ExtensionSource triggers catalog loading, and re-notifying
    the same descriptor (e.g. Developer › Reload) re-runs configure+describe and clears stale rejection."""
    catalog_calls: list[dict] = []
    configure_calls: list[dict] = []
    state = {"fail_configure": False}

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        if method == "configure":
            configure_calls.append(dict(value["values"]))
            if state["fail_configure"]:
                raise ContractError("unauthorized", "Temporary auth failure", details={"status": 401})
            return {"keyConfigured": True}
        if method == "describe":
            return {
                "rows": [
                    {
                        "scope": {"venues": ["assetfeed"]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1d", "depth": "P30D"}],
                        "live": "none",
                    }
                ],
                "concurrency": 1,
                "requestsPerMinute": None,
                "plan": None,
                "requestsPerDay": None,
                "subscriptionsPerConnection": None,
            }
        if method == "catalog":
            catalog_calls.append(dict(value))
            return {
                "candidates": [
                    {
                        "type": "contract",
                        "instrument": MarketInstrument(
                            identityVersion=1,
                            venueId="assetfeed",
                            symbol="ETH/USDT",
                            displaySymbol="ETH/USDT",
                            base="ETH",
                            quote="USDT",
                            marketType="spot",
                            assetClass="crypto",
                            contractOrientation="none",
                            calendarId="24_7",
                            adjustmentEligible=False,
                            nativeId="ETHUSDT",
                        ).wire_dict(),
                    }
                ],
                "nextCursor": None,
            }
        raise AssertionError(method)

    item = _ext_item("ext_assetfeed", "main", "assetfeed", supports=["catalog", "history", "configure"])
    market = Market(_FakeCtx(call_handler=handle_call), tmp_path, sources=[])

    async def scenario():
        try:
            await market.start(load_catalogs=True)
            # 1. Hot-install while running triggers configure, describe, AND catalog loading.
            tasks = market.extensions_changed([item])
            assert len(tasks) == 1
            await asyncio.gather(*tasks)
            load_tasks = list(market.instruments._loads.values())
            assert len(load_tasks) == 1
            await asyncio.gather(*load_tasks)
            assert len(catalog_calls) == 1
            assert market.identity.search("ETH", venues=["assetfeed"], limit=5)

            # 2. Simulate module reload failure (same descriptor) -> marked rejected/failing.
            state["fail_configure"] = True
            fail_tasks = market.extensions_changed([item])
            assert len(fail_tasks) == 1
            await asyncio.gather(*fail_tasks)
            entry = market.registry.entry("assetfeed")
            assert entry.rejected == "unauthorized"
            assert entry.coverage is None
            assert market.admin.state("assetfeed")[0] == "failing"

            # 3. Developer fixes module and clicks Reload (same descriptor) -> recovers cleanly.
            state["fail_configure"] = False
            recover_tasks = market.extensions_changed([item])
            assert len(recover_tasks) == 1
            await asyncio.gather(*recover_tasks)
            assert entry.rejected is None
            assert entry.problem is None
            assert entry.coverage is not None
            assert market.registry.usable(entry) is True
            assert market.admin.state("assetfeed") == ("working", None)
            assert len(configure_calls) == 3
        finally:
            await market.close()

    asyncio.run(scenario())


def test_extension_source_failing_state_not_hidden_and_reconnect_recovers(tmp_path: Path):
    """Startup configure/describe failures on credentials='required' extensions report 'failing'
    (not 'not_configured'), and admin.write(op='reconnect') re-runs load_secrets+describe+catalog."""
    mode = {"behavior": "unavailable"}
    catalog_calls: list[dict] = []

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        if method == "configure":
            if mode["behavior"] == "unavailable":
                raise ContractError("source_unavailable", "Worker booting")
            if mode["behavior"] == "unauthorized":
                raise ContractError("unauthorized", "Bad key", details={"status": 401})
            if mode["behavior"] == "unconfigured":
                return {"keyConfigured": False}
            return {"keyConfigured": True}
        if method == "describe":
            return {
                "rows": [
                    {
                        "scope": {"venues": ["reqfeed"]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1d", "depth": "P30D"}],
                        "live": "none",
                    }
                ],
                "concurrency": 1,
                "requestsPerMinute": None,
                "plan": None,
                "requestsPerDay": None,
                "subscriptionsPerConnection": None,
            }
        if method == "catalog":
            catalog_calls.append(dict(value))
            return {"candidates": [], "nextCursor": None}
        raise AssertionError(method)

    item = _ext_item("ext_req", "main", "reqfeed", credentials="required", supports=["catalog", "history", "configure"])
    market = Market(_FakeCtx(call_handler=handle_call), tmp_path, sources=[])

    async def scenario():
        try:
            tasks = market.extensions_changed([item])
            await asyncio.gather(*tasks)
            state1, prob1 = market.admin.state("reqfeed")
            assert state1 == "failing"
            assert prob1 is not None and prob1["code"] == "source_unavailable"

            # Unauthorized configure failure also surfaces as 'failing', never 'not_configured'.
            mode["behavior"] = "unauthorized"
            await asyncio.gather(*market.extensions_changed([item]))
            state2, prob2 = market.admin.state("reqfeed")
            assert state2 == "failing"
            assert prob2 is not None and prob2["code"] == "unauthorized"

            # Reconnect after module recovers restores key_configured, coverage, and catalog loading.
            mode["behavior"] = "ready"
            res = await market.admin.write({"operation": {"op": "reconnect", "source": "reqfeed"}})
            assert res["changed"] is True
            entry = market.registry.entry("reqfeed")
            assert entry.source.key_configured is True
            assert entry.coverage is not None
            assert entry.rejected is None
            assert market.admin.state("reqfeed") == ("untested", None)
            await asyncio.gather(*market.instruments._loads.values())
            assert len(catalog_calls) == 1

            # Legitimately unconfigured extension (configure -> keyConfigured=False, describe ok) stays 'not_configured'.
            mode["behavior"] = "unconfigured"
            await asyncio.gather(*market.extensions_changed([item]))
            assert market.admin.state("reqfeed") == ("not_configured", None)
        finally:
            await market.close()

    asyncio.run(scenario())


def test_extension_source_market_error_preserves_details_and_sanitizes_retry_at():
    from modules.market.backend.sources.extension import _market_error

    unsub = _market_error(
        "ext_src",
        ContractError(
            "forbidden",
            "Upgrade plan",
            details={"status": 402, "reason": "unsubscribed", "dataKind": "bars"},
        ),
    )
    assert unsub.status == 402
    assert unsub.details["reason"] == "unsubscribed"
    assert unsub.details["dataKind"] == "bars"
    assert admin.unreachable_of(unsub) == ("unsubscribed", 402)

    local_off = _market_error(
        "ext_src",
        ContractError(
            "local_program_off",
            "Program closed",
            details={"reason": "local_program_off", "program": "LocalApp", "remedy": "not-a-dict"},
        ),
    )
    assert admin.unreachable_of(local_off) == ("local_program_off", None)
    assert local_off.problem()["program"] == "LocalApp"
    assert "remedy" not in local_off.problem()

    bad_fields = _market_error(
        "ext_src",
        ContractError(
            "rate_limited",
            "Try later",
            details={"status": "429", "retryAt": "2026-01-01T00:00:00Z"},
        ),
    )
    assert bad_fields.status is None
    assert bad_fields.retry_at is None
    assert "retryAt" not in (bad_fields.details or {})

    bool_fields = _market_error(
        "ext_src",
        ContractError("rate_limited", "Try later", details={"status": True, "retryAt": True}),
    )
    assert bool_fields.status is None
    assert bool_fields.retry_at is None


def test_admin_checks_and_sample_match_row_scope_and_catalog_describe_fallback(tmp_path: Path):
    """_checks() chooses bars target+period from matching scope rows; _sample() matches row scope
    for history and falls back to describe() for catalog-only sources when coverage is None."""
    now = now_ns()
    bar_open = ((now - 5 * DAY_NS) // DAY_NS) * DAY_NS
    bar_close = bar_open + DAY_NS
    seen_history: list[tuple[str, str, str | None]] = []

    async def handle_call(_module_id: str, _impl_id: str, method: str, value: dict):
        if method == "describe":
            return {
                "rows": [
                    {
                        "scope": {"venues": ["v_perp"], "marketTypes": ["swap"]},
                        "kind": "funding_rate",
                        "periods": [{"timeframe": "1h", "depth": "P30D"}],
                        "live": "none",
                    },
                    {
                        "scope": {"markets": ["US"]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1d", "depth": "P30D", "requestRows": 100}],
                        "live": "none",
                    },
                    {
                        "scope": {"venues": ["v_fast"]},
                        "kind": "bars",
                        "periods": [{"timeframe": "1m", "depth": "P7D", "requestRows": 100}],
                        "live": "none",
                    },
                ],
                "concurrency": 1,
                "requestsPerMinute": None,
                "plan": None,
                "requestsPerDay": None,
                "subscriptionsPerConnection": None,
            }
        if method == "history":
            inst = value["target"]["instrument"]
            seen_history.append((inst["venueId"], value["kind"], value["timeframe"]))
            if inst["symbol"] == "ZZZZQ.NOSUCH":
                raise ContractError("not_found", "Unknown")
            # Return two multi-row pages so _checks() exercises second.columns["time"] ndarray paging.
            if int(value["start"]) >= bar_open + DAY_NS:
                t1 = bar_open + DAY_NS
                t2 = bar_open + 2 * DAY_NS
                return {
                    "columns": {
                        "time": [str(t1), str(t2)],
                        "closeTime": [str(t1 + DAY_NS), str(t2 + DAY_NS)],
                        "open": ["11", "12"],
                        "high": ["12", "13"],
                        "low": ["10", "11"],
                        "close": ["11.5", "12.5"],
                        "volume": ["110", "120"],
                    },
                    "next": None,
                    "emptyReason": None,
                    "none": None,
                }
            return {
                "columns": {
                    "time": [str(bar_open)],
                    "closeTime": [str(bar_close)],
                    "open": ["10"],
                    "high": ["11"],
                    "low": ["9"],
                    "close": ["10.5"],
                    "volume": ["100"],
                },
                "next": str(bar_open + DAY_NS),
                "emptyReason": None,
                "none": None,
            }
        raise AssertionError(method)

    market = Market(_FakeCtx(call_handler=handle_call), tmp_path, sources=[])
    try:
        item = _ext_item("ext_multi", "main", "multi_src", credentials="none", supports=["history"], settings=[])
        market.registry.add(ExtensionSource(market, item))
        res = asyncio.run(market.admin.test("multi_src"))
        assert res["unreachable"] is None
        assert res["failed"] == []
        # Selected US bars row (1d), not funding_rate swap row and not v_fast 1m row.
        assert seen_history[0] == ("US", "bars", "1d")

        # _sample() on history source matches target scope row (skips unknown market ZZ row).
        zz_desc = _ext_descriptor("zz_us", credentials="none", supports=["history"], settings=[])
        zz_cov = {
            "rows": [
                {"scope": {"markets": ["ZZ"]}, "kind": "bars", "periods": [{"timeframe": "1m", "depth": "P7D"}], "live": "none"},
                {"scope": {"markets": ["US"]}, "kind": "bars", "periods": [{"timeframe": "1d", "depth": "P30D"}], "live": "none"},
            ],
            "concurrency": 1, "requestsPerMinute": None, "plan": None,
            "requestsPerDay": None, "subscriptionsPerConnection": None,
        }
        zz_src = _DummySource(market, "zz_us", zz_desc, zz_cov)
        market.registry.add(zz_src)
        asyncio.run(market.admin._sample("zz_us", market.registry.entry("zz_us")))
        hist_call = next(payload for kind, payload in zz_src.calls if kind == "history")
        assert hist_call[1].instrument["venueId"] == "US"
        assert hist_call[3] == "1d"

        # _sample() on catalog-only source calls describe() when entry.coverage is None.
        cat_desc = _ext_descriptor("cat_lazy", credentials="none", supports=["catalog"], settings=[])
        cat_cov = {
            "rows": [{"scope": {"venues": ["cat_lazy"]}, "kind": "bars", "periods": None, "live": "none"}],
            "concurrency": 1, "requestsPerMinute": None, "plan": None,
            "requestsPerDay": None, "subscriptionsPerConnection": None,
        }
        cat_src = _DummySource(market, "cat_lazy", cat_desc, cat_cov)
        market.registry.add(cat_src)
        assert market.registry.entry("cat_lazy").coverage is None
        asyncio.run(market.admin._sample("cat_lazy", market.registry.entry("cat_lazy")))
        assert cat_src.calls[0] == ("describe", "cat_lazy")
        assert cat_src.calls[1] == ("catalog", ("cat_lazy", {"venues": ["cat_lazy"]}, "production", None))
    finally:
        asyncio.run(market.close())
