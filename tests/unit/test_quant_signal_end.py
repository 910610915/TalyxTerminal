"""A strategy that reads signal inputs runs to Latest close only as far as its signals go: the end resolves to the day the newest signal value
became known when that is earlier, so the prices, the library values and the tested range all stop that day; an end the user fixed stays."""
import asyncio
import hashlib

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend import library_inputs, object_data, strategy_settings
from tests.unit.test_quant_library_inputs import BTC, DAY, library
from tests.unit.test_quant_object_runs import DATA, INSTRUMENT, new_strategy, settled, setup
from tests.unit.test_quant_research_until import at, context, data, instrument

FOLLOW = '''import talyx_quant as q


class Follow(q.Strategy):
    def __init__(self):
        super().__init__()
        self.signal = q.library_param("signal", "", label="Signal")
'''


def resolved(items, now, through, *, timeframe="1d", **changes):
    return asyncio.run(object_data.resolve_until(context(at(now)), {**data(*items, timeframe=timeframe), **changes}, through=through))["until"]


@pytest.mark.parametrize("calendar_id, tag, through, expected", [
    # New York: a value known at 16:30 on Friday Mar 8 (21:30 UTC) and one known at 21:00 New York (02:00 UTC Saturday) both stop the run on Mar 8
    ("XNYS", "b", "2024-03-08T21:30", "2024-03-08"), ("XNYS", "b", "2024-03-09T02:00", "2024-03-08"),
    # Shanghai: a value known at 15:30 Beijing (07:30 UTC) is that day's
    ("XSHG", "a", "2024-03-07T07:30", "2024-03-07"),
    # a value due on Saturday (Friday's plus a day) ends the run on the last session, Friday Mar 8, not on the Saturday
    ("XNYS", "b", "2024-03-09T21:30", "2024-03-08"),
    # a signal newer than the last close leaves Latest close as it is
    ("XNYS", "b", "2024-03-14T00:30", "2024-03-13")])
def test_latest_close_stops_on_the_day_the_newest_signal_value_became_known(calendar_id, tag, through, expected):
    assert resolved([instrument(calendar_id, tag)], "2024-03-14T01:00", at(through)) == expected


def test_an_hourly_strategy_stops_on_the_signals_day_and_without_a_signal_runs_to_the_last_close():
    assert resolved([instrument("24_7", "c")], "2024-03-14T10:20", at("2024-03-10T05:00"), timeframe="1h") == "2024-03-10"
    assert resolved([instrument("24_7", "c")], "2024-03-14T10:20", None, timeframe="1h") == "2024-03-14"


def test_a_fixed_end_and_a_signal_ending_before_the_start_keep_the_range():
    # The user chose the end: it stays, later than the signal or not.
    fixed = {**data(instrument("XNYS", "b")), "until": "2024-03-13"}
    assert asyncio.run(object_data.resolve_until(context(at("2024-03-14T01:00")), fixed, through=at("2024-03-08T21:30"))) is fixed
    # A signal that ends before the start leaves Latest close: reading it then says it has no values in the period.
    assert resolved([instrument("XNYS", "b")], "2024-03-14T01:00", at("2015-06-01T21:00")) == "2024-03-13"


def test_settings_that_name_no_calendar_yet_take_the_signals_utc_day():
    # an index before its members are frozen: Latest close is the last whole UTC day, and the signal's UTC day when earlier
    index = {"index": {"instrument": instrument("XNYS", "i")}, "timeframe": "1d", "since": "2016-01-01", "until": "latest"}
    found = asyncio.run(object_data.resolve_until(context(at("2024-03-14T01:00")), index, through=at("2024-03-09T02:00")))
    assert found["until"] == "2024-03-09" and found["untilLatest"] is True


def days(*stamps):
    return [at(stamp) for stamp in stamps]


def rows(instrument, moments):
    """A library item's rows for one name: each value about its own day, known at the moment given."""
    return [(instrument, "factor", moment - moment % DAY, .1, moment, moment, "history") for moment in moments]


def ending(tmp_path, values):
    store = library(tmp_path, values)
    version = store.resolve_values("Momentum")["versionId"]
    return library_inputs.signal_end(store, [("signal", "Momentum")], {"signal": version})


