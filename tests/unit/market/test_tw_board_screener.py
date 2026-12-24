"""Unit tests for Taiwan (TW) Wave 2A: 3-state coherent Board overview, Three Major Institutional Investors merge,
MIS core-120 / z=='-' / ^TPEX intraday sampling, TW Screener (dy/high-yield/split/index exclusion),
Watchlists, Instrument Detail, Global ^TWII, and Intel TW macro country mapping.
"""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
from talyx_sdk import i18n as sdk_i18n

from modules.market.backend.app import Market
from modules.market.backend.board_services.common import (
    _to_yahoo_symbol,
    compute_breadth_buckets,
    filter_liquid_tw_movers,
)
from modules.market.backend.board_services.constants import (
    DEFAULT_BENCHMARKS,
    DEFAULT_GLOBAL_GROUPS,
)
from modules.market.backend.board_services.equities_tw import (
    merge_institutional_flow,
    parse_fugle_snapshot_rows,
    resolve_eod_coherence,
    select_core_120_symbols,
)
from modules.market.backend.intel_providers.common import _normalize_region
from modules.market.backend.intel_providers.crypto_macro import (
    event_matches_countries,
    macro_countries_for_records,
)
from modules.market.backend.screener_parts.scope import (
    _query_market_rows,
    adj_mode_for_record,
    board_snapshot_error,
)
from modules.market.backend.screener_parts.snapshots import _mark_halted_stocks
from modules.market.backend.sources.twse import parse_mis_row


def _sample_mi_index(trade_date: str) -> dict[str, Any]:
    return {
        "date": trade_date,
        "indices": {
            "^TWII": {
                "symbol": "^TWII",
                "name": "發行量加權股價指數",
                "close": 23150.25,
                "change": 180.50,
                "changePercent": 0.79,
                "prevClose": 22969.75,
            }
        },
        "marketTurnover": 380_000_000_000.0,
        "rows": [
            {
                "code": "2330",
                "symbol": "2330.TW",
                "name": "台積電",
                "assetClass": "equity",
                "securityType": "common_stock",
                "currency": "TWD",
                "mic": "XTAI",
                "close": 1080.0,
                "open": 1070.0,
                "high": 1085.0,
                "low": 1065.0,
                "prevClose": 1060.0,
                "change": 20.0,
                "changePercent": 1.89,
                "volume": 32_000_000.0,
                "turnover": 34_560_000_000.0,
            },
            {
                "code": "2327",
                "symbol": "2327.TW",
                "name": "國巨",
                "assetClass": "equity",
                "securityType": "common_stock",
                "currency": "TWD",
                "mic": "XTAI",
                "close": 520.0,
                "open": 515.0,
                "high": 525.0,
                "low": 510.0,
                "prevClose": 510.0,
                "change": 10.0,
                "changePercent": 1.96,
                "volume": 2_000_000.0,
                "turnover": 1_040_000_000.0,
            },
            {
                "code": "0050",
                "symbol": "0050.TW",
                "name": "元大台灣50",
                "assetClass": "fund",
                "securityType": "etf",
                "currency": "TWD",
                "mic": "XTAI",
                "close": 195.5,
                "open": 194.0,
                "high": 196.0,
                "low": 193.5,
                "prevClose": 194.0,
                "change": 1.5,
                "changePercent": 0.77,
                "volume": 10_000_000.0,
                "turnover": 1_955_000_000.0,
            },
        ],
    }


def _sample_tpex_quotes(trade_date: str) -> dict[str, Any]:
    return {
        "date": trade_date,
        "marketTurnover": 95_000_000_000.0,
        "rows": [
            {
                "code": "6488",
                "symbol": "6488.TWO",
                "name": "環球晶",
                "assetClass": "equity",
                "securityType": "common_stock",
                "currency": "TWD",
                "mic": "ROCO",
                "close": 516.0,
                "open": 510.0,
                "high": 520.0,
                "low": 505.0,
                "prevClose": 500.0,
                "change": 16.0,
                "changePercent": 3.20,
                "volume": 1_800_000.0,
                "turnover": 928_800_000.0,
            },
            {
                "code": "5347",
                "symbol": "5347.TWO",
                "name": "世界",
                "assetClass": "equity",
                "securityType": "common_stock",
                "currency": "TWD",
                "mic": "ROCO",
                "close": 98.5,
                "open": 100.0,
                "high": 100.5,
                "low": 98.0,
                "prevClose": 101.0,
                "change": -2.5,
                "changePercent": -2.48,
                "volume": 6_000_000.0,
                "turnover": 591_000_000.0,
            },
        ],
    }


