# Writing Chart indicators

A Chart indicator is a Python script run by PyneCore 6.10.7, which follows TradingView's indicator
API (`ta`, `plot`, `input`, `request.security`, ...).

## Put a new indicator on a new chart

1. Write the script using the examples below. Save the whole file in one call:
   `chart.write_indicator {"operation":{"op":"create","name":"new_high.py","content":"<Python source>"}}`.
   `write_indicator` works even when the optional Developer module is disabled, and automatically runs:
   - **Layer 1 static AST pre-check** (catches fatal PyneCore traps with line numbers and fix hints, plus semantic `check.warnings`);
   - **Load check** (`title`, `shortTitle`, `overlay`, `inputs`, `alertConditions`);
   - **Layer 2 synthetic smoke run** (260 synthetic 1h bars + 1 forming tick, zero network, 8s timeout, including offline `request.security*` feeds, default input round-trip, and wire JSON verification), returning `check.outputs`, `check.allNaOutputs`, and `check.smokeRun`.
   If `check.error` is non-null, fix that line and save again with `"op":"update"`. Check `check.warnings` and `check.allNaOutputs` before attaching.
2. Use that name when creating the chart:
   `chart.write_chart {"operation":{"op":"create","symbol":"AAPL","timeframe":"1d","indicators":[{"name":"new_high.py"}]}}`.
3. Show the chart with `platform.panels.open_target` using the returned `openTarget` object;
   in the same step, read `chart.read_data {"chartId":"<returned id>","limit":30}` to check values on real bars.

## Where your indicators live & reading source

Chart resolves the relative name in `write_indicator` inside its indicator library
(`user/indicators/` in the personal files directory). Each indicator is either:

- one `.py` file (its name is the file name, `chan.py`), or
- a folder with a `main.py` (a multi-file project, named after the folder, `chan`). `main.py`
  imports its other modules by name (`import helpers`).

Create a multi-file indicator's `main.py` first, then save its helpers by relative name.
To read any built-in or user indicator's source directly without Developer, call:
`chart.read_indicator {"view":"one","name":"rsi","includeSource":true}` (pass `"file":"helpers.py"` for a helper inside a multi-file folder; the reply lists all `files` and known `outputs`).
To hot-reload the indicator catalog and open charts after external edits, call
`chart.write_indicator {"operation":{"op":"reload"}}`.

## A script

```python
"""@pyne"""
from pynecore.lib import close, color, input, plot, script, ta

DESCRIPTION = "Distance of the close from its moving average, in percent."
CATEGORY = "Trend"

@script.indicator("Distance from MA", shorttitle="Dist", overlay=False)
def main(length: int = input.int(50, "Length", minval=1)):
    average = ta.sma(close, length)
    plot(100 * (close - average) / average, "Distance", color=color.teal)
```

