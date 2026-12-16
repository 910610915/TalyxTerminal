"""A daily date is the venue's session date; timestamp windows and UTC research labels remain explicit."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.market.backend.public_actions import PublicActions
from modules.quant.backend import market_capture
from modules.quant.backend import research_calendar as C
from modules.quant.backend.research_data import labels_of


def stamp_ns(text: str) -> int:
    return int(pd.Timestamp(text).as_unit("ns").value)


def day_ms(text: str, end: bool) -> int:
    base = int(pd.Timestamp(text, tz="UTC").as_unit("ns").value // 1_000_000)
    return base + 86_399_999 if end else base


def context():
    async def call(name, args):
        assert name == "market.calendar.sessions"
        return await PublicActions.sessions(None, args)

    return SimpleNamespace(call=call)


def test_shanghai_two_selected_dates_are_the_two_frozen_calendar_dates():
    clock = asyncio.run(C.trading_sessions(context(), "XSHG", "2024-01-02", "2024-01-03"))
    lower, upper = C.window_ns(clock, "2024-01-02", "2024-01-03")
    assert (lower, upper) == (stamp_ns("2024-01-01T16:00:00Z"), stamp_ns("2024-01-03T16:00:00Z"))
    days = pd.Series(["2024-01-02", "2024-01-03"])
    opened, closed = C.daily_times(days, clock, "cn")
    assert labels_of(opened, "1d", clock["timezone"], clock["dayStart"]).tolist() == [
        day_ms("2024-01-02", False),
        day_ms("2024-01-03", False),
    ]
    assert [
        pd.Timestamp(ms_val, unit="ms", tz="UTC").tz_convert(clock["timezone"]).strftime("%Y-%m-%d %H:%M")
        for ms_val in closed
    ] == ["2024-01-02 15:00", "2024-01-03 15:00"]


@pytest.mark.parametrize("since,until,start,stop,hours", [
    ("2024-03-08", "2024-03-11", "2024-03-08T05:00:00Z", "2024-03-12T04:00:00Z", 95),
    ("2024-11-01", "2024-11-04", "2024-11-01T04:00:00Z", "2024-11-05T05:00:00Z", 97),
])
def test_us_day_window_converts_each_endpoint_across_dst(since, until, start, stop, hours):
    clock = asyncio.run(C.trading_sessions(context(), "XNYS", since, until))
    lower, upper = C.window_ns(clock, since, until)
    assert (lower, upper) == (stamp_ns(start), stamp_ns(stop))
    assert (upper - lower) == hours * 3_600_000_000_000
    days = pd.Series(sorted(clock["sessions"]))
    opened, _ = C.daily_times(days, clock, "us")
    assert labels_of(opened, "1d", clock["timezone"], clock["dayStart"]).tolist() == [
        day_ms(since, False),
        day_ms(until, False),
    ]


def test_intraday_windows_keep_the_callers_actual_instants():
    clock = {"timezone": "Asia/Shanghai", "dayStart": "00:00", "sessions": {}}
    start_iso, end_iso = "2024-01-02T01:30:00Z", "2024-01-02T07:00:00Z"
    assert C.window_ns(clock, start_iso, end_iso) == (stamp_ns(start_iso), stamp_ns(end_iso) + 1)
    with pytest.raises(ContractError) as naive:
        C.window_ns(clock, "2024-01-02 09:30:00", end_iso)
    assert naive.value.code == "invalid_input"


def test_capture_groups_markets_by_actual_window_and_retains_requested_order(monkeypatch):
    instruments = [{"instrumentId": "cn", "calendarId": "XSHG"}, {"instrumentId": "us", "calendarId": "XNYS"}]
    selections = [{"instrument": item, "series": {"seriesId": item["instrumentId"] + ":daily"}} for item in instruments]
    since, until = day_ms("2024-01-02", False), day_ms("2024-01-03", True)
    ctx = context()
    windows = {}
    for item in instruments:
        clock = asyncio.run(C.trading_sessions(ctx, item["calendarId"], "2024-01-02", "2024-01-03"))
        lo, hi = C.window_ns(clock, "2024-01-02", "2024-01-03")
        windows[item["instrumentId"]] = (lo // 1_000_000, hi // 1_000_000 - 1)
    calls = []

    async def capture(ctx, request, owner):
        calls.append((request["selections"][0]["instrument"]["instrumentId"], request["since"], request["until"]))
        return {"references": [], "manifest": {"selections": request["selections"], "gaps": [], "failures": []}}

    monkeypatch.setattr(market_capture, "capture_window", capture)
    found = asyncio.run(market_capture.capture(None, {"selections": selections, "since": since, "until": until, "windows": windows}, "test"))
    assert calls == [(item["instrumentId"], *windows[item["instrumentId"]]) for item in instruments]
    assert calls[0][1:] != calls[1][1:] and found["manifest"]["selections"] == selections
    assert found["manifest"]["requestedRange"] == {"since": since, "until": until}
