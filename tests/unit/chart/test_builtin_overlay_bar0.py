"""Issue #11-1 regression: Supertrend bar_index == 0 masking and audit of all overlay=True built-ins."""
from __future__ import annotations

import asyncio
import math
from pathlib import Path

from modules.chart.backend.pine.engine import Definition, PineEngine
from modules.chart.backend.pine.indicators import BUILTIN, digest_of
from tests.unit.chart.test_pine_engine import SYMINFO, Collector, columns, run

START_MS = 1_767_225_600_000
STEP_MS = 3_600_000


def high_price_bars(count: int = 80, base: float = 4500.0) -> list[dict]:
    """Synthetic OHLCV bars in the 4000-5000 price range."""
    rows: list[dict] = []
    price = base
    for index in range(count):
        ts = START_MS + index * STEP_MS
        drift = math.sin(index * 0.25) * 35.0 + math.cos(index * 0.13) * 20.0
        open_px = price
        close_px = max(4050.0, min(4950.0, open_px + drift))
        high_px = max(open_px, close_px) + 18.0 + (index % 5) * 4.0
        low_px = min(open_px, close_px) - 18.0 - (index % 4) * 4.0
        rows.append({
            "time": ts,
            "closeTime": ts + STEP_MS,
            "open": round(open_px, 2),
            "high": round(high_px, 2),
            "low": round(low_px, 2),
            "close": round(close_px, 2),
            "volume": 1000.0 + (index % 9) * 120.0,
        })
        price = close_px
    return rows


def _overlay_builtins() -> list[Path]:
    found: list[Path] = []
    for path in sorted(BUILTIN.glob("*.py")):
        source = path.read_text(encoding="utf-8")
        if "overlay=True" in source and "scale.none" not in source:
            found.append(path)
    return found


def test_supertrend_bar0_is_na_on_all_plots_including_hidden(tmp_path):
    """Supertrend must output None (na) at bar_index == 0 on all 3 trend plots (including hidden main plot)."""
    async def main():
        engine = PineEngine(tmp_path / "logs")
        rows = high_price_bars(60)
        engine.set_series("high", {**SYMINFO, "period": "60"}, columns(rows), None)
        path = BUILTIN / "supertrend.py"
        definition = Definition(digest=digest_of([path], BUILTIN), path=path)
        collector = Collector()
        try:
            await engine.attach("high", definition, {}, collector)
            await collector.wait(1)
            msg = collector.items[0]
            assert msg["op"] == "replace", msg
            values = msg["values"]
            for plot_key in ("supertrend", "Up Trend", "Down Trend"):
                assert plot_key in values, f"missing expected plot {plot_key!r}: {list(values)}"
                assert values[plot_key][0] is None, f"{plot_key}[0] must be na (None), got {values[plot_key][0]!r}"
            # Verify later bars produce real price-scale values (not all na and never 0.0).
            non_null = [v for v in values["supertrend"][1:] if v is not None]
            assert non_null, "supertrend produced no non-na values after bar 0"
            assert all(3500.0 <= v <= 5500.0 for v in non_null), non_null[:10]
        finally:
            await engine.close()
    run(main())


def test_all_overlay_builtins_never_emit_zero_at_bar0(tmp_path):
    """Audit every overlay=True built-in (excluding scale.none volume) on a 4000-5000 price series."""
    async def main():
        engine = PineEngine(tmp_path / "logs")
        rows = high_price_bars(80)
        # Provide synthetic lower-timeframe bars for overlay builtins that call request.security_lower_tf.
        sub_rows = high_price_bars(80)
        engine.supply = lambda symbol, timeframe, start: (
            asyncio.get_running_loop().call_soon(engine.set_secondary, (symbol, timeframe), columns(sub_rows), None)
            or (lambda: None)
        )
        engine.set_series("high", {**SYMINFO, "period": "60"}, columns(rows), None)
        overlay_paths = _overlay_builtins()
        assert len(overlay_paths) >= 10
        try:
            for path in overlay_paths:
                definition = Definition(digest=digest_of([path], BUILTIN), path=path)
                collector = Collector()
                instance = await engine.attach("high", definition, {}, collector)
                await collector.wait(1)
                msg = collector.items[0]
                assert msg["op"] == "replace", f"{path.stem} failed: {msg}"
                for plot_key, series_values in msg["values"].items():
                    if not series_values:
                        continue
                    v0 = series_values[0]
                    assert v0 is None or v0 != 0.0, (
                        f"{path.stem}: plot {plot_key!r} emitted 0.0 at bar_index == 0 on 4000-5000 price series"
                    )
                engine.detach(instance, collector)
        finally:
            await engine.close()
    run(main())
