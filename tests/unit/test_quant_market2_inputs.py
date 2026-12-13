"""Direct Market 2.0 boundary rules: adjustment, export identity, clocks and exact native values."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import data_freeze, strategy_inputs
from modules.quant.backend import market_capture as C
from modules.quant.backend import market_inputs as M
from modules.quant.backend import research_data as R
from modules.quant.backend.freeze_store import DataFreezeStore
from modules.quant.backend.materials import ExportFiles, read_selection, run_task
from modules.quant.native.signal_engine.panel import SignalPanel
from tests.unit.quant_runtime_fakes import adapt
from vocabulary.instruments import MarketInstrument


def stock(symbol="AAPL", tag="a"):
    return MarketInstrument(
        identityVersion=2,
        instrumentId="vi2_" + tag * 32,
        venueId="US",
        symbol=symbol,
        displaySymbol=symbol,
        marketType="spot",
        assetClass="equity",
        securityType="common_stock",
        calendarId="XNYS",
        currency="USD",
        adjustmentEligible=True,
    ).to_dict()


def long_file(path, instruments, closes, *, times=None, closed=None, known=None):
    count = len(instruments)
    times = times or [1704171600000000000] * count  # local midnight Jan 2, 2024
    closed = closed or [1704229200000000000] * count  # 21:00 UTC
    known = known or [value + 900_000_000_000 for value in closed]
    values = {
        "instrumentId": [item["instrumentId"] for item in instruments],
        "time": pa.array(times, type=pa.timestamp("ns", tz="UTC")),
        "closeTime": pa.array(closed, type=pa.timestamp("ns", tz="UTC")),
        "knownAt": pa.array(known, type=pa.timestamp("ns", tz="UTC")),
        **{field: pa.array(closes, type=pa.float64()) for field in M.FIELDS[:4]},
        "volume": pa.array([100.0] * count),
    }
    pq.write_table(pa.table(values), path)
    return path


def handed(path):
    """The FileRef Market's export hands over for ``path``."""
    import hashlib

    data = Path(path).read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def kept(ctx):
    """The handed-over files Quant still keeps a copy of."""
    return sorted(item.name for item in ctx.files.iterdir() if "." not in item.name)


def selection(instrument, path, *, adjusted=True):
    return {
        "instrument": instrument,
        "series": M.price_series(instrument, "1d", adjusted),
        "files": [{"path": str(path)}],
        "version": 7,
        "source": {"sourceId": "fixture", "name": "Fixture"},
        "coverage": {"exportedRows": 1, "exportedRange": {"start": 1704171600000, "end": 1704171600000}, "missingBars": 0},
    }