class _FakeTwseSource:
    """In-memory deterministic stand-in for TwseSource fetch methods (zero network)."""

    def __init__(
        self,
        *,
        mi_index: dict[str, Any] | None = None,
        tpex_quotes: dict[str, Any] | None = None,
        mis_rows: dict[str, dict[str, Any]] | None = None,
        twse_insti: dict[str, Any] | None = None,
        tpex_insti: dict[str, Any] | None = None,
    ) -> None:
        self._mi_index = mi_index
        self._tpex_quotes = tpex_quotes
        self._mis_rows = mis_rows or {}
        self._twse_insti = twse_insti
        self._tpex_insti = tpex_insti
        self.mis_calls: list[list[str]] = []

    def company_meta(self) -> dict[str, dict[str, Any]]:
        return {
            "2330.TW": {"symbol": "2330.TW", "name": "台積電", "industry": "Semiconductors", "issuedShares": 25_932_733_242},
            # Flexible par-value stock (2.5 TWD par): exact issuedShares, never derived from 10 TWD par.
            "2327.TW": {"symbol": "2327.TW", "name": "國巨", "industry": "Electronic Parts & Components", "issuedShares": 418_000_000},
            "6488.TWO": {"symbol": "6488.TWO", "name": "環球晶", "industry": "Semiconductors", "issuedShares": 478_150_000},
            "5347.TWO": {"symbol": "5347.TWO", "name": "世界", "industry": "Semiconductors", "issuedShares": 1_839_000_000},
        }

    async def fetch_twse_companies(self) -> dict[str, dict[str, Any]]:
        return {k.split(".")[0]: v for k, v in self.company_meta().items() if k.endswith(".TW")}

    async def fetch_tpex_companies(self) -> dict[str, dict[str, Any]]:
        return {k.split(".")[0]: v for k, v in self.company_meta().items() if k.endswith(".TWO")}

    async def fetch_mi_index(self) -> dict[str, Any]:
        assert self._mi_index is not None
        return self._mi_index

    async def fetch_tpex_quotes(self) -> dict[str, Any]:
        assert self._tpex_quotes is not None
        return self._tpex_quotes

    async def fetch_twse_valuation(self) -> tuple[str | None, dict[str, dict[str, float | None]]]:
        return "2026-12-24", {
            "2330.TW": {"pe": 24.5, "pb": 6.8, "dy": 1.65},
            "2327.TW": {"pe": 14.2, "pb": 2.4, "dy": 5.80},
        }

    async def fetch_tpex_valuation(self) -> tuple[str | None, dict[str, dict[str, float | None]]]:
        return "2026-12-24", {
            "6488.TWO": {"pe": 18.0, "pb": 3.1, "dy": 4.20},
            "5347.TWO": {"pe": 16.5, "pb": 3.5, "dy": 6.40},
        }

    async def fetch_twse_institutional(self) -> dict[str, Any] | None:
        return self._twse_insti

    async def fetch_tpex_institutional(self) -> dict[str, Any] | None:
        return self._tpex_insti

    async def fetch_mis_quotes(self, symbols: list[str]) -> dict[str, dict[str, Any]]:
        self.mis_calls.append(list(symbols))
        return {s.upper(): self._mis_rows[s.upper()] for s in symbols if s.upper() in self._mis_rows}


class _FakePaidFugleSource:
    key_configured = True

    def __init__(self, tse: list[dict[str, Any]] | None, otc: list[dict[str, Any]] | None) -> None:
        self._tse = tse
        self._otc = otc
        self.calls: list[str] = []
        self.supports_called = 0

    async def supports_snapshot_quotes(self) -> bool:
        self.supports_called += 1
        return True

    async def fetch_snapshot_quotes(self, market: str = "TSE") -> list[dict[str, Any]] | None:
        self.calls.append(market)
        return self._tse if market == "TSE" else self._otc


def test_tw_constants_yahoo_mapping_and_breadth():
    assert [b["symbol"] for b in DEFAULT_BENCHMARKS["tw"]] == ["^TWII", "^TPEX", "0050.TW"]
    assert [b["kind"] for b in DEFAULT_BENCHMARKS["tw"]] == ["index", "index", "equity"]
    apac = next(g for g in DEFAULT_GLOBAL_GROUPS if g["name"] == "Asia-Pacific")
    assert "^TWII" in [it["symbol"] for it in apac["items"]]

    assert _to_yahoo_symbol("2330.TW", "TW") == "2330.TW"
    assert _to_yahoo_symbol("6488.TWO", "TW") == "6488.TWO"
    assert _to_yahoo_symbol("^TWII", "TW") == "^TWII"
    assert _to_yahoo_symbol("^TPEX", "TW") is None

    br = compute_breadth_buckets([-9.9, -4.0, 0.0, 2.5, 9.8], ten_pct_limits=True)
    assert len(br["buckets"]) == 13
    assert br["up"] == 2 and br["down"] == 2 and br["flat"] == 1
    # Legacy kwarg still supported
    br_legacy = compute_breadth_buckets([-9.9, 9.8], cn_limits=True)
    assert len(br_legacy["buckets"]) == 13

    movers = filter_liquid_tw_movers([
        {"code": "030001.TW", "last": 10.0, "turnover": 50_000_000.0},  # warrant excluded
        {"code": "^TWII", "assetClass": "index", "last": 23000.0, "turnover": 1e11},  # index excluded
        {"code": "9999.TW", "last": 3.0, "turnover": 20_000_000.0},  # penny excluded
        {"code": "8888.TW", "last": 30.0, "turnover": 100_000.0},  # illiquid excluded
        {"code": "2330.TW", "last": 1080.0, "turnover": 34_000_000_000.0},
    ])
    assert [r["code"] for r in movers] == ["2330.TW"]