def test_a_quarterly_signal_is_current_until_its_next_value_is_due(tmp_path):
    # values known Jan 2, Apr 1, Jul 1 and Oct 1, 2024: the next is due a usual interval (91 days, the median) after Oct 1
    quarterly = days("2024-01-02T00:00", "2024-04-01T00:00", "2024-07-01T00:00", "2024-10-01T00:00")
    found = ending(tmp_path, rows(BTC, quarterly))
    assert found == {"name": "Momentum v1", "at": at("2024-10-01T00:00") + 91 * DAY}
    # so on Nov 28 the run goes on to the last close, not stopping on Oct 1
    assert resolved([instrument("XNYS", "b")], "2024-11-28T01:00", found["at"]) == "2024-11-27"


def test_names_reporting_on_their_own_days_keep_the_interval_of_each_name(tmp_path):
    # two names each quarterly, a fortnight apart: the interval is each name's quarter, not the fortnight between the two names' values
    first = days("2024-01-02T00:00", "2024-04-01T00:00", "2024-07-01T00:00", "2024-10-01T00:00")
    second = days("2024-01-16T00:00", "2024-04-15T00:00", "2024-07-15T00:00", "2024-10-15T00:00")
    assert ending(tmp_path, rows(BTC, first) + rows("vi1_" + "c" * 64, second))["at"] == at("2024-10-15T00:00") + 91 * DAY


def test_a_daily_signal_stops_the_day_its_next_value_was_due(tmp_path):
    # known at 16:30 New York each weekday through Thursday Mar 7: Friday's value was due Friday 16:30, so the run ends Friday Mar 8 (the
    # gaps over the weekend are longer; the median is a day)
    daily = days("2024-02-29T21:30", "2024-03-01T21:30", "2024-03-04T21:30", "2024-03-05T21:30", "2024-03-06T21:30", "2024-03-07T21:30")
    found = ending(tmp_path, rows(BTC, daily))
    assert found["at"] == at("2024-03-08T21:30")
    assert resolved([instrument("XNYS", "b")], "2024-03-14T01:00", found["at"]) == "2024-03-08"


def test_one_value_has_no_interval_and_the_input_ends_when_it_became_known(tmp_path):
    single = days("2024-03-08T21:30")
    assert ending(tmp_path, rows(BTC, single) + rows("vi1_" + "c" * 64, single))["at"] == at("2024-03-08T21:30")
    assert resolved([instrument("XNYS", "b")], "2024-03-14T01:00", at("2024-03-08T21:30")) == "2024-03-08"


def test_tables_standing_in_for_an_input_and_the_earliest_ending_input(tmp_path):
    store = library(tmp_path, rows(BTC, [2 * DAY, 3 * DAY, 4 * DAY]))
    version = store.resolve_values("Momentum")["versionId"]
    # a table standing in for an input: each row known at its availableAt, else at the bar it is about; known on days 1 and 2, so the next
    # was due on day 3, before the library item's (day 5): the table's input decides
    table = tmp_path / "notebook.parquet"
    pd.DataFrame({"datetime": pd.to_datetime([0, 2 * DAY], unit="ms", utc=True), "instrument": [BTC, BTC], "value": [1.0, 2.0],
                  "availableAt": pd.to_datetime([DAY, None], unit="ms", utc=True)}).to_parquet(table)
    items = [("signal", "Momentum"), ("second", "Notebook values")]
    assert library_inputs.signal_end(store, items, {"signal": version, "second": version}, {"second": str(table)}) == {"name": "Notebook values", "at": 3 * DAY}
    assert library_inputs.signal_end(store, [("signal", "Momentum")], {"signal": version}) == {"name": "Momentum v1", "at": 5 * DAY}
    assert library_inputs.signal_end(store, [("signal", "Run #1")], {}, {"signal": {"path": str(table), "from": {}}}) == {"name": "Run #1", "at": 3 * DAY}
    assert library_inputs.signal_end(store, [], {}) is None


def test_a_held_out_end_keeps_an_earlier_end_of_the_data():
    settings = {"since": "2020-01-01", "until": "2023-05-31", "heldOutFrom": "2024-01-01"}
    assert strategy_settings.cut_data(settings, "run")["until"] == "2023-05-31"
    assert strategy_settings.cut_data({**settings, "until": "2024-06-30"}, "run")["until"] == "2023-12-31"
    assert strategy_settings.cut_data({**settings, "until": "2024-06-30"}, "heldout")["until"] == "2024-06-30"


