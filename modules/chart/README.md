# Chart

Chart is the TalyxTerminal module for charting and watching markets, modelled on TradingView: charts, order-flow visualizations (Volume Footprint, Liquidity Heatmap, CVD/Delta, live DOM ladder), bottom-of-chart event markers, indicators, drawings, comparison symbols, alerts, templates, replay and export. Instruments, history, live data, watchlists, market-wide screening, news/events and calendars all come from [Market](../market/README.md); Chart stores no market data and keeps no calendar, master watchlist store or connection state of its own. The editor for writing indicators belongs to [Developer](../developer/README.md).

The public interface is defined by [public/contract.json](public/contract.json). The chart engine is TradingView Lightweight Charts (Copyright TradingView, Inc., https://www.tradingview.com/).

## What you see

- **Layouts, charts and pane lock.** One Chart panel is one layout holding 1–8 charts, with at most 8 charts per workspace in total. A layout can sync symbol, timeframe, crosshair (projecting exact cursor price across matching instruments and time-only vertical line across different instruments), time (clicking any bar or time-axis tick jumps and centers sibling panes bi-directionally, backfilling earlier history automatically when needed) and date range (syncing visible time range during pan/zoom). Each active pane has a **lock toggle**: when an `instrument:...` open target arrives (for example from Market detail's Chart button or `Enter`), platform `acceptTarget` routes it to the most recently active unlocked pane; locked panes ignore external symbol switches, and if all panes are locked or no chart is open, a new chart is created. A new panel with no target opens OKX BTC/USDT spot on the daily timeframe; a chart added to a layout copies the current chart's symbol and timeframe.
- **Chart documents.** Each chart is one document containing:
  - the full series identity: instrument, timeframe, price basis (last, mark, index), adjustment and anchor, import set;
  - the chart type: candles, hollow candles, bars (OHLC), line, line with markers, step line, area, HLC area, baseline, columns, high-low, Heikin Ashi, five brick types (Renko, Kagi, P&F, Line break and Range), and **Volume Footprint**;
    - Volume Footprint sits in its own group in the chart-type menu. Cluster mode (Buy × Sell / Delta / Volume Profile / Delta Profile), price-step aggregation, POC and consecutive imbalances are configured from the main-series legend settings. China A shares display as "At bid × at ask"; Hong Kong equities hide the Footprint option; zooming out or switching to an instrument or timeframe without tick data falls back to standard candles automatically.
    - When Renko, Kagi, P&F or Range has no size set, the size is fixed once from ATR(14) when the chart opens. Renko and P&F boxes equal the ATR (TradingView's default); a Range bar's height equals the Renko brick; Kagi converts by its reversal count (box = ATR ÷ reversal count, so the reversal amount is exactly the ATR). Renko and P&F boxes start from the first price of the first bar in the window (its close when using closes, its open when using OHLC) and are not aligned to multiples of the box size. TradingView's documentation does not say how it chooses the starting point.
    - Each Range bar spans exactly one height from low to high: an up move closes at low plus height, a down move closes at high minus height, and the part that first moved the other way remains as a wick (TradingView's method).
    - Kagi is drawn as one continuous line, as in TradingView: vertical lines are joined by horizontal shoulders and waists; rising above the previous shoulder turns the line thick (yang, up colour), falling below the previous waist turns it thin (yin, down colour).
    - P&F is drawn as X and O columns, as in TradingView: one mark per box from the column's open to its close, up columns as X in the up colour, down columns as O in the down colour.
  - panes, indicator instances, drawings, comparison symbols, event markers and display settings.
- **Edits, undo and saving.** The panel, the Agent and other modules all change charts through the same command set, carrying a `baseRevision`; a revision mismatch returns `conflict`. Each chart keeps 100 undo steps in memory, lost when TalyxTerminal closes; Agent edits go onto the same undo stack. Saving the workspace records the saved revision. Closing a workspace without saving reverts charts to their saved revision and deletes charts that were never saved.
- **Data window.** A chart first loads the latest 10,000 bars (intraday and daily alike). Scrolling back loads earlier bars in segments, up to 30,000 bars per chart. Jumping to a date outside the window loads back to that date; beyond the limit, the jump is refused with an explanation.
- **Indicators and external data.** Indicators come from three sources: built-in (`builtin`, in `backend/builtin/`), user PyneCore scripts (`user`, in the user directory), and external data-source derived metrics (`derived`, id `<provider>:<key>`, plotted and alerted on without writing a script). If an indicator cannot compute, only its own legend shows the reason; everything else carries on.
  - **External Data (`derived_value`).** The **External Data** category appears in the Indicators dialog whenever at least one enabled data source declares `derived_value` metrics (querying `market.read_derived_catalog` for instrument-, asset-, and global-scoped metrics). `NativeDerivedManager` subscribes directly to Market's `derived_value` stream without entering the PyneCore worker pool, aligning points with strict no-lookahead step-hold (`point.time <= bar.closeTime`) and supporting backfill on scroll-back. Switching to an uncovered symbol keeps the slot and shows a quiet legend note; disabling or uninstalling the provider distinguishes between disabled and uninstalled states cleanly.
  - Volume is an indicator too. New charts come with the built-in Volume (TradingView's approach); it can be hidden, reconfigured or removed, and added back from the indicator list. It declares `overlay=true, scale=scale.none`: it sits in the bottom fifth of the main pane on its own hidden axis and takes no ticks from the price axis. For CFD instruments, its legend label reads `Tick volume`.
  - **Order-flow indicators and live DOM ladder.** The indicator catalogue adds an Order Flow category with Liquidity Heatmap (hidden for China A shares and Hong Kong equities; blank when no recorded or historical order-book data is available), CVD and Delta. The right icon rail adds a live DOM ladder toggle drawn inside the price axis (hidden for FX CFDs).
- **Event markers.** Reads corporate actions, earnings, macro calendar and news events from Market's public API and draws them along the time axis (toggleable in chart settings): dividend (`D`), split (`S`), earnings (`E`) badges and top-importance intraday macro markers stay visible with hover/click detail cards; filings and news group per bar and appear on crosshair hover with a count badge and headline list linking to the source.
- **Drawings.** Anchors store real time (UTC milliseconds) plus price, never pixels or indices. Drawings are stored per instrument and price basis: switching symbols switches to that symbol's set; switching adjustment does not. Drawings on brick charts are stored by brick index and belong only to that chart and chart type. Includes two-point Fixed Range Volume Profile (`volume_profile`), straight/freehand brushes, per-tool style memory (`display.drawingDefaults`), a draggable favorite-tools bar, configurable weak/strong magnet pixel ranges, and cursor-anchored wheel zoom sensitivity (`wheelZoomSensitivity`).
- **Comparison symbols.** Values are taken at the main series' bar times (the last bar at or before that moment); no times are inserted into the main time axis. They can share one percentage axis or go on a new axis on the left or right.
- **Watchlists.** Watchlists are owned by Market. Chart's right rail and alert target picker read and write Market's watchlists, displaying and monitoring only lists with up to 200 members (larger lists remain available in Market and are hidden in Chart). On upgrade from earlier versions, Chart idempotently migrates legacy watchlists into Market while preserving their original `wl-*` ids.
- **Alerts and screener entry.** See [Alerts](#alerts). Market-wide screening has moved to Market (Chart no longer hosts the legacy 5-condition screener); Chart's **Screener** button opens Market's Screener view.
- **Templates.** Indicator templates, chart-settings templates and drawing-style templates. Templates are global, shared by all workspaces.
- **Research layers.** Another module (currently [Quant](../quant/README.md)) hands Chart a layer snapshot of research results: instrument, timeframe, adjustment, period, panes other than the price pane (above or below it), series (lines, steps and areas on price or in panes, coloured by role: main series in the text colour, benchmark as a thin grey line, comparison as a grey dashed line, the rest in the data colour order) and buy/sell markers (buys in the up colour, sells in the down colour, following the up/down colour setting; colours set by the chart itself take precedence). Chart draws only the values it is given and never recomputes them with its own indicators: a slight difference in parameters or algorithm would not match, and nobody could tell.
  - Timing: each point is drawn on the bar where "bar start ≤ point time < next bar start". When the chart's timeframe is coarser than the layer's, the last series point in a bar is used; all buy/sell markers are drawn.
  - Layers are saved with the chart. When the chart's instrument or adjustment differs from the layer's, the layer is not drawn, and its row in the object list says which instrument and adjustment it belongs to; switching back to the layer's instrument also restores its adjustment and the layer reappears. When a layer is newly added, the chart jumps to its period, loading earlier bars the same way as jumping to a date.
  - A layer is a snapshot and does not follow its source. After the source reruns, open it in Chart again to update.
- **Embedded research chart.** Other modules embed the read-only `layer_chart` view to show one layer, using Chart's engine and Market's bars. The price pane and other panes share a time axis with a linked crosshair. It can zoom and pan, but cannot draw and is not saved; it opens covering the layer's period and loads nothing beyond it. **Open in Chart** (top right) creates a chart with this layer and opens it; if the workspace already has a chart with a layer of the same id, that chart switches to the layer's instrument, timeframe and adjustment and the layer is replaced, instead of creating a new chart.
- **Replay and export.** Replay steps forward bar by bar from the selected bar, with its own data and indicator instances; the live chart and alerts keep running. Stopping returns to the live state. Export writes the closed bars in the current window and every indicator output to CSV, JSON or Parquet.

## Data and live updates

- Each series has one feed: one Market `session` subscription plus the window of closed bars it builds. Charts, alerts and indicators on the same series and window share a feed. A chart that has been scrolled back gets its own feed with a longer window. Heikin Ashi and brick types are projections over the raw feed.
- Each chart has one data stream (private WebSocket `/streams/chart/<chartId>`). The first item is the document; after that, in order of occurrence:
  - `bars`: `replace`, `append`, or `splice` for projected chart types;
  - `update`: the forming bar, with `closeTime`;
  - `status`;
  - indicator rows and shapes, and `indicator_error`.

  When a forming update has not been sent yet, a newer one replaces it.
- **What counts as live.** Only `append` and `update` arriving after Market reports `live` or `delayed` are live. The initial segment and bars filled in during recovery only build state and never trigger alerts. Whether a bar is closed depends only on Market's `closeTime`; future times come from Market's `calendar.bar_times`.
- **Status and generic remedies.** Chart uses Market's states as they are (connecting, live, delayed, history only, closed, recovering, failed), with the reason. When Market returns a `Problem` carrying a generic `remedy` (`{label, action, input}`, such as a stopped local market terminal), Chart renders the action button declaratively and invokes it through the platform without knowing specific data-source names. While connecting (before the first connection) the legend shows nothing; a reason appears only after an attempt fails. Recovering only happens after a disconnect. A `replace` swaps the whole window: indicator and comparison rows stay at their bars' positions in the new window (so there is no flicker when Market sends the latest page first and then the full window) until their own `replace` arrives. After Market sets `failed`, it stops retrying; charts and alerts show **Retry**, which resubscribes. Chart never polls on its own. Large WebSocket frames serialize with `orjson.dumps`, and frontend private requests carry timeout protection.

## Running indicators

- Indicators run in long-lived worker processes; user code never enters the host. By default there is a pool of 2–4 processes, and a new instance goes to the least busy one. Instances that read the visible range get a separate process (started when the first one appears), so constant recomputation while panning does not slow other indicators. Compiled worker code (including PyneCore-converted scripts) is cached in `pycache` in Chart's data directory, so recomputation does not convert scripts again.
- An instance = one definition (identified by a digest of its code) + one set of parameters + one feed window. A chart and an alert using the same instance share it. The host keeps each instance's current output; a late consumer first receives a replace.
- **Computation.** When the window changes (opening a chart, changing parameters, a `replace`, scrolling back), the whole window is computed once. After that, PyneCore's live stepping is used: the forming bar updates on every tick and is confirmed at close (TradingView semantics). Live stepping gives exactly the same values as a full recomputation.
- **Hangs and crashes.** If an instance does not answer in time (120 seconds for warm-up, then 10 seconds per step), its process is killed. The process restarts, its instances warm up again, and the legend explains why.
- **Health.** The workspace stream's snapshot and `health` item carry two things: the state of the indicator process pool (ok, starting, restarting, down, with a reason) and the write state of Chart's store (failing with the error after a write fails; back to ok after the next successful write). The public action `restart_indicators` (also called by **Restart** on the status item) restarts the whole pool.
- **`request.security`.** Other timeframes and other instruments are supported, including `security_lower_tf` and instruments and timeframes chosen through inputs.
  - Chart subscribes to Market for each (instrument, timeframe) pair and passes the data to PyneCore's subprocess through TalyxTerminal's PyneCore data plugin (`pine/feed.py`); the plugin fetches nothing itself.
  - When `security_lower_tf` only reads raw price fields (`open`, `high`, `low`, `close`, `volume`, `hl2` and so on), no subprocess is started; the worker reads the same data directly (`pine/intrabars.py`). For 10,000 15-minute bars with 1-minute intrabars, the subprocess takes 3 seconds; this takes about 0.15 seconds.
  - At most 40 pairs per script (TradingView's limit). Feeds no longer read by anyone are released after 5 seconds.
  - Live, a higher timeframe's value follows its forming bar; a full recomputation shows the closed bar. The two match once that timeframe's bar closes.
- **Visible range.** `chart.left_visible_bar_time` and `chart.right_visible_bar_time` are the chart's real visible range (`pine/visible.py`). The chart sends the range to the backend (`/charts/view`, as two bar times; when the right edge is at the latest bar it is "latest N bars", so the range follows new bars without recomputation). Indicators that read it (found by scanning the code; reading it in any file of the project counts) get one instance per chart; when the range changes, the running computation stops and restarts with the latest range. Such indicators cannot be used where there is no chart (alerts, reads): alerts do not list them as sources, `read_data` skips them when reading a chart and returns `unsupported` when asked for one by name. `last_bar_index` and `last_bar_time` on historical bars are the last bar of the whole window (Pine semantics).
- **External signals (PyneCore read-only API and multi-pane `label.tooltip`).** Indicator scripts can bind to a platform external signal channel via `input.signal_channel` (either configurable per chart or pinned to a dedicated channel ID/name) and read generic envelopes through the non-`@pyne` runtime module `pynecore.lib.signals` (`events`, `field`, `num`, `matches_symbol`, `status`). The built-in `external_signals` (`External Signal Markers`) indicator supports strict exchange-qualified matching and loose cross-market symbol matching, same-bar aggregation, and hover details via `label.tooltip`. Off-hours or gap signals attach to the preceding closed bar while showing their exact original timestamp in the tooltip. Incoming live signals refresh only indicator instances subscribed to that channel; Replay injects only historical signals up to the replay bar and blocks live pushes; `read_data` injects matching historical signals for consistency. Indicators reading external signals cannot be used as Chart alert sources.
- **Market's derived data** uses TradingView's convention: a suffix after the symbol, read with `request.security`. The suffix table lives only in `derived.py`:

  | Suffix | What | How it becomes bars |
  |---|---|---|
  | `_OI` | Open interest | Points stored by Market are placed on Market's bar grid for the script's timeframe; the forming bar adds the latest observation |
  | `_FR` | Funding rate | Settled rates only, as steps at settlement times; predicted rates are not used |
  | `_MARK` | Mark price | The contract's mark-basis bars |
  | `_INDEX` | Index price | The contract's index-basis bars |
  | `@<provider>/<key>` | External `derived_value` metric | Points stored by Market aligned with strict no-lookahead (`point.time <= bar.closeTime`); supports `syminfo.tickerid + "@<provider>/<key>"` (instrument/asset) and `"@<provider>/<key>"` (global) |

  - `_MARK` and `_INDEX` work only on futures and perpetuals. When the source does not provide them, the indicator fails with Market's reason.
  - Closed bars use only stored points, so a bar closed live equals a later recomputation. Exception: when a source publishes 5-minute points late, the last one or two bars closed live on timeframes below 5 minutes may differ from a recomputation.

## Alerts

- **An alert** consists of:
  - target: one series, or a Market watchlist with ≤ 200 members on a timeframe (larger watchlists are omitted from the alert target picker);
  - conditions: 1–5, all must hold to trigger;
  - frequency: once only, once per bar, once per bar close, once per minute;
  - expiry, message and channels: platform notification desktop pop-up, sound, phone.
- **Each side of a condition** can be a price, an indicator output (including order-flow `CVD`, `Delta` and Footprint consecutive imbalance outputs), a drawing (a copy of its geometry, kept in sync with edits on the chart), a constant, or a Pine `alertcondition`. Operators: crossing, crossing up, crossing down, greater than, less than, entering / exiting a channel, inside / outside a channel, moving more than an amount within N bars (value or percent), and `triggered` (with `alertcondition`).
- **Alerts are watched only while their workspace is open**, including when minimized to the tray. Each watched series is a feed shared with charts, evaluated on events, never by polling.
- **No false alarms.**
  - Only live bars are evaluated. The initial segment, recovery and filled-in bars only build the baseline.
  - Crossings need a previous value as a baseline. A `replace` silently rebuilds the baseline without firing.
  - "This bar has triggered" is written to the store before the notification is sent, so the same bar never notifies again after a restart.
  - Periods when TalyxTerminal was not running are not evaluated afterwards.
- **When alerts pause.** While Market is recovering, alerts show the reason and keep waiting. On failure, alerts pause with the reason and resume when you click Retry. If an attached drawing is gone, the alert pauses with "The drawing was deleted". Alerts referencing external `derived_value` metrics watch module lifecycle and stream endings, pausing with explicit reasons when the provider is disabled, uninstalled, or no longer covers the symbol (while keeping watchlist alerts isolated per member), and reconnecting cleanly after provider reload or upgrade.
- **Indicator code is pinned by content digest.** Changing an indicator on the chart leaves existing alerts unchanged, and they are marked "Uses an older version".
- **On-chart alert editing and trigger log.** Single-price alert lines can be dragged directly on the chart to adjust their price, with a settings gear beside the price label and two-step deletion. Alerts take effect immediately and are not reverted by workspace saving. Trigger history snapshots alert name and timeframe and is kept for 90 days.
- Alerts cannot be created on back-adjusted series (anchored at the earliest bar): the meaning of a price level would silently change with corporate actions.

## Public interface

- **Actions.** Write actions declare side-effect tags, and people and the Agent use the same set. Whether to ask the user is decided by the Agent from the tags; neither the platform nor Chart blocks. When the panel does the same thing, it calls the same backend function.

  | Action | What it does |
  |---|---|
  | `read_chart` | `list`: charts in the workspace; `one`: a chart's display settings, panes, indicators (including live error and output columns), drawings, comparison symbols, replay and undo/redo state; `templates`: list and read templates; `workspace`: alert defaults and runtime state |
  | `read_data` | Bars and indicator outputs of a chart, or of an instrument plus indicators (computed without opening a chart) |
  | `write_chart` | `create` makes a chart (with optional `chartType`, `priceBasis`, `adjustment`, import set, copy of an existing chart, or research `layers`); `edit` and `remove` submit panel commands in batches against `baseRevision`; `delete` removes a chart document and frees its slot in the 8-chart limit; `undo`/`redo` step the chart undo stack |
  | `manage_panel` | Controls a mounted Chart panel's 1–8 chart grid arrangement, slot assignment, active chart, layout sync toggles, pane locks, DOM ladder and right rail |
  | `navigate_chart` | Viewport navigation: jump to a timestamp or range (`goto_time`/`goto_range`), jump to latest (`jump_latest`), reset view (`reset_view`), or toggle auto-scale (`set_auto_scale`) |
  | `backfill_chart` | Extends an open chart backwards by bar count or date; `read_data` can read the extended window |
  | `replay_chart` | Starts replay on an open chart, steps a given number of bars, returns to live |
  | `export_chart` | Exports the whole window's closed bars and indicator columns as CSV, JSON or Parquet; returns the row count and a file reference, kept for at least 24 hours |
  | `write_template` | Saves indicator, chart-settings and drawing templates from a chart, applies them by revision, or deletes global templates |
  | `write_indicator` | Creates, updates, hot-reloads (`reload`) or deletes user indicators (writes atomically even when Developer is disabled); runs static AST preflight checks and an offline 260-bar (+ 1 forming tick) synthetic smoke run including `request.security*` |
  | `read_indicator` | The indicator catalogue, and one definition's inputs, outputs, source location and optional source text (`includeSource`/`file`) |
  | `retry_indicator` | Recomputes one indicator instance or all indicators on an open chart |
  | `read_alert`, `write_alert` | Alerts and trigger history; `create`, `update`, `update_latest` (upgrade an alert to the latest indicator digest), `pause`, `resume`, `delete` |

  Also `restart_indicators`: restarts the indicator process pool; Chart's status item **Restart** calls it (platform status items can only call public actions). Watchlists (`read_watchlist`/`write_watchlist`) and screens (`read_screen`/`write_screen`) moved to [Market](../market/README.md) and are no longer part of Chart's contract.

  - Read results are at most 20,000 characters (`read_data`: 18,000). Larger results return `too_large` with a count that fits; nothing is truncated. Times are ISO-8601 UTC; instruments use Market's text form.
- **View.** `layer_chart`: props `{ layer, focusTime? }`; with `focusTime`, that bar is centred and marked with the crosshair.
- **Research layer limits.** At most 200,000 bars of the layer's timeframe in its period, at most 200,000 points per series and at most 20,000 buy/sell markers. Beyond that, `too_large` states which limit was exceeded and by how much; nothing is truncated, and cutting the window is up to the module providing the layer. Large layers are delivered as a file reference with length and sha256.
- **Open targets.** There is no separate action for opening a chart; Market, other modules and the Agent use the platform's open targets (the Agent uses `platform.panels.open_target`). The objectId is Chart's public convention: `instrument:<id>[/<timeframe>][@YYYY-MM-DD][;basis=mark|index][;import=<import set>]`.
  - Routes through `acceptTarget` to the active pane of the most recently active unlocked Chart panel; if all panes are locked or no chart is open, creates a new chart (defaulting to daily).
  - With a date, the chart scrolls to that day; with `basis=mark|index`, opens the corresponding contract basis; with an import set, opens the imported series. Legacy `watchlist:*` and `screen:*` targets forward automatically to Market.
  - Market detail's **Chart** button and `Enter` shortcut use this path.
- **Extensions.**
  - Implements Developer's `developer.document_source` (`indicator-docs`, read-only: the indicator authoring guide `backend/authoring.md` and the built-in indicators' code) and `developer.development_support` (`indicators`: no editing features; it only lists the authoring guide and three built-in examples in Developer's Help).
  - Implements the platform's `platform.status_item` (indicator process health, with **Restart**).
- **Settings.** Two, per workspace (following the global value unless the workspace sets its own), in Settings → Chart → General: pop-up for new alerts by default (`alertPopup`) and sound by default (`alertSound`). Each alert can override them. Sound is played by the Chart process itself.
- **Copying a workspace.** The copy gets copies of charts (with new ids; Market copies watchlists alongside the workspace); alerts stay in the original workspace. A copied panel switches to its own chart copy the first time it opens (through `/charts/adopt`); copying an unsaved copy again still lets the new copy's panels find their own charts.
- **Process.** Chart runs in its own process, declared with decorators and pydantic in [backend/entry.py](backend/entry.py); the contract is generated by a script. Each Pine indicator process is wrapped in an SDK Job, and the whole process tree stops when Chart stops. After Market restarts, Chart's `session` subscriptions resume from their cursors, so alerts never stop silently.
- **Private routes.** The frontend talks to the backend over private routes, shaped by `ROUTES` and the pydantic models in [backend/wire.py](backend/wire.py); the host supplies the workspace in a request header. There are also two WebSockets: `/streams/chart/<chartId>` (one chart's data stream) and `/streams/workspace` (changes to alerts, templates and health in the workspace). Each message is one item; the last is `{"end": null}` or carries an error. The frontend calls Market through Market's generated client, not through Chart's backend.

For how modules connect through public contracts, see [docs/architecture.md](../../docs/architecture.md).

## User directory

User indicators live in `indicators/` under the user directory the platform gives Chart: `<user_dir>/module-files/chart/indicators/`. When `TALYX_DATA_DIR` is set, `user_dir` is `user/` inside it; otherwise it is the repository's `user/`.

- An indicator is one `.py` file, or a folder with `main.py` (a multi-file project). Its identity is the content digest of all its code.
- Chart declares the directory to Developer in its manifest as an author directory; it is protected.
- Code pinned by alerts is copied by digest into `pinned_code/` in Chart's data directory. If the original indicator is changed or deleted, the pinned copy still runs.

## Limits

- At most 8 charts per workspace; at most 30,000 bars per chart window. Alerts always use the latest 10,000 bars.
  - While a chart has not been scrolled back, it shares instances with alerts and the values match.
  - After scrolling back, the chart gets its own instances. Cumulative values such as OBV or `ta.cum` depend on the starting point and may differ from those in alerts (TradingView behaves the same way).
- Chart displays and monitors only Market watchlists up to 200 symbols; at most 50 members for a watchlist alert with indicator conditions. At most 5 conditions per alert. At most 40 `request.security` pairs per script.
- Brick charts have no future time and do not support drawing alerts. Future time beyond Market's calendar coverage is neither drawn nor evaluated.
- On a forming bar, Market merges updates and delivers only the latest tick, so a fast round trip within a few seconds can be missed.
- Not included: Hong Kong Volume Footprint and Liquidity Heatmap, China A-share Liquidity Heatmap, TPO charts, Footprint extreme-absorption highlights, order-book wall alerts, cross-module screener/event alerts, chart trading, symbol logos, second/tick timeframes, extended-hours toggle, Strategy Tester (belongs to Quant), webhook and email notifications, community scripts and Ideas.
- Only Quant uses research layers and the embedded chart so far. Agent-specific undo, chart links and alert trigger sources are not supported yet.

See [docs/limits.md](../../docs/limits.md) for platform-wide limits.