def test_institutional_flow_3step_coherence_merge():
    twse_t1 = {"date": "2026-12-23", "foreign": 10e9, "trust": 2e9, "dealer": -1e9, "total": 11e9}
    tpex_t1 = {"date": "2026-12-23", "foreign": 1.5e9, "trust": 0.5e9, "dealer": 0.2e9, "total": 2.2e9}
    twse_t2 = {"date": "2026-12-24", "foreign": -5e9, "trust": 3e9, "dealer": 1e9, "total": -1e9}
    tpex_t2 = {"date": "2026-12-24", "foreign": -1e9, "trust": 0.8e9, "dealer": 0.2e9, "total": 0.0}

    # Step 3 cold-start mismatch -> newer single exchange only, explicit scope
    cold = merge_institutional_flow(twse_t2, tpex_t1, prev_cached=None)
    assert cold is not None
    assert cold["scope"] == "twse_only"
    assert cold["asOfDate"] == "2026-12-24"
    assert cold["foreign"] == -5e9

    # Step 1 same date -> combined sum
    combined_t1 = merge_institutional_flow(twse_t1, tpex_t1, prev_cached=None)
    assert combined_t1 is not None
    assert combined_t1["scope"] == "combined"
    assert combined_t1["asOfDate"] == "2026-12-23"
    assert combined_t1["foreign"] == 11.5e9
    assert combined_t1["trust"] == 2.5e9
    assert combined_t1["dealer"] == -0.8e9
    assert combined_t1["total"] == 13.2e9

    # Step 2 staggered T/T-1 with existing combined cache -> hold prior combined cache (zero mixing!)
    held = merge_institutional_flow(twse_t2, tpex_t1, prev_cached=combined_t1)
    assert held == combined_t1

    # Step 1 once TPEx settles T -> upgrades cleanly to T combined
    combined_t2 = merge_institutional_flow(twse_t2, tpex_t2, prev_cached=held)
    assert combined_t2 is not None
    assert combined_t2["scope"] == "combined"
    assert combined_t2["asOfDate"] == "2026-12-24"
    assert combined_t2["foreign"] == -6e9


def test_eod_coherence_and_mis_z_dash_rules():
    # Same date -> eod_full
    full = resolve_eod_coherence(_sample_mi_index("2026-12-24"), _sample_tpex_quotes("2026-12-24"))
    assert full["mode"] == "eod_full"
    assert full["tradeDate"] == "2026-12-24"
    assert full["settledExchanges"] == ["TWSE", "TPEx"]
    assert len(full["rows"]) == 5

    # Staggered TWSE T, TPEx T-1 -> eod_partial with ONLY TWSE rows (never mixes T-1 TPEx!)
    partial_twse = resolve_eod_coherence(_sample_mi_index("2026-12-24"), _sample_tpex_quotes("2026-12-23"))
    assert partial_twse["mode"] == "eod_partial"
    assert partial_twse["tradeDate"] == "2026-12-24"
    assert partial_twse["settledExchanges"] == ["TWSE"]
    assert all(r["symbol"].endswith(".TW") for r in partial_twse["rows"])

    # Staggered TPEx T, TWSE T-1 -> eod_partial with ONLY TPEx rows
    partial_tpex = resolve_eod_coherence(_sample_mi_index("2026-12-23"), _sample_tpex_quotes("2026-12-24"))
    assert partial_tpex["mode"] == "eod_partial"
    assert partial_tpex["tradeDate"] == "2026-12-24"
    assert partial_tpex["settledExchanges"] == ["TPEx"]
    assert all(r["symbol"].endswith(".TWO") for r in partial_tpex["rows"])

    # MIS z == "-" rules (limit-up bid1, limit-down ask1, untraded None never 0)
    lu = parse_mis_row({"ex": "tse", "c": "2330", "d": "20261224", "y": "1000", "z": "-", "b": "1100.00_1095.00_", "a": "-", "v": "12"})
    ld = parse_mis_row({"ex": "otc", "c": "6488", "d": "20261224", "y": "500", "z": "-", "b": "-", "a": "450.00_450.50_", "v": "5"})
    untraded = parse_mis_row({"ex": "tse", "c": "1101", "d": "20261224", "y": "30", "z": "-", "b": "29.90_", "a": "30.10_", "v": "0"})
    assert lu is not None and lu["last"] == 1100.0 and lu["volume"] == 12_000.0
    assert ld is not None and ld["last"] == 450.0 and ld["volume"] == 5_000.0
    assert untraded is not None and untraded["last"] is None

    # Core 120 selection: max 90 TWSE + 30 TPEx, prioritizes cached turnover
    core = select_core_120_symbols([
        {"symbol": "9991.TW", "assetClass": "equity", "turnover": 9e12},
        {"symbol": "8991.TWO", "assetClass": "equity", "turnover": 8e12},
    ])
    assert len(core) == 120
    assert core[0] == "9991.TW"
    assert core[90] == "8991.TWO"

    # Paid Fugle snapshot coherence: drops stale-date rows & warrants, multiplies lots -> shares (*1000)
    fg = parse_fugle_snapshot_rows(
        [
            {"symbol": "2330", "name": "台積電", "date": "2026-12-24", "lastPrice": 1090.0, "previousClose": 1060.0, "tradeVolume": 20000, "tradeValue": 2.18e10},
            {"symbol": "030001", "name": "權證", "date": "2026-12-24", "lastPrice": 2.0, "previousClose": 1.8},
            {"symbol": "1101", "name": "台泥", "date": "2026-12-23", "lastPrice": 32.0, "previousClose": 31.5},
        ],
        [
            {"symbol": "6488", "name": "環球晶", "date": "2026-12-24", "lastPrice": 520.0, "previousClose": 500.0, "tradeVolume": 1500, "tradeValue": 7.8e8},
        ],
    )
    assert fg["date"] == "2026-12-24"
    assert fg["complete"] is True
    assert [r["symbol"] for r in fg["rows"]] == ["2330.TW", "6488.TWO"]
    assert fg["rows"][0]["volume"] == 20_000_000.0
    assert fg["rows"][1]["volume"] == 1_500_000.0

    # Date mismatch between TSE and OTC sets complete=False so live_full is not emitted
    fg_mismatch = parse_fugle_snapshot_rows(
        [{"symbol": "2330", "name": "台積電", "date": "2026-12-25", "lastPrice": 1100.0, "tradeVolume": 1000}],
        [{"symbol": "6488", "name": "環球晶", "date": "2026-12-24", "lastPrice": 520.0, "tradeVolume": 500}],
    )
    assert fg_mismatch["complete"] is False