@pytest.mark.parametrize(
    "raw,factor_row,adjusted,change",
    [
        ([100.0, 98.0], {"exDate": "2024-01-03", "splitFactor": "1.0", "dividendFactor": "0.98", "knownAt": "2024-01-03T05:00:00Z"}, [98.0, 98.0], -0.02),
        ([100.0, 50.0], {"exDate": "2024-01-03", "splitFactor": "2.0", "dividendFactor": "1.0", "knownAt": "2024-01-03T05:00:00Z"}, [50.0, 50.0], -0.5),
    ],
)
def test_explicit_adjustment_and_research_freeze_keep_raw_economics(raw, factor_row, adjusted, change):
    instrument = {**stock(), "column": "AAPL", "timezone": "America/New_York", "dayStart": "00:00"}
    assert M.price_series(instrument, "1d", False)["adjustment"] == "raw"
    assert M.price_series(instrument, "1d", True)["adjustment"] == "split_dividend"
    clock = {
        "timezone": "America/New_York",
        "dayStart": "00:00",
        "sessions": {
            "2024-01-02": [int(pd.Timestamp("2024-01-02T14:30:00Z").value // M.MS), int(pd.Timestamp("2024-01-02T21:00:00Z").value // M.MS)],
            "2024-01-03": [int(pd.Timestamp("2024-01-03T14:30:00Z").value // M.MS), int(pd.Timestamp("2024-01-03T21:00:00Z").value // M.MS)],
        },
        "breaks": {},
    }
    day = 86_400_000_000_000
    raw_df = pd.DataFrame({
        "time": [1704171600000000000, 1704171600000000000 + day],
        "closeTime": [1704229200000000000, 1704229200000000000 + day],
        **{f: raw for f in ("open", "high", "low", "close")},
        "volume": [100.0, 100.0],
    })
    frame = data_freeze._frame(raw_df, instrument, "1d", clock)
    data_freeze._apply_factors(frame, [factor_row])
    info = {"timeframe": "1d", "annualization": 252, "instruments": [instrument], "calendars": {"XNYS": clock}}
    panel = SignalPanel.from_bars(frame, info, adjustment="split_dividend")
    # SignalPanel keeps raw closes in fields and applies causal mp/mv scaling dynamically in formula/economic_prices.
    assert panel.fields["raw_close"][:, 0].tolist() == pytest.approx(raw)
    assert (panel.fields["raw_close"][:, 0] * (panel.fields["mp"][:, 0] / panel.fields["mp"][-1, 0])).tolist() == pytest.approx(adjusted)
    assert panel.formula("($close / Ref($close, 1)) - 1")[1, 0] == pytest.approx(0.0)
    close_e, _, cash_e, _ = panel.economic_prices()
    assert (close_e[1, 0] + cash_e[1, 0]) / close_e[0, 0] - 1.0 == pytest.approx(0.0)
    assert pd.Series(panel.fields["raw_close"][:, 0]).pct_change().iloc[1] == pytest.approx(change)


def test_names_read_from_one_export_file_open_it_once_and_each_gets_its_own_rows(tmp_path):
    """Market writes one instrument per row group; many names read through one ExportFiles get exactly their rows (N-06)."""
    a, b, c = stock(), stock("MSFT", "b"), stock("NVDA", "c")
    path = tmp_path / "long.parquet"
    for name, instruments, closes in (("a", [a, a], [10.0, 11.0]), ("b", [b], [20.0]), ("mixed", [c, a], [30.0, 12.0])):
        long_file(tmp_path / f"{name}.parquet", instruments, closes)
    tables = [pq.read_table(tmp_path / f"{name}.parquet") for name in ("a", "b", "mixed")]
    with pq.ParquetWriter(path, tables[0].schema) as writer:
        for table in tables:
            writer.write_table(table, row_group_size=table.num_rows)
    with ExportFiles() as files:
        assert read_selection(selection(a, path), files).close.tolist() == [10.0, 11.0, 12.0]
        assert read_selection(selection(b, path), files).close.tolist() == [20.0]
        assert read_selection(selection(c, path), files).close.tolist() == [30.0]
        assert len(files.opened) == 1
        assert read_selection(selection(stock("AMD", "d"), path), files).empty
    assert files.opened == {}


def test_long_export_is_split_by_identity_not_file_or_request_order(tmp_path):
    a, b = stock(), stock("MSFT", "b")
    path = tmp_path / "long.parquet"
    long_file(path, [b, a], [20.0, 10.0])
    assert read_selection(selection(a, path)).close.tolist() == [10.0]
    assert read_selection(selection(b, path)).close.tolist() == [20.0]
    inventory = C.file_inventory([{"path": str(path), "content": "ohlcv:1d:split_dividend"}])
    assert inventory[("ohlcv:1d:split_dividend", a["instrumentId"])]["start"] == 1704171600000


def test_ns_boundary_and_native_event_availability_are_distinct():
    instrument = {**stock(), "column": "AAPL"}
    close = 1704229200000
    terms = {
        "instrumentId": instrument["instrumentId"],
        "priceIncrement": "0.01",
        "stock": {
            "acquiredAt": "2024-01-01T00:00:00Z",
            "commission": {},
            "sessions": [{
                "sessionDate": "2024-01-02",
                "lower": None,
                "upper": None,
                "priceIncrement": "0.01",
                "priceMap": {"scale": "1", "offset": "0", "maxError": "0"},
                "openAt": "2024-01-02T14:30:00Z",
                "closeAt": M.timestamp(close),
                "adjustedOHLC": ["98"] * 4,
            }],
            "corporateActions": [{"effectiveTime": "2024-01-01", "publishedAt": "2024-01-01T00:00:00Z"}],
        },
    }
    converted = M.stock_times(terms)
    assert converted["stock"]["acquiredAt"] == 1704067200000
    assert converted["stock"]["sessions"][0]["closeAt"] == close
    assert converted["stock"]["corporateActions"][0]["effectiveTime"] == 1704067200000
    assert converted["stock"]["corporateActions"][0]["publishedAt"] == 1704067200000
    assert terms["stock"]["acquiredAt"] == "2024-01-01T00:00:00Z"

    clock = {
        "timezone": "America/New_York",
        "dayStart": "00:00",
        "sessions": {"2024-01-02": [int(pd.Timestamp("2024-01-02T14:30:00Z").value // M.MS), close]},
        "breaks": {},
    }
    raw_df = pd.DataFrame({
        "time": [1704171600000000000],
        "closeTime": [close * M.MS],
        "knownAt": [(close + 900_000) * M.MS],
        **{f: [98.0] for f in ("open", "high", "low", "close")},
        "volume": [100.0],
    })
    bars = data_freeze._frame(raw_df, instrument, "1d", clock)
    assert bars["closeAt"].tolist() == [close]
    assert bars["knownAt"].tolist() == [close + 900_000]
    assert R.labels_of(pd.Series([1704171600000]), "1d", "America/New_York").tolist() == [1704153600000]
    local = pd.Timestamp("2026-11-09T16:00:00Z")
    assert R.labels_of(pd.Series([local.value // M.MS]), "1d", "Asia/Shanghai").tolist() == [
        pd.Timestamp("2026-11-10T00:00:00Z").value // M.MS
    ]


def test_native_decimal_text_is_fixed():
    frame = pd.DataFrame({"open": [1e-8, -1e-8, 1.23, 0.0]})
    strings = M.decimal_columns(frame, ("open",)).open.tolist()
    assert strings == ["0.00000001", "-0.00000001", "1.23000000", "0.00000000"]


def test_reused_symbol_is_two_research_columns_and_native_identities(tmp_path):
    a, b = stock("XYZ", "a"), stock("XYZ", "b")
    columns = R.column_names([a, b])
    assert len(set(columns)) == 2
    open_ms = int(pd.Timestamp("2024-01-02T14:30:00Z").value // M.MS)
    close_ms = int(pd.Timestamp("2024-01-02T21:00:00Z").value // M.MS)
    label_ms = int(pd.Timestamp("2024-01-02T00:00:00Z").value // M.MS)
    bars = pd.DataFrame({
        "time": [open_ms, open_ms],
        "openAt": [open_ms, open_ms],
        "closeAt": [close_ms, close_ms],
        "knownAt": [close_ms, close_ms],
        "sessionDate": ["2024-01-02", "2024-01-02"],
        "label": [label_ms, label_ms],
        "instrumentId": [a["instrumentId"], b["instrumentId"]],
        "column": columns,
        **{f: [100.0, 200.0] for f in ("open", "high", "low", "close")},
        "volume": [100.0, 200.0],
        "turnover": [10000.0, 40000.0],
        "mp": [1.0, 1.0],
        "mv": [1.0, 1.0],
    })
    info = {
        "annualization": 252,
        "dailyAnnualization": 252,
        "barAnnualization": 252,
        "instruments": [
            {**inst, "column": col, "timezone": "America/New_York", "dayStart": "00:00"}
            for inst, col in zip((a, b), columns, strict=True)
        ],
        "calendars": {"XNYS": {"timezone": "America/New_York", "dayStart": "00:00", "sessions": {"2024-01-02": [open_ms, close_ms]}, "breaks": {}}},
    }
    store = DataFreezeStore(tmp_path)
    try:
        fid = store.write_freeze(
            fingerprint_payload={"reused": True}, timeframe="1d", start_date="2024-01-02", end_date="2024-01-02",
            bars=bars, info=info,
        )["freezeId"]
        md, _, _ = strategy_inputs.load_market_data_from_freeze(store, fid, {})
        assert len({sp.symbol for sp in md.specs}) == 2
        assert len({sp.instrument_id for sp in md.specs}) == 2
    finally:
        store.close()


def test_task_progress_and_failure_preserve_market_words():
    heard, cancelled = [], []

    async def call(*args):
        return {"taskId": "t"}

    async def get(args):
        return {
            "state": "failed",
            "progress": {
                "done": 0, "total": 1, "waitingFor": "Yahoo",
                "waitingUntil": "1704067200000000000", "message": "rate limit",
            },
            "result": None,
            "error": {"code": "source_denied", "message": "original source text", "details": {"status": 451}},
        }

    async def cancel(args):
        cancelled.append(args)

    ctx = adapt(SimpleNamespace(actions=SimpleNamespace(call=call), platform=SimpleNamespace(tasks=SimpleNamespace(get=get, cancel=cancel))))
    with pytest.raises(ContractError) as error:
        asyncio.run(run_task(ctx, "market.fetch", {}, heard.append))
    assert (error.value.code, error.value.message, error.value.details) == ("source_denied", "original source text", {"status": 451})
    assert heard[0]["waitingFor"] == "Yahoo" and heard[0]["waitingUntil"] == "1704067200000000000"


def test_task_cancellation_reaches_market_even_during_submission():
    cancelled = []

    async def run():
        entered = asyncio.Event()

        async def call(*args):
            entered.set()
            await asyncio.sleep(0.01)
            return {"taskId": "t"}

        async def cancel(args):
            cancelled.append(args)

        ctx = adapt(SimpleNamespace(actions=SimpleNamespace(call=call), platform=SimpleNamespace(tasks=SimpleNamespace(cancel=cancel))))
        task = asyncio.create_task(run_task(ctx, "market.fetch", {}))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert cancelled == [{"taskId": "t"}]


@pytest.mark.parametrize("allow_empty", [False, True])
def test_export_failure_is_fatal_for_a_list_and_retained_for_index_exclusion(tmp_path, monkeypatch, allow_empty):
    a, b = stock(), stock("MSFT", "b")
    path = tmp_path / "export.parquet"
    long_file(path, [a], [10.0])
    problem = {"code": "source_denied", "message": "source says unavailable", "retryable": False}
    requests = []
    reference = handed(path)

    async def fetch(*args):
        return []

    async def revisions(ctx, selections, until):
        return {item["series"]["seriesId"]: {"revision": 3, "source": {"sourceId": "fixture"}} for item in selections}

    async def task(ctx, name, args, progress):
        requests.append(args)
        return {
            "files": [{
                "content": "ohlcv:1d:split_dividend",
                "artifact": reference,
                "series": [item["series"]["seriesId"] for item in args["series"] if item["instrumentId"] != b["instrumentId"]],
            }],
            "gaps": [],
            "failures": [{"instrumentId": b["instrumentId"], "problem": problem}],
        }

    ctx = adapt(SimpleNamespace(), tmp_path / "quant")
    monkeypatch.setattr(C, "fetch", fetch)
    monkeypatch.setattr(M, "revisions", revisions)
    monkeypatch.setattr(C, "run_task", task)
    request = {
        "selections": [{"instrument": item, "series": M.price_series(item, "1d", True)} for item in (a, b)],
        "since": 0, "until": 1705000000000, "allowEmpty": allow_empty,
    }
    if allow_empty:
        result = asyncio.run(C.capture(ctx, request, "run"))
        failed = result["manifest"]["selections"][1]
        assert failed["problem"] == problem and failed["coverage"]["exportedRows"] == 0
        assert read_selection(result["manifest"]["selections"][0]).close.tolist() == [10.0]
        assert kept(ctx) == [reference["sha256"]]     # Quant's own copy while the run holds it
        asyncio.run(C.release(ctx, result["references"], "run"))
    else:
        with pytest.raises(ContractError) as error:
            asyncio.run(C.capture(ctx, request, "run"))
        assert error.value.code == problem["code"] and error.value.message == problem["message"]
        assert error.value.details == {"instrumentId": b["instrumentId"], "displaySymbol": "MSFT", "problem": problem}
    assert kept(ctx) == []                             # let go once the run is done or failed
    assert requests[0]["fill"] == "none"


def test_revision_change_reexports_and_releases_the_superseded_artifact(tmp_path, monkeypatch):
    instrument, path = stock(), tmp_path / "export.parquet"
    long_file(path, [instrument], [50.0])
    reads, exports = [], []
    references = [handed(path), handed(long_file(tmp_path / "second.parquet", [instrument], [51.0]))]

    async def revisions(ctx, selections, until):
        reads.append(None)
        return {item["series"]["seriesId"]: {"revision": 1 if len(reads) == 1 else 2, "source": {"sourceId": "fixture"}} for item in selections}

    async def task(ctx, name, args, progress):
        exports.append(None)
        return {
            "files": [{
                "content": "market-chosen-label",
                "artifact": references[len(exports) - 1],
                "series": [item["series"]["seriesId"] for item in args["series"]],
            }],
            "gaps": [],
            "failures": [],
        }

    monkeypatch.setattr(M, "revisions", revisions)
    monkeypatch.setattr(C, "run_task", task)
    ctx = adapt(SimpleNamespace(), tmp_path / "quant")
    result = asyncio.run(C.capture(ctx, {
        "selections": [{"instrument": instrument, "series": M.price_series(instrument, "1d", True)}],
        "since": 0, "until": 1705000000000, "fill": "none",
    }, "run"))
    assert len(exports) == 2 and kept(ctx) == [references[1]["sha256"]]   # the superseded export was let go
    assert result["manifest"]["selections"][0]["version"] == 2
    assert read_selection(result["manifest"]["selections"][0]).close.tolist() == [51.0]
    assert result["references"][0]["sha256"] == references[1]["sha256"]
    asyncio.run(C.release(ctx, result["references"], "run"))
    assert kept(ctx) == []


def test_cancellation_during_keeping_a_file_still_lets_it_go(tmp_path):
    from modules.quant.backend.materials import acquire, release

    reference = handed(long_file(tmp_path / "export.parquet", [stock()], [10.0]))
    held = []

    async def run():
        ctx = adapt(SimpleNamespace(), tmp_path / "quant")
        entered = asyncio.Event()
        keep = ctx.keep

        async def slow_keep(value, owner):
            kept_now = await keep(value, owner)
            entered.set()
            await asyncio.sleep(0.01)
            return kept_now

        ctx.keep = slow_keep

        async def capture():
            try:
                await acquire(ctx, reference, "run", held)
            finally:
                await release(ctx, held, "run")

        task = asyncio.create_task(capture())
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return ctx

    ctx = asyncio.run(run())
    assert kept(ctx) == []