SIGNAL_KNOWN = "2024-05-10T12:00"  # when the newest value of the strategy's daily signal became known: the next was due May 11, 12:00


def hourly_export(tmp_path):
    """Market's export of the hourly bars asked for: every hour closed within the requested range."""
    async def export(args):
        start, end = pd.Timestamp(args["start"]).as_unit("ns"), pd.Timestamp(args["end"]).as_unit("ns")
        times = pd.date_range(start.ceil("h"), end, freq="h").as_unit("ns")
        times = times[times + pd.Timedelta(hours=1) <= end + pd.Timedelta(milliseconds=1)]
        frame = pd.concat([pd.DataFrame({"open": 100.5, "high": 101.0, "low": 99.5, "close": 100.0, "volume": 1.5, "instrumentId": item["instrumentId"],
                                         "market": "binance", "code": "BTC/USDT:USDT", "time": times, "closeTime": times + pd.Timedelta(hours=1),
                                         "knownAt": times + pd.Timedelta(hours=1)}) for item in args["series"]], ignore_index=True)
        path = tmp_path / f"export-{len(list(tmp_path.glob('export-*')))}.parquet"
        frame.to_parquet(path, index=False)
        series = args["series"][0]["series"]
        return {"files": [{"content": f"ohlcv:{series['timeframe']}:{series['adjustment']}", "series": [item["series"]["seriesId"] for item in args["series"]],
                           "artifact": {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "bytes": path.stat().st_size}}],
                "failures": [], "gaps": []}
    return export


def strategy_run(tmp_path, monkeypatch, *, until="latest", signal=True, freeze=False, held=None):
    """A run of a strategy (reading a daily library signal whose newest value became known on May 10, 2024, or reading none), stopped before
    its environment, with what it handed Market to freeze, and a sweep's and a walk-forward's plan of the same strategy. With `freeze` the prices
    are frozen through Market's export; without, the run stops there. With `held` (a held-out start) the run is then taken as completed and
    validated on the held-out period."""
    asked = []
    if not freeze:
        async def prepare_reusing(ctx, settings, identity, directory, kept, *, report=None):
            asked.append(settings["data"])
            raise ContractError("unavailable", "stopped where the prices are frozen")
        monkeypatch.setattr(object_data, "prepare_reusing", prepare_reusing)

    async def scenario():
        ctx, records, store, runs = setup(tmp_path, hourly_export(tmp_path))

        async def environment(*args):
            raise ContractError("unavailable", "stopped before the environment")
        monkeypatch.setattr(runs, "environment", environment)
        identity = await new_strategy(store, {**DATA, "until": until})
        if signal:
            runs.library.store.commit_versions([{"name": "Momentum", "kind": "factor", "versionId": "v1", "meta": {"fields": ["factor"], "timeframe": "1d"},
                                                 "rows": [(INSTRUMENT["instrumentId"], "factor", at(f"2024-05-0{day - 1}T00:00"), .1 * day, at(f"2024-05-{day:02d}T12:00"), 0, "history")
                                                          for day in range(6, 11)],
                                                 "objectId": "o", "runId": "r", "workspaceId": "ws", "state": "stopped", "cursor": None, "checks": {}}])
            store.source_path(store.read(identity)).write_text(FOLLOW, encoding="utf-8")
            await store.update_settings(identity, {"params": {"signal": "Momentum"}})
        if held:
            await store.update_settings(identity, {"run": {"heldOutFrom": held}})
        run = await settled(runs, (await runs.start(identity))["id"])
        validation = None
        if held:
            completed = records.put("qrun", {**run, "state": "completed"})
            validation = await settled(runs, (await runs.start(identity, {"kind": "heldout", "of": completed["id"]}))["id"])
        from modules.quant.backend.object_sweeps import Sweeps
        plans = None
        if not freeze:
            plans = (await Sweeps(runs).plan(identity, {"axes": [{"name": "@costMultiple", "values": [1, 2]}]}),
                     await Sweeps(runs).plan(identity, {"axes": [{"name": "@costMultiple", "values": [1, 2]}], "pickOn": 1, "trade": 1}, "walk"))
        latest = await object_data.resolve_until(ctx, {**DATA, "until": "latest"})
        records.close()
        return run, runs.directory(run["id"]), plans, latest, validation
    run, directory, plans, latest, validation = asyncio.run(scenario())
    assert run["message"] == ("stopped before the environment" if freeze else "stopped where the prices are frozen")
    return {"run": run, "directory": directory, "asked": asked[0] if asked else None, "plans": plans, "latest": latest["until"], "validation": validation}