def test_tw_board_3state_overview_and_screener_isolation(tmp_path: Path, monkeypatch):
    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            # 1) eod_full state
            monkeypatch.setattr("modules.market.backend.board_services.equities_tw.tw_expected_trade_day", lambda: "2026-12-24")
            fake_twse = _FakeTwseSource(
                mi_index=_sample_mi_index("2026-12-24"),
                tpex_quotes=_sample_tpex_quotes("2026-12-24"),
                twse_insti={"date": "2026-12-24", "foreign": 10e9, "trust": 2e9, "dealer": -1e9, "total": 11e9},
                tpex_insti={"date": "2026-12-24", "foreign": 1e9, "trust": 0.5e9, "dealer": 0.5e9, "total": 2e9},
                mis_rows={
                    "^TWII": {"symbol": "^TWII", "date": "2026-12-24", "last": 23180.0, "prevClose": 22969.75, "change": Decimal("210.25"), "changePercent": Decimal("0.92"), "asOfNs": 1_798_100_000_000_000_000},
                    "^TPEX": {"symbol": "^TPEX", "date": "2026-12-24", "last": 265.4, "prevClose": 262.0, "change": Decimal("3.4"), "changePercent": Decimal("1.30"), "asOfNs": 1_798_100_000_000_000_000},
                    "0050.TW": {"symbol": "0050.TW", "date": "2026-12-24", "last": 196.0, "prevClose": 194.0, "change": Decimal("2.0"), "changePercent": Decimal("1.03"), "asOfNs": 1_798_100_000_000_000_000},
                },
            )
            m.board._tw._twse_source = lambda: fake_twse  # type: ignore[method-assign]
            m.board._tw._fugle_source = lambda: None  # type: ignore[method-assign]

            ov = await m.board.overview({"market": "tw", "force": True}, None)
            assert ov["snapshotMode"] == "eod_full"
            assert ov["tradeDate"] == "2026-12-24"
            assert ov["institutionalFlow"]["scope"] == "combined"
            assert ov["institutionalFlow"]["foreign"] == 11e9
            assert len(ov["breadth"]["buckets"]) == 13
            # Benchmarks preserve 0050.TW kind="equity" and overlay MIS + ^TPEX intraday sample
            b_by_sym = {b["symbol"]: b for b in ov["benchmarks"]}
            assert b_by_sym["0050.TW"]["kind"] == "equity"
            assert b_by_sym["^TWII"]["last"] == 23180.0
            assert b_by_sym["^TPEX"]["last"] == 265.4
            assert len(b_by_sym["^TPEX"]["intraday"]) == 1
            # Map tiles show company names (not raw tickers) and exact issuedShares market cap
            tile_names = {s["name"] for g in ov["mapGroups"] for s in g["stocks"]}
            assert "台積電" in tile_names and "2330.TW" not in tile_names
            row_2327 = next(r for r in m.board._tw_snapshot["rows"] if r["symbol"] == "2327.TW")
            assert row_2327["cap"] == 520.0 * 418_000_000
            assert row_2327["dy"] == 5.80

            # 2) live_core state (official EOD still T-1 while expected_day is T)
            monkeypatch.setattr("modules.market.backend.board_services.equities_tw.tw_expected_trade_day", lambda: "2026-12-25")
            fake_twse._mis_rows.update({
                "2330.TW": {"symbol": "2330.TW", "name": "台積電", "date": "2026-12-25", "last": 1100.0, "prevClose": 1080.0, "change": Decimal("20"), "changePercent": Decimal("1.85"), "volume": 15_000_000.0},
                # Stale T-1 MIS row MUST be rejected in live_core!
                "6488.TWO": {"symbol": "6488.TWO", "name": "環球晶", "date": "2026-12-24", "last": 516.0, "prevClose": 500.0, "change": Decimal("16"), "changePercent": Decimal("3.20"), "volume": 1_000_000.0},
            })
            ov_core = await m.board.overview({"market": "tw", "force": True}, None)
            assert ov_core["snapshotMode"] == "live_core"
            assert ov_core["tradeDate"] == "2026-12-25"
            assert [r["symbol"] for r in m.board._tw_snapshot["rows"]] == ["2330.TW"]
            # CRITICAL: Screener EOD cache is NOT degraded to the 120-stock live_core subset!
            assert len(m.board._tw_eod_snapshot["rows"]) == 5

            # 3) Screener preset:tw_high_yield uses full EOD snapshot with official percent dy >= 5
            res_hy = await m.screener.run({"presetId": "preset:tw_high_yield", "fill": "none"}, None)
            col_idx = {c["name"]: i for i, c in enumerate(res_hy["columns"])}
            syms = [row[col_idx["symbol"]] for row in res_hy["rows"]]
            dys = [row[col_idx["dy"]] for row in res_hy["rows"]]
            # 5347.TWO (dy=6.40) and 2327.TW (dy=5.80) pass; 2330.TW (1.65) and 6488.TWO (4.20) excluded
            assert syms == ["5347.TWO", "2327.TW"]
            assert dys == [6.4, 5.8]

            # 4) live_full state (paid Fugle key): fetches TSE once (never calls supports_snapshot_quotes), lots -> shares
            fake_fugle = _FakePaidFugleSource(
                [{"symbol": "2330", "name": "台積電", "date": "2026-12-25", "lastPrice": 1105.0, "previousClose": 1080.0, "tradeVolume": 20_000, "tradeValue": 2.21e10}],
                [{"symbol": "6488", "name": "環球晶", "date": "2026-12-25", "lastPrice": 525.0, "previousClose": 516.0, "tradeVolume": 1_200, "tradeValue": 6.3e8}],
            )
            m.board._tw._fugle_source = lambda: fake_fugle  # type: ignore[method-assign]
            ov_paid = await m.board.overview({"market": "tw", "force": True}, None)
            assert ov_paid["snapshotMode"] == "live_full"
            assert fake_fugle.supports_called == 0
            assert fake_fugle.calls == ["TSE", "OTC"]
            assert {r["symbol"] for r in m.board._tw_snapshot["rows"]} == {"2330.TW", "6488.TWO"}
            row_2330_paid = next(r for r in m.board._tw_snapshot["rows"] if r["symbol"] == "2330.TW")
            assert row_2330_paid["volume"] == 20_000_000.0

            # Partial / mismatched paid Fugle (OTC missing or stale date) MUST NOT emit live_full or overwrite _tw_eod_snapshot
            partial_fugle = _FakePaidFugleSource(
                [{"symbol": "2330", "name": "台積電", "date": "2026-12-26", "lastPrice": 1120.0, "tradeVolume": 5000}],
                None,
            )
            m.board._tw._fugle_source = lambda: partial_fugle  # type: ignore[method-assign]
            assert await m.board._tw._try_paid_fugle_snapshot(fake_twse) is None
            assert partial_fugle.calls == ["TSE", "OTC"]
            assert m.board._tw_eod_snapshot["tradeDate"] == "2026-12-25"

            # 5) market_breadth("TW")
            m.board._tw._fugle_source = lambda: fake_fugle  # type: ignore[method-assign]
            br_tw = await m.board.market_breadth("TW")
            assert br_tw["market"] == "tw"
            assert br_tw["total"] == 2
        finally:
            await m.close()

    asyncio.run(run())


