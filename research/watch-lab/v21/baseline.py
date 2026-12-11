"""Actual TALYX V1 accept/condition/cooldown; no live poll, no real notifications."""

import asyncio, sys
from types import SimpleNamespace as NS
from inputs_local import (
    ROOT,
    LAB,
    NAMES,
    DAYS,
    GRID,
    sina,
    stamp,
    symbol,
    export,
    digest,
    checked,
)

sys.path[:0] = [str(LAB), str(LAB.parent / "TalyxTerminal")]
from modules.market.backend import monitor as mon


async def simulate(c, date, rows):
    tasks = []

    async def mute(*args):
        return None

    m = mon.Monitor(
        NS(
            workspace_store=NS(get_meta=lambda k: None, set_meta=lambda *args: None),
            track_task=tasks.append,
            ctx=NS(call=mute),
        )
    )
    sym = symbol(c)
    rules = [
        dict(kind="volume", value=2),
        dict(kind="rise", value=0.3, minutes=5),
        dict(kind="fall", value=0.3, minutes=5),
    ]
    m.config["stocks"][sym] = dict(
        name=sym, enabled=True, **mon.validate(dict(cooldown=5, rules=rules))
    )
    m.bars[sym] = {}
    times = {}
    for i, row in enumerate(rows):
        t = stamp(date, i)
        times[t] = i
        # V1 consumes close & volume only. Leave unused fields empty.
        m.bars[sym][t - 60000] = [t - 60000, None, None, None, row.close, row.volume]
        m.bar_at[sym] = t
        for offset in range(0, 60, 3) if i not in (119, len(rows) - 1) else [0]:
            now = t + offset * 1000
            m.accept(sym, dict(time=now, price=row.close), now)
    if tasks:
        await asyncio.gather(*tasks)
    checked(len(m.events) < 499, "overflow")
    result = []
    for event in reversed(m.events):
        label = event["rule"]
        result.append(
            dict(
                i=times[event["time"] // 60000 * 60000],
                label=label,
                side=1 if "上涨" in label else -1 if "下跌" in label else 0,
            )
        )
    return result


async def main():
    out = {}
    for c in NAMES:
        days = sina(c)
        out[c] = {d: await simulate(c, d, days[d]) for d in DAYS[3:]}
        print(c, sum(map(len, out[c].values())), flush=True)
    export(out, "v1.json")
    export(
        {
            p.name: digest(p)
            for p in [
                ROOT / "baseline.py",
                ROOT / "inputs_local.py",
                *sorted((ROOT / "source").glob("*-sina.bin")),
                *(
                    LAB.parent / "TalyxTerminal/modules/market/backend" / n
                    for n in ("monitor.py", "monitor_rules.py")
                ),
            ]
        },
        "baseline_hashes.json",
    )


if __name__ == "__main__":
    asyncio.run(main())