def test_a_backtest_of_a_signal_that_stops_ends_that_day_and_has_no_bars_or_signal_after(tmp_path, monkeypatch):
    found = strategy_run(tmp_path, monkeypatch, freeze=True)
    run, directory = found["run"], found["directory"]
    # The end resolves to the day the signal's next value was due and the run records it, with the input; the tested range ends that day.
    assert run["settings"]["data"]["until"] == "2024-05-11" and run["settings"]["data"]["untilLatest"] is True
    assert run["signalEnd"] == {"name": "Momentum v1", "day": "2024-05-11"}
    assert run["data"]["tested"]["end"] == "2024-05-11" and run["data"]["tested"]["start"] == "2024-01-01"
    # The engine is given no bar and no signal value after it, so there is no fill or equity point after it.
    closed = object_data.day_ms("2024-05-12", False) * 1_000_000  # the day's last hourly bar closes at midnight
    bars, values = pd.read_parquet(directory / "bars.parquet"), pd.read_parquet(directory / "library-values.parquet")
    assert bars["ts_event"].max() == bars["ts_init"].max() == closed
    assert values["ts_init"].max() == at(SIGNAL_KNOWN) * 1_000_000


def test_sweeps_and_walk_forward_windows_stop_on_the_signals_day(tmp_path, monkeypatch):
    found = strategy_run(tmp_path, monkeypatch)
    sweep, walk = found["plans"]
    assert found["asked"]["until"] == sweep["settings"]["data"]["until"] == walk["settings"]["data"]["until"] == "2024-05-11"
    assert sweep["signalEnd"] == walk["signalEnd"] == {"name": "Momentum v1", "day": "2024-05-11"}
    assert max(end for _, _, end in walk["walk"]["spans"]) <= object_data.day_ms("2024-05-11", True)


def test_a_held_out_validation_with_nothing_left_after_the_signal_ends_fails_naming_the_signal_and_both_days(tmp_path, monkeypatch):
    found = strategy_run(tmp_path, monkeypatch, freeze=True, held="2024-06-01")
    # the run validated stopped on May 11 where the signal went stale, before the held-out period: no empty result, an error with both days
    assert found["run"]["settings"]["data"]["until"] == "2024-05-11"
    validation = found["validation"]
    assert validation["state"] == "failed" and validation["runKind"] == "heldout"
    assert validation["message"] == ("The signal Momentum v1 stops updating on May 11, 2024, so the run ends that day; the held-out period starts Jun 1, 2024, "
                                     "leaving nothing in it to validate.")


def test_a_held_out_validation_with_no_data_in_the_held_out_period_fails_naming_both_days(tmp_path, monkeypatch):
    # no signal, Latest close: a held-out period starting after the last close has nothing to validate: an error, not empty columns
    found = strategy_run(tmp_path, monkeypatch, signal=False, freeze=True, held="2030-01-01")
    validation = found["validation"]
    assert validation["state"] == "failed" and validation["runKind"] == "heldout"
    assert validation["message"].startswith("The data end ") and validation["message"].endswith(
        ", before the held-out period starts Jan 1, 2030: there is nothing in it to validate.")


def test_a_fixed_end_after_the_signal_is_kept(tmp_path, monkeypatch):
    found = strategy_run(tmp_path, monkeypatch, until="2024-06-30")
    assert found["asked"]["until"] == found["run"]["settings"]["data"]["until"] == found["plans"][0]["settings"]["data"]["until"] == "2024-06-30"


def test_a_strategy_without_signal_inputs_runs_to_the_last_close(tmp_path, monkeypatch):
    found = strategy_run(tmp_path, monkeypatch, signal=False)
    assert found["asked"]["until"] == found["plans"][0]["settings"]["data"]["until"] == found["latest"] > "2024-05-10"
