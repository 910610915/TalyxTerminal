"""Explicit trading sessions for synthetic Quant fixtures."""
import pandas as pd


def clock_from_bars(frame, timezone="UTC"):
    days = pd.to_datetime(frame["openAt"], unit="ms", utc=True).dt.tz_convert(timezone).dt.strftime("%Y-%m-%d")
    groups = frame.groupby(days).agg({"openAt": "min", "closeAt": "max"})
    return {"timezone": timezone, "dayStart": "00:00", "breaks": {},
            "sessions": {day: [int(a), int(b)] for day, a, b in groups.itertuples()}}


def sample_clock(index, open_hour=9, close_hour=16):
    opens = index.as_unit("ms").asi8 + open_hour * 3_600_000
    closes = index.as_unit("ms").asi8 + close_hour * 3_600_000
    return clock_from_bars(pd.DataFrame({"openAt": opens, "closeAt": closes}))