def test_tw_eod_partial_preserves_screener_tpex_and_dynamic_treemap_i18n(tmp_path: Path, monkeypatch):
    """P1 #3 + P2 #6 + P2 #9: eod_partial preserves full-market Screener TPEx rows, refreshes at 45s TTL, and localizes mapGroups dynamically."""
    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            monkeypatch.setattr("modules.market.backend.board_services.equities_tw.tw_expected_trade_day", lambda: "2026-12-24")
            fake_twse = _FakeTwseSource(
                mi_index=_sample_mi_index("2026-12-24"),
                tpex_quotes=_sample_tpex_quotes("2026-12-24"),
                twse_insti={"date": "2026-12-24", "foreign": 1e9, "trust": 0.0, "dealer": 0.0, "total": 1e9},
                tpex_insti={"date": "2026-12-24", "foreign": 1e8, "trust": 0.0, "dealer": 0.0, "total": 1e8},
            )
            m.board._tw._twse_source = lambda: fake_twse  # type: ignore[method-assign]
            m.board._tw._fugle_source = lambda: None  # type: ignore[method-assign]

            # 1) Seed T-1 eod_full (both TWSE and TPEx settled) and test runtime EN <-> zh-CN mapGroups localization
            zh_path = Path(__file__).resolve().parents[3] / "modules" / "market" / "locales" / "zh-CN.json"
            prev_files = dict(sdk_i18n._files)
            prev_platform = dict(sdk_i18n._platform_files)
            prev_lang = sdk_i18n.language()
            sdk_i18n.configure({"zh-CN": zh_path}, "en")
            try:
                ov_en = await m.board.overview({"market": "tw", "force": True}, None)
                assert ov_en["snapshotMode"] == "eod_full"
                assert {r["symbol"] for r in m.board._tw_eod_snapshot["rows"]} >= {"2330.TW", "6488.TWO", "5347.TWO"}
                # Cached TW snapshot rows store canonical English industry
                row_2330 = next(r for r in m.board._tw_snapshot["rows"] if r["symbol"] == "2330.TW")
                assert row_2330["industry"] == "Semiconductors"
                en_groups = {g["name"] for g in ov_en["mapGroups"]}
                assert "Semiconductors" in en_groups

                # Switching language EN -> zh-CN updates overview mapGroups immediately from cached snapshot!
                sdk_i18n.set_language("zh-CN")
                ov_zh = await m.board.overview({"market": "tw", "force": False}, None)
                zh_groups = {g["name"] for g in ov_zh["mapGroups"]}
                assert "Semiconductors" not in zh_groups
                assert "半导体" in zh_groups
            finally:
                sdk_i18n.configure(prev_files, prev_lang, prev_platform)

            # 2) Next day T (2026-12-25): TWSE settles first while TPEx is still T-1 -> eod_partial!
            monkeypatch.setattr("modules.market.backend.board_services.equities_tw.tw_expected_trade_day", lambda: "2026-12-25")
            fake_twse._mi_index = _sample_mi_index("2026-12-25")
            # tpex_quotes stays at 2026-12-24
            ov_partial = await m.board.overview({"market": "tw", "force": True}, None)
            assert ov_partial["snapshotMode"] == "eod_partial"
            assert ov_partial["tradeDate"] == "2026-12-25"
            assert ov_partial["settledExchanges"] == ["TWSE"]
            # CRITICAL: TwPage displays eod_partial, while Screener _tw_eod_snapshot STILL keeps all TPEx .TWO rows!
            eod_syms = {r["symbol"] for r in m.board._tw_eod_snapshot["rows"]}
            assert m.board._tw_eod_snapshot["snapshotMode"] == "eod_full"
            assert "6488.TWO" in eod_syms and "5347.TWO" in eod_syms
            res_hy = await m.screener.run({"presetId": "preset:tw_high_yield", "fill": "none"}, None)
            col_idx = {c["name"]: i for i, c in enumerate(res_hy["columns"])}
            assert "5347.TWO" in [row[col_idx["symbol"]] for row in res_hy["rows"]]

            # 3) Shorter 45s TTL when eod_partial: once TPEx posts 2026-12-25 and >45s elapsed, transitions to eod_full!
            fake_twse._tpex_quotes = _sample_tpex_quotes("2026-12-25")
            m.board._tw._eod_at = time.monotonic() - 50.0  # >45s (< 180s)
            snap_upgraded = await m.board._tw._fetch_eod_bundle(fake_twse, force=False)
            assert snap_upgraded["snapshotMode"] == "eod_full"
            assert snap_upgraded["tradeDate"] == "2026-12-25"
            assert m.board._tw_eod_snapshot["tradeDate"] == "2026-12-25"

            # 4) _fugle_source respects registry.usable(entry): rejected Fugle key returns None!
            from modules.market.backend.sources.fugle import FugleSource
            from tests.fixtures.market.replay import ReplayEgress

            m2 = Market(None, tmp_path / "m2", egress=ReplayEgress(), sources=[])
            try:
                fg_src = FugleSource(m2)
                m2.registry.add(fg_src)
                await m2.start(load_catalogs=False)
                await m2.admin.configure("fugle", {"apiKey": "bad-key"}, allow_secrets=True, defer_switch=True)
                assert m2.board._tw._fugle_source() is fg_src
                m2.registry.set_rejected("fugle", "unauthorized")
                assert m2.board._tw._fugle_source() is None
            finally:
                await m2.close()
        finally:
            await m.close()

    asyncio.run(run())


