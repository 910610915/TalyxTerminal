"""Column naming and UTC trading-day labels shared by frozen Market inputs."""
from __future__ import annotations

from collections import Counter

import pandas as pd


def column_names(instruments):
    """Readable labels; distinct identities never share a research column."""
    counts = Counter(item["displaySymbol"] for item in instruments)
    base = [
        item["displaySymbol"] if counts[item["displaySymbol"]] == 1
        else f"{item['displaySymbol']}@{item['venueId']}"
        for item in instruments
    ]
    repeated = {
        name: sorted(item["instrumentId"] for item, label in zip(instruments, base, strict=True) if label == name)
        for name, count in Counter(base).items()
        if count > 1
    }
    return [
        label if label not in repeated else f"{label} [{repeated[label].index(item['instrumentId']) + 1}]"
        for item, label in zip(instruments, base, strict=True)
    ]


def labels_of(times, timeframe, zone, day_start=None):
    if timeframe.endswith("d"):
        if day_start and day_start not in ("00:00", "00:00:00"):
            from datetime import UTC, datetime

            from vocabulary.trading_day import trading_day

            days = [trading_day(int(val), zone, day_start, unit="ms") for val in times]
            return pd.Series(
                [int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000) for d in days],
                index=times.index,
                dtype="int64",
            )
        dates = pd.to_datetime(times, unit="ms", utc=True).dt.tz_convert(zone).dt.normalize()
        return dates.dt.tz_localize(None).dt.tz_localize("UTC").dt.as_unit("ms").astype("int64")
    return times.astype("int64")
