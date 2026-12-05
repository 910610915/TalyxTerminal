"""Comprehensive automated tests for v0.3.0 Block 1 (platform, vocabulary, bars, CFD terms, watchlist/screen migration)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import tomllib
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import numpy as np
import pytest
from talyx_sdk.columns import TextColumn
from talyx_sdk.jobs import Job, spawn

from host import updates as host_updates
from modules.chart.backend import changes as chart_changes
from modules.chart.backend.migration import convert_legacy_screen, migrate_to_market
from modules.chart.backend.store import Store as ChartStore
from modules.market.backend import bars as market_bars
from modules.market.backend import models as market_models
from modules.market.backend import public_results as market_results
from modules.market.backend.entry import upgrade_v6_watchlist_migration
from modules.market.backend.screens import Screens as MarketScreens
from modules.market.backend.store import SeriesKey, SeriesStore
from modules.market.backend.watchlists import Watchlists as MarketWatchlists
from modules.market.backend.workspace_store import WorkspaceStore
from vocabulary.identity import instrument_id
from vocabulary.instruments import (
    AUXILIARY_CAPABILITIES,
    MarketInstrument,
    MarketSeries,
    default_session_scope,
)
from vocabulary.python.types import Bar as VocabBar
from vocabulary.python.types import BarColumns as VocabBarColumns
from vocabulary.trading_day import trading_day_iso

REPO = Path(__file__).resolve().parents[2]


# ── 1. Version & update feed full-installer selection ───────────────────────


def test_pyproject_version_and_windows_mt5_dependency():
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert data["project"]["version"] == "0.3.0"
    deps = data["project"]["dependencies"]
    assert any("MetaTrader5" in d and "win32" in d for d in deps), deps


def test_update_check_selects_full_installer_for_0_3_0_on_dep_fingerprint_change(tmp_path, monkeypatch):
    import hashlib
    setup_bytes = b"MZ" + b"x" * 1024
    update_bytes = b"MZ" + b"y" * 512
    old_deps = "a" * 64
    new_deps = "b" * 64
    release_doc = {
        "tag_name": "v0.3.0",
        "html_url": "https://example.invalid/releases/tag/v0.3.0",
        "body": "v0.3.0 release with MetaTrader5 dependency.",
        "published_at": "2026-12-03T00:00:00Z",
        "assets": [
            {
                "name": host_updates.INSTALLER,
                "browser_download_url": "https://example.invalid/TALYX-Setup-x64.exe",
                "size": len(setup_bytes),
                "digest": "sha256:" + hashlib.sha256(setup_bytes).hexdigest(),
            },
            {
                "name": f"TALYX-Update-x64-{new_deps[:16]}.exe",
                "browser_download_url": "https://example.invalid/update.exe",
                "size": len(update_bytes),
                "digest": "sha256:" + hashlib.sha256(update_bytes).hexdigest(),
            },
        ],
    }
    payload = json.dumps(release_doc).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(host_updates, "FEED", f"http://127.0.0.1:{port}/releases")
        monkeypatch.setattr(host_updates, "current_version", lambda: "0.2.282")

        service = host_updates.Updates(lambda: True, tmp_path / "data", dependencies=old_deps)
        result = asyncio.run(service.check())
        assert result["problem"] is None
        assert result["latest"] is not None
        assert result["latest"]["version"] == "0.3.0"
        assert result["latest"]["installer"] is True
        assert result["latest"]["size"] == len(setup_bytes)
        assert service.asset is not None
        assert service.asset["url"].endswith(host_updates.INSTALLER)
        assert not service.asset.get("update")
    finally:
        server.shutdown()
        server.server_close()


# ── 2. Detached Job spawning & breakaway boundaries ─────────────────────────


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    handle = ctypes.windll.kernel32.OpenProcess(0x1000 | 0x00100000, False, pid)
    if not handle:
        return False
    try:
        return ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x102
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _kill_pid(pid: int) -> None:
    if not _pid_alive(pid):
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, 9)


def test_spawn_detached_survives_parent_and_host_jobs_without_pipe_hang(tmp_path):
    """spawn_detached breaks out of breakaway-enabled outer Jobs, closes inherited FDs so stdout reads
    never hang, survives outer Job termination, while regular jobs.spawn() children die with their Job."""
    detached_pid_file = tmp_path / "detached.pid"
    worker_pid_file = tmp_path / "worker.pid"

    child_code = f"""