def test_tw_screener_scope_watchlists_detail_global_and_macro(tmp_path: Path):
    async def run():
        m = Market(None, tmp_path / "m", user_dir=tmp_path / "user")
        try:
            # Seed TW equity, fund (including USD ETF counter), and indices
            m.identity.upsert_listings("TW", [
                {"type": "listing", "market": "TW", "code": "2330.TW", "name": "台積電", "assetClass": "equity", "securityType": "common_stock", "currency": "TWD", "mic": "XTAI", "calendarId": "XTAI"},
                {"type": "listing", "market": "TW", "code": "6488.TWO", "name": "環球晶", "assetClass": "equity", "securityType": "common_stock", "currency": "TWD", "mic": "ROCO", "calendarId": "XTAI"},
                {"type": "listing", "market": "TW", "code": "0050.TW", "name": "元大台灣50", "assetClass": "fund", "securityType": "etf", "currency": "TWD", "mic": "XTAI", "calendarId": "XTAI"},
                {"type": "listing", "market": "TW", "code": "00687C.TWO", "name": "國泰20年美債+櫃U", "assetClass": "fund", "securityType": "etf", "currency": "USD", "mic": "ROCO", "calendarId": "XTAI"},
                {"type": "listing", "market": "TW", "code": "^TWII", "name": "TAIEX", "assetClass": "index", "securityType": "index", "currency": "TWD", "mic": "XTAI", "calendarId": "XTAI"},
                {"type": "listing", "market": "TW", "code": "^TPEX", "name": "TPEx Index", "assetClass": "index", "securityType": "index", "currency": "TWD", "mic": "ROCO", "calendarId": "XTAI"},
            ], source="twse")
            id_2330 = m.identity.find_code("TW", "2330.TW")
            id_0050 = m.identity.find_code("TW", "0050.TW")
            id_00687c = m.identity.find_code("TW", "00687C.TWO")
            assert id_2330 and id_0050 and id_00687c

            # Screener scope excludes indices, includes equity + fund, and uses "split" adjustment
            raw_rows = _query_market_rows(m.identity.db(), "TW", None, False)
            assert len(raw_rows) == 4
            rec_2330 = m.identity.record(id_2330)
            assert rec_2330 is not None
            assert adj_mode_for_record(rec_2330) == "split"

            # Pre-populate screener _scope_cache BEFORE TW snapshot loads (industries initially empty)
            from modules.market.backend.screener_parts.snapshots import _resolve_scope_metadata

            scope_recs = await m.screener._resolve_scope({"kind": "market", "market": "TW"}, None)
            _ids0, _s0, _n0, _v0, inds_before, _a0 = _resolve_scope_metadata(m.screener, scope_recs)
            assert not any(inds_before)

            # Halted detection & snapshot error lookup for TW
            snap = {"halted": np.zeros(1, dtype=bool)}
            _mark_halted_stocks(snap, {"volume": np.array([[0.0]])}, np.array([1]), ["TW"])
            assert bool(snap["halted"][0]) is True
            assert board_snapshot_error(SimpleNamespace(_errors={"tw_snapshot": "timeout"}), {"market": "TW"}, None) == "timeout"

            # Synthetic assetClass & USD currency preserved for TW ETFs in screener_live
            tpex_with_usd_etf = _sample_tpex_quotes("2026-12-24")
            tpex_with_usd_etf["rows"].append({
                "code": "00687C", "symbol": "00687C.TWO", "name": "國泰20年美債+櫃U",
                "assetClass": "fund", "securityType": "etf", "currency": "USD", "mic": "ROCO",
                "close": 9.5, "open": 9.45, "high": 9.55, "low": 9.45, "prevClose": 9.45,
                "change": 0.05, "changePercent": 0.53, "volume": 50_000.0, "turnover": 475_000.0,
            })
            fake_twse = _FakeTwseSource(
                mi_index=_sample_mi_index("2026-12-24"),
                tpex_quotes=tpex_with_usd_etf,
                mis_rows={
                    "2330.TW": {"symbol": "2330.TW", "date": "2026-12-24", "last": 1095.0, "prevClose": 1060.0, "change": Decimal("35"), "changePercent": Decimal("3.30"), "volume": 20_000_000.0},
                    "^TWII": {"symbol": "^TWII", "date": "2026-12-24", "last": 23200.0, "prevClose": 22969.75, "change": Decimal("230.25"), "changePercent": Decimal("1.00")},
                    "^TPEX": {"symbol": "^TPEX", "date": "2026-12-24", "last": 266.0, "prevClose": 262.0, "change": Decimal("4.0"), "changePercent": Decimal("1.53"), "asOfNs": 1_798_100_000_000_000_000},
                },
            )
            m.board._tw._twse_source = lambda: fake_twse  # type: ignore[method-assign]
            m.board._tw._fugle_source = lambda: None  # type: ignore[method-assign]
            await m.board.refresh_tw_screener_snapshot_if_stale(wait=True, force=True)

            # _resolve_scope_metadata picks up TW industries once _tw_eod_snapshot is populated!
            ids_after, _s1, _n1, _v1, inds_after, _a1 = _resolve_scope_metadata(m.screener, scope_recs)
            assert dict(zip(ids_after, inds_after, strict=True))[id_2330] == "Semiconductors"

            snap_recs, snap_quotes = await m.board.screener_live_snapshot(
                {"kind": "market", "market": "TW"}, None, [], {}
            )
            etf_rec = next(r for r in snap_recs if r["symbol"] == "0050.TW")
            assert etf_rec["assetClass"] == "fund"
            usd_etf_rec = next(r for r in snap_recs if r["symbol"] == "00687C.TWO")
            assert usd_etf_rec["currency"] == "USD"
            tsmc_rec_snap = next(r for r in snap_recs if r["symbol"] == "2330.TW")
            assert tsmc_rec_snap["industry"] == "Semiconductors"
            assert snap_quotes["2330.TW"]["dy"] == 1.65

            # list_rows respects foreign-currency TW ETF (USD) instead of hardcoding TWD
            list_res = await m.board.list_rows({"listId": "preset:tw_turnover", "limit": 20}, None)
            ccy_by_sym = {r["symbol"]: r["ccy"] for r in list_res["rows"]}
            assert ccy_by_sym["00687C.TWO"] == "USD"
            assert ccy_by_sym["2330.TW"] == "TWD"

            # ETFs (0050.TW) group under "ETFs" / "ETF 基金", never "Equities" / "股票"
            tw_ov_en = await m.board.overview({"market": "tw"}, None)
            grp_names_en = {g["name"] for g in tw_ov_en["mapGroups"]}
            assert "ETFs" in grp_names_en
            assert "Equities" not in grp_names_en
            etf_grp_en = next(g for g in tw_ov_en["mapGroups"] if g["name"] == "ETFs")
            assert any(s["code"] == "0050.TW" for s in etf_grp_en["stocks"])

            # Watchlists metrics overlay TW snapshot + live MIS quote coherently (chg, volume, turnover=vol*last, cap=last*shares!)
            # Also verify TPEx OTC 6488.TWO receives full snapshot/valuation/cap metrics in parallel!
            id_6488 = m.identity.find_code("TW", "6488.TWO")
            assert id_6488 is not None
            wl_res = await m.board.watchlist_metrics({"instrumentIds": [id_2330, id_6488], "visibleIds": [id_2330, id_6488]})
            met_2330 = wl_res["metrics"][id_2330]
            assert met_2330["last"] == 1095.0
            assert met_2330["chg"] == 35.0
            assert met_2330["volume"] == 20_000_000.0
            assert met_2330["turnover"] == 20_000_000.0 * 1095.0  # NOT stale EOD 34.56B!
            assert met_2330["pe"] == 24.5
            assert met_2330["pb"] == 6.8
            assert met_2330["dy"] == 1.65
            assert met_2330["cap"] == 1095.0 * 25_932_733_242  # Recomputed at live last!

            met_6488 = wl_res["metrics"][id_6488]
            assert met_6488["last"] == 516.0
            assert met_6488["turnover"] == 928_800_000.0
            assert met_6488["pe"] == 18.0
            assert met_6488["pb"] == 3.1
            assert met_6488["dy"] == 4.20
            assert met_6488["cap"] == 516.0 * 478_150_000

            # Instrument Detail: ^TPEX synthesizes TW/index/XTAI cleanly without Yahoo error & gets MIS intraday sample
            det_tpex = await m.board.instrument_detail({"symbol": "^TPEX"})
            assert det_tpex["found"] is True
            assert det_tpex["instrument"]["market"] == "TW"
            assert det_tpex["instrument"]["kind"] == "index"
            assert det_tpex["instrument"]["last"] == 266.0
            assert len(det_tpex["intraday"]) >= 1

            det_2330 = await m.board.instrument_detail({"instrumentId": id_2330})
            assert det_2330["instrument"]["last"] == 1095.0
            assert det_2330["instrument"]["chg"] == 35.0
            assert det_2330["instrument"]["volume"] == 20_000_000.0
            assert det_2330["instrument"]["turnover"] == 20_000_000.0 * 1095.0
            assert det_2330["instrument"]["cap"] == 1095.0 * 25_932_733_242
            assert det_2330["instrument"]["pe"] == 24.5
            assert det_2330["instrument"]["dy"] == 1.65

            # Global Overview includes ^TWII with MIS live overlay
            gl = await m.board.global_view(None)
            apac_grp = next(g for g in gl["groups"] if g["name"] == "Asia-Pacific")
            twii_row = next(r for r in apac_grp["rows"] if r["symbol"] == "^TWII")
            assert twii_row["last"] == 23200.0
            assert twii_row["pct"] == 1.0

            # Intel region normalization & macro country matching
            assert _normalize_region(None, None, country_name="台湾") == ("TW", "TWD")
            assert _normalize_region(None, None, country_name="中国台湾") == ("TW", "TWD")
            assert macro_countries_for_records([rec_2330]) == {"TW", "US"}
            assert event_matches_countries({"country": "TW", "currency": "TWD", "title": "Taiwan CPI"}, {"TW", "US"}) is True
            assert event_matches_countries({"country": "JP", "currency": "JPY", "title": "BOJ Rate"}, {"TW", "US"}) is False
        finally:
            await m.close()

    asyncio.run(run())
