"""`until: "latest"` / open-ended data settings resolve cleanly via `resolve_until_intent` and `FreezeService`."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from modules.market.backend import calendars
from modules.quant.backend.data_freeze import DataFreezeStore, FreezeService
from modules.quant.backend.run_store import resolve_until_intent
from tests.unit.test_quant_freeze_repair import LocalMarket

BACKEND = Path(__file__).resolve().parents[2] / "modules" / "quant" / "backend"


@pytest.mark.parametrize(
    "cfg,coverage_end,expected",
    [
        ({"start": "2016-01-01", "until": "latest"}, "2026-11-18", (True, "2026-11-18")),
        ({"start": "2016-01-01", "end": "latest"}, "2026-11-19", (True, "2026-11-19")),
        ({"start": "2016-01-01"}, "2026-11-19", (True, "2026-11-19")),
        ({"start": "2016-01-01", "end": None}, "2026-11-19", (True, "2026-11-19")),
        ({"start": "2016-01-01", "until": "2024-02-01"}, "2026-11-19", (False, "2024-02-01")),
        ({"start": "2016-01-01", "end": "2026-12-31"}, "2026-11-18", (False, "2026-11-18")),
        ({"start": "2016-01-01", "end": "2024-02-01"}, None, (False, "2024-02-01")),
    ],
)
def test_resolve_until_intent_separates_latest_from_fixed_end(cfg, coverage_end, expected):
    copy = dict(cfg)
    assert resolve_until_intent(cfg, traded_coverage_end=coverage_end) == expected
    assert cfg == copy  # input dict is never mutated


def test_open_ended_freeze_follows_latest_coverage_for_each_calendar(tmp_path):
    async def scenario():
        ctx = LocalMarket(tmp_path / "market")
        store = DataFreezeStore(tmp_path / "freeze")
        try:
            service = FreezeService(ctx, store, None)
            cn = ctx.listing(1, symbol="600519.SH", venueId="CN", calendarId="XSHG", currency="CNY")
            us = ctx.listing(2, symbol="AAPL", venueId="US", calendarId="XNYS", currency="USD")
            coin = ctx.spot("binance", symbol="BTC/USDT")
            cn_days = np.array(["2024-03-12", "2024-03-13"], dtype="datetime64[D]")
            us_days = np.array(["2024-03-12"], dtype="datetime64[D]")
            ctx.seed(cn, calendars.local_midnight("XSHG", cn_days), "1d", price=100)
            ctx.seed(us, calendars.local_midnight("XNYS", us_days), "1d", price=150)
            coin_times = pd.date_range("2024-03-13T00:00Z", periods=25, freq="h", tz="UTC").as_unit("ns").asi8
            ctx.seed(coin, coin_times, "1h", price=60_000)

            # Mixed CN (through 03-13) + US (through 03-12): open-ended freeze records latest actual end 03-13.
            mixed = await service.freeze_bars(symbols=[cn.instrumentId, us.instrumentId], start="2024-03-12", end=None, export=False)
            assert mixed["coverage"]["end"] == "2024-03-13"
            assert resolve_until_intent({"start": "2024-03-12", "until": "latest"}, traded_coverage_end=mixed["coverage"]["end"]) == (True, "2024-03-13")

            # US alone has coverage only through 03-12.
            us_only = await service.freeze_bars(symbols=[us.instrumentId], start="2024-03-12", end=None, export=False)
            assert us_only["coverage"]["end"] == "2024-03-12"

            # Fixed end stays fixed even when later bars exist.
            fixed = await service.freeze_bars(symbols=[cn.instrumentId], start="2024-03-12", end="2024-03-12", export=False)
            assert fixed["coverage"]["end"] == "2024-03-12"

            # Hourly 24/7 open-ended freeze captures bars across midnight into 2024-03-14.
            hourly = await service.freeze_bars(symbols=[coin.instrumentId], timeframe="1h", start="2024-03-13", end=None, export=False)
            assert hourly["coverage"]["end"] == "2024-03-14"
        finally:
            store.close()
            await ctx.market.close()

    asyncio.run(scenario())


def reads_of_until():
    """Every place in the backend that reads `until` out of data/settings dicts."""
    found = []
    for path in sorted(BACKEND.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        owners = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for inner in ast.walk(node):
                    owners[id(inner)] = node
        for node in ast.walk(tree):
            receiver = None
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and node.slice.value == "until" and isinstance(node.ctx, ast.Load):
                receiver = node.value
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args \
                    and isinstance(node.args[0], ast.Constant) and node.args[0].value == "until":
                receiver = node.func.value
            if receiver is None:
                continue
            text = ast.unparse(receiver)
            if not ("data" in text or "settings" in text):
                continue
            function = owners.get(id(node))
            found.append((path.name, node.lineno, text, function))
    return found


EXEMPT = {
    ("public_settings.py", "settings"): "renders latest as an omitted end in public settings",
    ("object_history.py", "data_label"): "labels a run's recorded settings, already resolved",
    ("run_materials.py", "read"): "reads a run's recorded data, already resolved",
    ("run_store.py", "resolve_until_intent"): "canonical resolver of until='latest' vs fixed end",
}


def test_every_place_that_reads_a_data_settings_until_handles_latest_consistently():
    unresolved = []
    for name, line, text, function in reads_of_until():
        body = ast.unparse(function) if function is not None else ""
        if (name, getattr(function, "name", None)) in EXEMPT:
            continue
        if not any(word in body for word in ("resolve_until_intent", "freeze_bars", '"latest"', "'latest'")) and "resolved" not in text:
            unresolved.append(f"{name}:{line} {text}['until']")
    assert not unresolved, "reads of data/settings 'until' that do not resolve 'latest':\n" + "\n".join(unresolved)