import asyncio, pathlib, sys
from talyx_sdk.jobs import spawn, spawn_detached

async def run():
    det = spawn_detached([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path({str(detached_pid_file)!r}).write_text(str(det.pid), encoding="utf-8")

    worker_proc, _worker_job = await spawn([sys.executable, "-c", "import time; time.sleep(60)"])
    pathlib.Path({str(worker_pid_file)!r}).write_text(str(worker_proc.pid), encoding="utf-8")

    print("READY", flush=True)
    await asyncio.sleep(60)

asyncio.run(run())
"""
    async def scenario():
        outer_job = None
        sup_job = None
        detached_pid = None
        worker_pid = None
        try:
            outer_proc = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            outer_job = Job(outer_proc, allow_breakaway=True)

            sup_proc, sup_job = await spawn(
                [sys.executable, "-c", child_code],
                allow_breakaway=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            line = (await asyncio.wait_for(sup_proc.stdout.readline(), timeout=15)).decode().strip()
            assert line == "READY"
            detached_pid = int(detached_pid_file.read_text(encoding="utf-8"))
            worker_pid = int(worker_pid_file.read_text(encoding="utf-8"))
            assert _pid_alive(detached_pid)
            assert _pid_alive(worker_pid)

            # Terminate Supervisor Job (simulating Market restart) and confirm stdout.read() does NOT hang!
            sup_job.terminate()
            started = time.monotonic()
            rest = await asyncio.wait_for(sup_proc.stdout.read(), timeout=5.0)
            assert rest == b""
            assert time.monotonic() - started < 5.0
            await asyncio.sleep(0.2)
            assert not _pid_alive(worker_pid), "Regular jobs.spawn() worker must terminate with module Job"
            assert _pid_alive(detached_pid), "Detached process must survive module Job termination"

            # Terminate Desktop outer Job as well: detached process must still survive.
            outer_job.terminate()
            await asyncio.sleep(0.2)
            assert _pid_alive(detached_pid), "Detached process must survive outer Desktop Job close"
        finally:
            if sup_job is not None:
                sup_job.terminate()
            if outer_job is not None:
                outer_job.terminate()
            if detached_pid is not None:
                _kill_pid(detached_pid)
            if worker_pid is not None:
                _kill_pid(worker_pid)

    asyncio.run(scenario())


# ── 3. Vocabulary, trading day helper, Bar nullable columns, InstrumentTerms.cfd ──


def test_vocabulary_new_enums_and_fx_24_5_session_scope():
    cfd = MarketInstrument(
        identityVersion=1,
        venueId="mt5:MetaQuotes-Demo",
        symbol="EURUSD",
        displaySymbol="EURUSD",
        marketType="cfd",
        assetClass="fx",
        calendarId="FX_24_5",
        base="EUR",
        quote="USD",
        contractOrientation="none",
        adjustmentEligible=False,
    )
    assert cfd.marketType == "cfd"
    assert default_session_scope(cfd) == "continuous"
    crypto_24_7 = MarketInstrument(
        identityVersion=1, venueId="okx", symbol="BTC/USDT", displaySymbol="BTC/USDT",
        marketType="spot", assetClass="crypto", calendarId="24_7", base="BTC", quote="USDT",
        contractOrientation="none", adjustmentEligible=False,
    )
    assert default_session_scope(crypto_24_7) == "continuous"

    assert "quotes" in AUXILIARY_CAPABILITIES
    q_series = MarketSeries(
        instrumentId=cfd.instrumentId,
        capability="quotes",
        timeframe=None,
        priceBasis="last",
        sessionScope="continuous",
        adjustment="not_applicable",
    )
    assert q_series.capability == "quotes"

    for sec_type in ("reit", "closed_end_fund", "leveraged_etf"):
        hk = MarketInstrument(
            identityVersion=2,
            instrumentId="vi2_" + "0" * 32,
            venueId="HK",
            symbol="00823.HK",
            displaySymbol="00823.HK",
            marketType="spot",
            assetClass="fund",
            securityType=sec_type,
            calendarId="XHKG",
            currency="HKD",
            adjustmentEligible=True,
        )
        assert hk.securityType == sec_type
        assert hk.adjustmentEligible is True


def test_trading_day_conversion_ny_17_00_and_night_session():
    # DST spring-forward Sunday 2026-03-08: 18:00 America/New_York == 22:00 UTC -> belongs to Monday 2026-03-09
    sun_18_edt_ns = int(datetime(2026, 3, 8, 22, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(sun_18_edt_ns, "America/New_York", "17:00") == "2026-03-09"

    # 16:59 EDT on Sunday 2026-03-08 == 20:59 UTC -> still 2026-03-08
    sun_1659_edt_ns = int(datetime(2026, 3, 8, 20, 59, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(sun_1659_edt_ns, "America/New_York", "17:00") == "2026-03-08"

    # Winter EST Friday 2026-01-16 17:00 EST == 22:00 UTC -> next day 2026-01-17
    fri_17_est_ns = int(datetime(2026, 1, 16, 22, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(fri_17_est_ns, "America/New_York", "17:00") == "2026-01-17"

    # Futures night session: Asia/Shanghai + 21:00 -> 2026-05-05 21:00 CST (13:00 UTC) belongs to 2026-05-06
    cn_night_ns = int(datetime(2026, 5, 5, 13, 0, tzinfo=UTC).timestamp()) * 10**9
    assert trading_day_iso(cn_night_ns, "Asia/Shanghai", "21:00") == "2026-05-06"

    # Standard 00:00 cut in Europe/Athens and Etc/GMT-2
    athens_ns = int(datetime(2026, 7, 1, 21, 30, tzinfo=UTC).timestamp()) * 10**9  # 00:30 EEST on Jul 2
    assert trading_day_iso(athens_ns, "Europe/Athens", "00:00") == "2026-07-02"
    assert trading_day_iso(athens_ns, "Etc/GMT-2", "00:00") == "2026-07-01"


def test_bars_nullable_columns_fast_wire_old_parquet_group_and_adjust(tmp_path):
    # 1. Schema validation in both vocabulary and market models
    vb = VocabBar(
        seriesId="vs1_test", time="1704067200000000000", timeUnit="ns", closed=True,
        open="10", high="12", low="9", close="11", volume="100",
        turnover="1100", buyVolume="60", sellVolume="40", delta="20", poc="10.5",
    )
    assert vb.turnover.root == "1100" and vb.poc.root == "10.5"
    vbc = VocabBarColumns(
        time=["1704067200000000000"], closeTime=["1704067260000000000"],
        open=["10"], high=["12"], low=["9"], close=["11"], volume=["100"],
        turnover=[None], buyVolume=["60"], sellVolume=["40"], delta=["20"], poc=[None],
    )
    assert vbc.turnover == [None]

    # 2. to_wire(encoded=True) keeps TextColumn fast path with turnover
    base_t = 1704067200 * 10**9
    six_col = {
        "time": np.array([base_t, base_t + 60 * 10**9], dtype=np.int64),
        "close_time": np.array([base_t + 60 * 10**9, base_t + 120 * 10**9], dtype=np.int64),
        "open": np.array([10.0, 11.0], dtype=np.float64),
        "high": np.array([12.0, 13.0], dtype=np.float64),
        "low": np.array([9.0, 10.0], dtype=np.float64),
        "close": np.array([11.0, 12.0], dtype=np.float64),
        "volume": np.array([100.0, 200.0], dtype=np.float64),
        "turnover": np.array([1100.0, np.nan], dtype=np.float64),
    }
    wire_fast = market_bars.to_wire(six_col, encoded=True)
    assert isinstance(wire_fast["open"], TextColumn)
    assert isinstance(wire_fast["turnover"], TextColumn)
    wire_plain = market_bars.to_wire(six_col, encoded=False)
    assert wire_plain["turnover"] == ["1100", None]

    # 3. Old 5-col Parquet + new 6-col Parquet read & concat cleanly without rewriting old parts
    store = SeriesStore(tmp_path / "store")
    key = SeriesKey(instrument_id="vi2_test", capability="ohlcv", price_basis="last", session_scope="regular", timeframe="1d")
    day1 = int(datetime(2024, 1, 2, tzinfo=UTC).timestamp()) * 10**9
    day2 = int(datetime(2025, 1, 2, tzinfo=UTC).timestamp()) * 10**9
    old_5col = {
        "time": np.array([day1], dtype=np.int64),
        "close_time": np.array([day1 + 86400 * 10**9], dtype=np.int64),
        "open": np.array([10.0]), "high": np.array([11.0]), "low": np.array([9.5]),
        "close": np.array([10.5]), "volume": np.array([1000.0]),
    }
    new_6col = {
        "time": np.array([day2], dtype=np.int64),
        "close_time": np.array([day2 + 86400 * 10**9], dtype=np.int64),
        "open": np.array([20.0]), "high": np.array([21.0]), "low": np.array([19.5]),
        "close": np.array([20.5]), "volume": np.array([2000.0]),
        "turnover": np.array([41000.0]),
    }
    store.write(key, old_5col, source="test")
    store.write(key, new_6col, source="test")
    combined = store.read(key, day1, day2 + 86400 * 10**9)
    assert len(combined["time"]) == 2
    assert np.isnan(combined["turnover"][0])
    assert combined["turnover"][1] == pytest.approx(41000.0)

    # 4. bars.group(): incomplete turnover (any volume > 0 bar with NaN turnover) -> NaN; poc -> NaN
    mixed = {
        "time": np.array([base_t, base_t + 60 * 10**9], dtype=np.int64),
        "close_time": np.array([base_t + 60 * 10**9, base_t + 120 * 10**9], dtype=np.int64),
        "open": np.array([10.0, 11.0]), "high": np.array([12.0, 13.0]),
        "low": np.array([9.0, 10.0]), "close": np.array([11.0, 12.0]),
        "volume": np.array([100.0, 200.0]),
        "turnover": np.array([1100.0, np.nan]),
        "poc": np.array([10.5, 11.5]),
    }
    keys = np.array([base_t, base_t], dtype=np.int64)
    closes = np.array([base_t + 120 * 10**9, base_t + 120 * 10**9], dtype=np.int64)
    grouped_incomplete = market_bars.group(mixed, keys, closes)
    assert np.isnan(grouped_incomplete["turnover"][0])
    assert np.isnan(grouped_incomplete["poc"][0])

    complete = {**mixed, "turnover": np.array([1100.0, 2400.0])}
    grouped_complete = market_bars.group(complete, keys, closes)
    assert grouped_complete["turnover"][0] == pytest.approx(3500.0)

    # 5. bars.adjust(): turnover unchanged, poc scaled by price factor, orderflow volumes scaled by volume factor
    adj_in = {
        **complete,
        "buyVolume": np.array([60.0, 120.0]),
        "sellVolume": np.array([40.0, 80.0]),
        "delta": np.array([20.0, 40.0]),
    }
    split_time = np.array([base_t + 60 * 10**9], dtype=np.int64)
    adjusted = market_bars.adjust(adj_in, split_time, np.array([2.0]), np.array([1.0]), "split", "latest")
    # First bar is pre-split (price * 0.5, volume * 2), turnover stays raw 1100.0
    assert adjusted["turnover"][0] == pytest.approx(1100.0)
    assert adjusted["poc"][0] == pytest.approx(5.25)
    assert adjusted["buyVolume"][0] == pytest.approx(120.0)
    assert adjusted["sellVolume"][0] == pytest.approx(80.0)
    assert adjusted["delta"][0] == pytest.approx(40.0)


def test_instrument_terms_cfd_model_and_generated_contract():
    cfd = market_models.CfdExecutionMaterial(
        contractSize="100000",
        point="0.00001",
        digits=5,
        tickSize="0.00001",
        tickValue="1.0",
        volumeMin="0.01",
        volumeStep="0.01",
        volumeMax="100",
        currencyBase="EUR",
        currencyProfit="USD",
        currencyMargin="EUR",
        calcMode="forex",
        swapMode="points",
        swapLong="-5.2",
        swapShort="1.8",
        swapRollover3Days=3,
        marginRate="0.01",
    )
    terms = market_results.InstrumentTerms(
        instrumentId="vi1_test",
        symbol="mt5:MetaQuotes-Demo:EURUSD",
        fees=None,
        minQuantity="0.01",
        quantityIncrement="0.01",
        quantityUnit="lots",
        contractMultiplier="100000",
        priceIncrement="0.00001",
        unavailable={},
        cfd=cfd,
    )
    assert terms.cfd is not None and terms.cfd.contractSize == "100000"
    contract = json.loads((REPO / "modules/market/public/contract.json").read_text(encoding="utf-8"))
    defs_text = json.dumps(contract["$defs"])
    assert "CfdExecutionMaterial" in defs_text and "swapRollover3Days" in defs_text


# ── 4. Watchlist migration, old screen conversion, >200 cap, copy/delete, changes.py ──


def _make_inst(sym: str, venue: str = "okx") -> dict:
    base, quote = sym.split("/")
    raw = {
        "identityVersion": 1,
        "venueId": venue,
        "symbol": sym,
        "displaySymbol": sym,
        "marketType": "spot",
        "assetClass": "crypto",
        "base": base,
        "quote": quote,
        "contractOrientation": "none",
        "calendarId": "24_7",
        "adjustmentEligible": False,
    }
    return {**raw, "instrumentId": instrument_id(raw)}


class _StubMarket:
    def __init__(self, root: Path, known: dict[str, dict]):
        self.root = root
        self.known = known
        self.workspace_store = WorkspaceStore(root / "workspace.sqlite")
        self.watchlists = MarketWatchlists(self, self.workspace_store)
        self.screens = MarketScreens(self, self.workspace_store)
        self.public = self._Public(known)

    class _Public:
        def __init__(self, known):
            self.known = known

        async def match(self, text: str, _opts: dict):
            inst = self.known.get(text)
            return {"status": "found", "instrument": inst} if inst else {"status": "not_found"}

        async def record(self, text: str):
            inst = self.known.get(text)
            if inst is None:
                raise KeyError(text)
            return inst

        def spelling(self, inst: dict) -> str:
            return f"{inst['venueId']}:{inst['symbol']}"

        async def quotes(self, value: dict):
            return {"items": [{"instrumentId": sym, "quote": None} for sym in value["symbols"]]}

    def instrument_record(self, value: dict) -> dict:
        return value


def test_fresh_0_3_0_install_seeds_default_watchlist_in_market_without_chart(tmp_path):
    async def scenario():
        data_dir = tmp_path / "fresh_market"
        data_dir.mkdir()
        ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: _coro({"dataDir": str(data_dir)})))
        await upgrade_v6_watchlist_migration(ctx)

        btc = _make_inst("BTC/USDT")
        market = _StubMarket(data_dir, {"okx:BTC/USDT": btc, btc["instrumentId"]: btc})
        try:
            assert not market.watchlists.migration_pending()
            await market.watchlists.ensure_seeded("ws1")
            lists = market.watchlists.all("ws1")
            assert len(lists) == 1
            assert lists[0]["sections"][0]["members"][0]["instrument"]["instrumentId"] == btc["instrumentId"]
        finally:
            await market.watchlists.close()
            market.workspace_store.close()

    asyncio.run(scenario())


def test_v5_to_v6_upgrade_migrates_chart_watchlists_and_screens_idempotently(tmp_path):
    async def scenario():
        # 1. Existing v0.2.282 Market dataDir has identity.sqlite
        market_dir = tmp_path / "market_data"
        market_dir.mkdir()
        (market_dir / "identity.sqlite").write_bytes(b"SQLite format 3\x00")
        ctx = SimpleNamespace(platform=SimpleNamespace(storage=lambda: _coro({"dataDir": str(market_dir)})))
        await upgrade_v6_watchlist_migration(ctx)

        btc = _make_inst("BTC/USDT")
        eth = _make_inst("ETH/USDT")
        market = _StubMarket(market_dir, {"okx:BTC/USDT": btc, "okx:ETH/USDT": eth})

        # While migration is pending, Market must NOT seed a duplicate default watchlist
        assert market.watchlists.migration_pending()
        await market.watchlists.ensure_seeded("ws1")
        assert market.watchlists.all("ws1") == []

        # 2. Populate legacy v0.2.282 Chart SQLite store with watchlists, seeded marker, and 2 screens
        chart_store = ChartStore(tmp_path / "chart.db")
        legacy_wl = {
            "id": "wl-legacy001",
            "name": "My Old List",
            "revision": 4,
            "sections": [{"id": "s1", "name": "Core", "members": [{"instrument": btc}, {"instrument": eth}]}],
        }
        chart_store.put_object("watchlist", {"id": legacy_wl["id"], "value": legacy_wl}, "ws1")
        chart_store.put_object("seeded", {"id": "ws1"}, "ws1")

        builtin_screen = {
            "id": "sc-builtin01",
            "name": "RSI Oversold",
            "revision": 2,
            "scope": {"kind": "watchlist", "watchlistId": "wl-legacy001"},
            "timeframe": "1d",
            "conditions": [
                {
                    "left": {"kind": "indicator", "definition": {"source": "builtin", "id": "rsi"}, "params": {"length": 14}, "output": "rsi"},
                    "op": "less",
                    "right": {"kind": "value", "value": 30},
                },
                {
                    "left": {"kind": "price", "field": "close"},
                    "op": "greater",
                    "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "sma"}, "params": {"length": 200}, "output": "sma"},
                },
            ],
        }
        custom_screen = {
            "id": "sc-custom01",
            "name": "My Pyne Signal",
            "revision": 1,
            "scope": {"kind": "watchlist", "watchlistId": "wl-legacy001"},
            "timeframe": "1h",
            "conditions": [
                {
                    "left": {"kind": "indicator", "definition": {"source": "user", "id": "my_custom.py"}, "params": {"n": 5}, "output": "sig"},
                    "op": "greater",
                    "right": {"kind": "value", "value": 0},
                },
            ],
        }
        chart_store.put_object("screen", {"id": builtin_screen["id"], "value": builtin_screen}, "ws1")
        chart_store.put_object("screen", {"id": custom_screen["id"], "value": custom_screen}, "ws1")

        # Wire a fake Chart ctx calling directly into Market's write_watchlist / write_screen
        async def rpc(name: str, payload: dict, *, workspace=None):
            if name == "market.write_watchlist":
                return await market.watchlists.write_action(payload, workspace)
            if name == "market.write_screen":
                return await market.screens.write_action(payload, workspace)
            raise AssertionError(f"Unexpected call {name}")

        fake_chart = SimpleNamespace(store=chart_store, ctx=SimpleNamespace(call=rpc))

        # Run migration twice to prove idempotency
        assert await migrate_to_market(fake_chart) is True
        assert await migrate_to_market(fake_chart) is False

        # Also prove Market's migrate op itself is idempotent if called again directly
        dup = market.watchlists.migrate([{"workspaceId": "ws1", "seeded": True, "watchlists": [legacy_wl]}], done=True)
        assert dup["migrated"] == 0 and dup["skipped"] == 1

        # Verify pending flag cleared, original wl-legacy001 preserved, seeded preserved (no duplicate default!)
        assert not market.watchlists.migration_pending()
        await market.watchlists.ensure_seeded("ws1")
        wls = market.watchlists.all("ws1")
        assert [w["id"] for w in wls] == ["wl-legacy001"]
        assert wls[0]["name"] == "My Old List"
        assert wls[0]["revision"] == 4
        assert [m["instrument"]["instrumentId"] for m in wls[0]["sections"][0]["members"]] == [
            btc["instrumentId"], eth["instrumentId"],
        ]

        # Verify screens converted accurately
        screens = {s["id"]: s for s in market.screens.all("ws1")}
        assert set(screens) == {"sc-builtin01", "sc-custom01"}
        assert screens["sc-builtin01"]["mode"] == "formula"
        assert "rsi(close, 14)" in screens["sc-builtin01"]["formula"]
        assert "sma(close, 200)" in screens["sc-builtin01"]["formula"]
        assert screens["sc-custom01"]["mode"] == "draft"
        assert screens["sc-custom01"]["name"] == "My Pyne Signal"
        assert screens["sc-custom01"]["draftNote"]
        assert any("my_custom.py" in line for line in screens["sc-custom01"]["legacyConditions"])

        # Verify >200 symbols watchlist succeeds (200 cap removed)
        many = [{"instrument": _make_inst(f"COIN{i}/USDT")} for i in range(250)]
        big = market.watchlists.create("ws1", "Big 250", [{"id": "s1", "name": "All", "members": many}])
        assert sum(len(s["members"]) for s in big["sections"]) == 250

        # Verify workspace copy & delete copy/clean watchlists and remap screen watchlistId
        wl_map = market.watchlists.copy_workspace("ws1", "ws2")
        sc_map = market.screens.copy_workspace("ws1", "ws2", wl_map)
        assert len(wl_map) == 2 and len(sc_map) == 2
        ws2_screens = {s["name"]: s for s in market.screens.all("ws2")}
        assert ws2_screens["RSI Oversold"]["scope"]["watchlistId"] == wl_map["wl-legacy001"]

        preview = [*market.watchlists.delete_workspace("ws2", preview=True),
                   *market.screens.delete_workspace("ws2", preview=True)]
        assert any("My Old List" in line for line in preview)
        assert any("RSI Oversold" in line for line in preview)
        market.watchlists.delete_workspace("ws2", preview=False)
        market.screens.delete_workspace("ws2", preview=False)
        market.workspace_store.clear_workspace("ws2")
        assert market.watchlists.all("ws2") == [] and market.screens.all("ws2") == []

        chart_store.close()
        await market.watchlists.close()
        market.workspace_store.close()

    asyncio.run(scenario())


def test_chart_changes_safely_skips_historical_watchlist_and_screen_reverts(tmp_path):
    store = ChartStore(tmp_path / "chart.db")
    try:
        wl_obj = json.dumps({"id": "wl-old", "value": {"id": "wl-old", "name": "Old List"}})
        sc_obj = json.dumps({"id": "sc-old", "value": {"id": "sc-old", "name": "Old Screen"}})
        with store.transaction():
            store.write(
                "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES(?,?,?,?,?,?,?)",
                ("call-hist-1", "run-1", "ws1", "watchlist", "wl-old", None, wl_obj),
            )
            store.write(
                "INSERT INTO changes(call_id, run_id, workspace, kind, object_id, original, changed) VALUES(?,?,?,?,?,?,?)",
                ("call-hist-2", "run-1", "ws1", "screen", "sc-old", None, sc_obj),
            )
        listed = chart_changes.listed(store, ["call-hist-1", "call-hist-2"], "run-1")
        assert len(listed) == 2
        assert all(item["openTarget"]["module"] == "market" for item in listed)

        # Must safely skip without raising or touching missing app.screens
        dummy_app = SimpleNamespace(store=store)
        chart_changes.revert(dummy_app, "call-hist-1", "undo")
        chart_changes.revert(dummy_app, "call-hist-2", "undo")
    finally:
        store.close()


def test_convert_legacy_screen_preserves_custom_and_converts_builtin():
    converted = convert_legacy_screen({
        "id": "sc-1",
        "name": "Cross",
        "scope": {"kind": "market", "market": "US"},
        "timeframe": "1d",
        "conditions": [{
            "left": {"kind": "price", "field": "close"},
            "op": "crossing_up",
            "right": {"kind": "indicator", "definition": {"source": "builtin", "id": "ema"}, "params": {"period": 50}, "output": "ema"},
        }],
    })
    assert converted["mode"] == "formula"
    assert converted["formula"] == "cross_above(close, ema(close, 50))"

    draft = convert_legacy_screen({
        "id": "sc-2",
        "name": "Custom",
        "scope": {"kind": "market", "market": "US"},
        "timeframe": "1d",
        "conditions": [{
            "left": {"kind": "indicator", "definition": {"source": "user", "id": "chan.py"}, "params": {}, "output": "bi"},
            "op": "greater",
            "right": {"kind": "value", "value": 1},
        }],
    })
    assert draft["mode"] == "draft"
    assert draft["formula"] is None
    assert draft["draftNote"] and "chan.py" in draft["draftNote"]


async def _coro(val):
    return val