- Start the file with `"""@pyne"""`. Helper modules that use series values (`close[1]`, `ta.*`) need it too; plain Python helpers do not.
- `@script.indicator(title, shorttitle=..., overlay=...)` declares it (`overlay=True` draws on price, `False` in its own pane; `scale=scale.none` hides its scale at the pane's bottom fifth). Do not pass `timeframe=...` here — use `request.security` instead.
- **Performance (`calc_bars_count`)**: If an indicator (such as SMC / order-block / multi-timeframe structure scripts) only needs the latest `N` bars rather than all 10,000 bars, declare `@script.indicator(..., calc_bars_count=N)` instead of only writing `if bar_index >= last_bar_index - N:` inside `main()`. Declaring `calc_bars_count=N` lets Chart skip earlier main bars and start `request.security` sub-timeframe warmup from the recent `N`-bar window.
- All `input.*` calls **must** be default values of `def main(...)` parameters, never statements in function bodies or at module top-level. `input.enum` must use `StrEnum` (string values).
- `DESCRIPTION` and `CATEGORY` are optional metadata shown in the indicator library.
- `alertcondition(condition, title="Literal Title")` directly in `main.py` exposes alert triggers.
- User-configurable dynamic colors belong in inputs (`up: color.Color = input.color(color.teal, "Up")`).

## State across bars & Core PyneCore 6.10.7 Pitfalls

`main` runs once per bar, oldest first. Local variables reset each bar unless annotated:

- `Persistent[T]` (Pine `var`): preserves state across bars (`count: Persistent[int] = 0`, `items: Persistent[list] = []`). Never reassign enclosing `Persistent` vars with `nonlocal` inside nested functions (return the new value or mutate a `Persistent` dict/list/@udt).
- `Series[T]`: enables historical lookback `x[1]`, `x[2]`. Always initialize at declaration (`x: Series[float] = na(float)` — bare `x: Series[float]` stays `NA` permanently), and assign `ta.*` calls to `Series[float]` before indexing (`s: Series[float] = ta.sma(close, 20)`, then `s[1]`). Only use `Series`/`Persistent` on local `AnnAssign` (never return annotations).
- `PersistentSeries[T]` / `IBPersistentSeries[T]`: use when a variable must **both** persist across bars AND support `[1]` lookback.
- `na(float)` creates typed `na`; test with `na(x)` (never `x != x`). Always use `x is None` / `x is not None` (never `== None`/`!= None`), never `<`/`>` on non-numbers (`str`/`tuple`/`Color`), and guard `/` by `0` (`1.0 / 0.0` yields `inf`, where `inf > 0` is `True`).
- `and` / `or` are coerced to `bool`: write `a if a else default` or `nz(a, default)`, never `a or default`.
- `plot*`, `hline`, `fill`, `bgcolor`, `barcolor` must be called directly inside `def main()`, never in helper functions.
- Never call `ta.*` / stateful helpers in `for`/`while`/comprehensions, `class` methods, or dynamic callees (`fns[k](...)`); never use `global` or mutate module-level objects inside functions.
- Never shadow `range`, `float`, or ANY name imported via `from pynecore.lib import ...` (`high`, `low`, `line`, `label`, `box`, `color`, `time`, ...); never subscript `line.all[...]` / `syminfo.ticker[...]` directly (assign to a local variable first).
- `Pine int` (`input.int`, `bar_index`, `Persistent[int]`, `Series[int]`, and bare `int(x)`, rewritten to 1-arg `safe_int` returning `float`) is `float` at runtime: for Python `list` indexing/slicing `lst[i]`/`lst[a:b]`, `range(...)`, `[0] * n`, bitwise ops, or `:d`, use `array.get`/`array.set` or `from builtins import int as py_int` / `builtins.int(x)` (never bare `int(x)`).
- Colors require `Color` objects (`color.*`, `color.rgb(...)`, `color.new(...)`, 6/8-digit `color.Color("#RRGGBB")`), never raw hex strings or 3/4-digit `#F00`; never do arithmetic on `display.*`.
- Drawing counts (`max_lines_count`, `max_labels_count`, `max_boxes_count`, `max_polylines_count`) default to **50** — raise them in `@script.indicator(...)` when drawing many objects.
- `request.security` / `timeframe.change` require strict TradingView uppercase timeframes (`"1"`, `"15"`, `"60"`, `"240"`, `"D"`, `"W"`, `"M"`), never `"1h"`/`"1d"`; omit `from __future__ import annotations` when using `request.security*`.
- Exchange sessions are empty in TALYX: `session.is*` flags are always `False`, and bare `ta.vwap` always returns `na` — pass an explicit anchor (`ta.vwap(hlc3, timeframe.change("D"))`).

```python
"""@pyne"""
from pynecore.lib import color, high, na, plot, script
from pynecore.types import Persistent

@script.indicator("New high", overlay=True)
def main():
    highest: Persistent[float] = na(float)
    fresh = na(highest) or high > highest
    if fresh:
        highest = high
    plot(highest if fresh else na(float), "New high", color=color.green, style=plot.style_circles, linewidth=2)
```

Drawings follow `bar_index`: `line.new(x1, y1, x2, y2, color=..., width=2)` and `label.new(x, y, text, style=label.style_label_down)`; keep handles in a `Persistent[list]` to move or delete them.

## What a script can use

- `pynecore.lib`: price series, `ta`, `math`, `input`, plots (`plot`, `plotshape`, `plotcandle`, `hline`, `fill`, `bgcolor`, ...), drawings (`line`, `label`, `box`, `table`, `polyline`, `linefill`) and `alertcondition`.
- Python standard library and sibling modules in the indicator's folder.
- `request.security` (including `ticker.heikinashi(syminfo.tickerid)`) and `request.security_lower_tf`. A symbol is `VENUE:CODE` (e.g. `"OKX:ETH/USDT"`). Raw-field `request.security_lower_tf(syminfo.tickerid, "1", (high, low, volume))` is fast-pathed.
- `chart.left_visible_bar_time` and `chart.right_visible_bar_time` (runs on charts only, not alerts).

### Market's derived data

Built-in crypto derivative suffixes and external `derived_value` metrics (provided by installed data-source modules) are both read via `request.security`:

| Suffix | Series |
|---|---|
| `_OI` | Open interest |
| `_FR` | Funding rate (settled rates only) |
| `_MARK` | Mark price (futures/perpetuals only) |
| `_INDEX` | Index price (futures/perpetuals only) |
| `_LSAR` | Global long/short account ratio |
| `_TTAR` | Top trader long/short account ratio |
| `_TTPR` | Top trader long/short position ratio |
| `_TVR` | Taker buy/sell volume ratio |
| `@<provider>/<key>` | External `derived_value` metric: `syminfo.tickerid + "@<provider>/<key>"` for instrument/asset-bound metrics (colon-free, safe on `BINANCE:BTC/USDT:USDT`), or `"@<provider>/<key>"` alone for global metrics |

```python
oi = request.security(syminfo.tickerid + "_OI", timeframe.period, close)
sentiment = request.security(syminfo.tickerid + "@assetfeed/sentiment", "1D", close)
fear_greed = request.security("@assetfeed/fear_greed", "1D", close)
```

External `derived_value` points align to chart bars with strict no-lookahead backward step-hold (`point.time <= bar.closeTime`). When a metric has `live: "none"`, Market serves historical points stably (`history_only`) without error. To plot an external metric directly in a subpane without writing any script, attach it as a chart indicator with `source: "derived"` and `name: "<provider>:<key>"`.

### External signals (`pynecore.lib.signals`)

Platform external signal channels (configured in **Settings → External Signals** as inbound HTTP webhooks or outbound WebSocket/SSE subscriptions) can be consumed in any Chart indicator script:

- **Channel binding**:
  - **Recommended dedicated 1-to-1 pattern**: pass the channel's `channelId` as the default of `input.signal_channel("sig_xxxxxxxx", "Signal channel")` in `def main(...)`. The indicator binds immediately when added to a chart (no manual picking), survives channel renames, and remains switchable in Indicator Settings.
  - **Generic channel picker**: declare `channel: str = input.signal_channel("", "Signal channel")` to pick a channel per chart instance.
  - **Display name or constant binding**: `signals.events(...)`, `signals.status(...)`, `signals.channel_name(...)`, and `input.signal_channel(...)` also accept a channel display name (case-insensitive) or a module/function string constant (`CHANNEL = "sig_xxxxxxxx"`). Note: static subscription extracts string literals, simple module/function string constants, and `input.signal_channel` defaults — dynamically assembled strings at runtime are not auto-subscribed.
- **Runtime API** (`from pynecore.lib import signals`):
  - `signals.events(channel) -> list[dict]`: signals attributed to the current bar. Each dict has `id`, `seq`, `time` (original event UTC ms), `receivedAt`, `channelId`, `channelName`, `contentType` (`"json"` or `"text"`), and `payload`.
    - **Bar attribution**: signals inside `[bar_open, bar_close)` belong to that bar. Signals arriving during market gaps or after the last closed bar (when no forming bar covers them) attach to the immediately preceding closed bar while keeping their original `time` intact for display in `label.new(..., tooltip=...)`.
  - `signals.field(event, *keys, default="")`: non-`@pyne` helper that reads the first non-empty key from `event["payload"]` (when it is a `dict`), avoiding `@pyne`'s `a or b` → `bool` and `== None` subtraction traps.
  - `signals.num(event, *keys)`: parses a finite float from candidate keys, or returns `na(float)` when missing/invalid.
  - `signals.matches_symbol(raw_symbol, loose=True)`: matches US/CN/HK/TW equities (with exchange-prefix disambiguation such as `SSE:000001` vs `SZSE:000001`, HK 5-digit normalization, share classes `BRK-B`/`BRK.B`), FX (Yahoo `=X`, USD-base pairs, loose MT5 suffixes), and Crypto (`spot` vs `perp` vs dated `delivery` contracts, `XBT`/`BTC`, multiplier protection so `1000PEPEUSDT` never matches `PEPEUSDT`). Bare codes match across exchanges when `loose=True` and are skipped when `loose=False`.
  - `signals.status(channel)`: returns `"ok" | "disabled" | "deleted" | "not_found" | "reconnecting" | "error" | "empty"`.
  - `signals.channel_name(channel)`: returns the channel's live display name (or `""`).
- **Live & replay semantics**: new signals trigger targeted single-instance refreshes (coalesced during closed-market bursts) without disturbing other indicators; bar replay injects only historical signals with `eventTime <= replay.at` and steps incrementally without live pushes.
- **Caveats**:
  - **Alerts**: indicators that read external signals run on charts and `chart.read_data` only (not Chart alerts; use Agent Bots subscribed to `platform.signals.events` for automated signal workflows).
  - **`chart.read_data`**: returns numeric `plot(...)` columns only (not `label.new` drawings). Emit a `display=display.data_window` plot (for example, signal count or direction) when agents or scripts inspect your indicator via `read_data`.
  - **Label hover tooltips**: set `behind_chart=False` and raise `max_labels_count` (e.g. `500`) in `@script.indicator(...)`, and pass `tooltip="..."` to `label.new(...)` to show multi-line detail cards on hover across main and sub panes.

Dedicated 1-to-1 signal indicator template (copy-pasteable):

```python
"""@pyne"""
from pynecore.lib import (
    bar_index, color, display, high, input, label, low, na, plot, script, signals, yloc,
)

DESCRIPTION = "Dedicated external signal markers bound to a specific signal channel."
CATEGORY = "Signals"

@script.indicator(
    "My Strategy Signals",
    shorttitle="MySig",
    overlay=True,
    behind_chart=False,
    max_labels_count=500,
)
def main(
    channel: str = input.signal_channel("sig_xxxxxxxx", "Signal channel"),
    bull_color: color.Color = input.color(color.teal, "Bullish color"),
    bear_color: color.Color = input.color(color.red, "Bearish color"),
):
    matched = []
    for ev in signals.events(channel):
        sym = str(signals.field(ev, "symbol", "ticker", default="")).strip()
        if sym and not signals.matches_symbol(sym, loose=True):
            continue
        matched.append(ev)

    plot(len(matched) if len(matched) > 0 else na(float), "Signals", display=display.data_window)
    if len(matched) == 0:
        return

    first = matched[0]
    action = str(signals.field(first, "action", "side", default="info")).strip().lower()
    is_bull = action in ("buy", "long")
    tag = str(signals.field(first, "label", "text", default=action.upper()))
    note = str(signals.field(first, "note", "message", default=""))
    price_val = signals.num(first, "price")
    lines = [tag]
    if not na(price_val):
        lines.append(f"Price: {price_val:g}")
    if note:
        lines.append(f"Note: {note}")

    label.new(
        bar_index,
        low if is_bull else high,
        text=tag if len(matched) == 1 else f"{tag} (+{len(matched) - 1})",
        yloc=yloc.belowbar if is_bull else yloc.abovebar,
        color=bull_color if is_bull else bear_color,
        style=label.style_label_up if is_bull else label.style_label_down,
        textcolor=color.white,
        tooltip="\n".join(lines),
    )
```

Example JSON payloads (TradingView Webhook alert or Python script):

```json
{
  "symbol": "BINANCE:BTCUSDT.P",
  "action": "buy",
  "price": 95200,
  "tp": 98500,
  "sl": 93800,
  "label": "Breakout",
  "note": "4H structure break with volume expansion"
}
```

```python
import requests

requests.post(
    "http://127.0.0.1:<port>/hooks/signals/<channel_id>",
    headers={"X-Talyx-Secret": "<channel_secret>"},
    json={"symbol": "BTCUSDT", "action": "sell", "price": 97400, "note": "Take profit"},
    timeout=5,
)
```

## Examples

Inspect any built-in directly via `chart.read_indicator {"view":"one","name":"<id>","includeSource":true}`:
- `rsi`: inputs, plot, bands and fill
- `open_interest`: `_OI` candles
- `derivatives_basis`: `_MARK` and `_INDEX`
- `fixed_range_volume_profile`: boxes and lines kept in `Persistent` lists
- `external_signals`: `input.signal_channel`, `signals.events`/`field`/`num`/`matches_symbol`, and `label.new(..., tooltip=...)`

## Limits

- Chart window: latest 10,000 bars (up to 30,000 when backfilled). Alerts always use latest 10,000.
- At most 40 `(symbol, timeframe)` pairs per script.
- Timeout: 120s for history, 10s per live bar (8s for `write_indicator` synthetic smoke run).
- Alerts pin the indicator digest at creation; after updating an indicator, call `chart.write_alert {"operation":{"op":"update_latest","alertId":...,"revision":...}}` to upgrade an outdated alert.
