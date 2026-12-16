/* Built-in indicator metadata is also executable Pine source. Localize its labels for the chart
   without changing script digests, user indicators, or the ids used in commands and plot settings. */
import type { CatalogEntry, IndicatorInput, Indicator, IndicatorRef, Scalar } from "./wire";
import { t } from "./i18n";

const builtins: Record<string, { title: string; description: string; daily: string }> = {
  "accumulation_distribution": { title: t("Accumulation/Distribution"), description: t("Cumulative close-location volume (A/D line)."),
    daily: t("A close near the daily high adds more of that day's volume to the line. It can rise even when the stock closes below yesterday.") },
  "atr": { title: t("Average True Range"), description: t("Average True Range (ATR): Wilder-smoothed true range."),
    daily: t("An ATR of 0.30 on a yuan-priced stock means a typical daily range of about 0.30 yuan, including gaps. It measures size in either direction.") },
  "awesome_oscillator": { title: t("Awesome Oscillator"), description: t("Fast-minus-slow midpoint simple moving average."),
    daily: t("Above zero, the fast average of daily high-low midpoints exceeds the slow average. Falling values above zero mean that lead is shrinking.") },
  "boll": { title: t("Bollinger Bands"), description: t("Bollinger Bands: a simple moving average with bands at a multiple of the population standard deviation."),
    daily: t("Narrow bands mean recent closes cluster together. The price can follow the upper band for several days during a strong rise.") },
  "cci": { title: t("Commodity Channel Index"), description: t("Commodity channel index of typical price."),
    daily: t("Above +100 or below −100, the typical price is far from its recent average. A strong trend can keep it there.") },
  "choppiness": { title: t("Choppiness Index"), description: t("Log-scaled true-range concentration over a trailing window."),
    daily: t("High readings mean the price covered a lot of ground with little net progress. Low readings occur in both steady rallies and declines.") },
  "cmf": { title: t("Chaikin Money Flow"), description: t("Trailing close-location volume divided by trailing volume."),
    daily: t("Positive readings mean heavier-volume sessions tended to close near their highs. The value estimates buying pressure from bars.") },
  "cumulative_volume_delta": { title: t("Cumulative Volume Delta"), description: t("Cumulative Volume Delta: volume of rising intrabars minus falling ones (an unchanged intrabar counts by its move from the one before), summed from the start of each anchor period, as candles."),
    daily: t("On daily charts the automatic setting uses 5-minute bars. A positive close shows more estimated up volume that day with the default daily reset.") },
  "derivatives_basis": { title: t("Derivatives Basis"), description: t("Derivatives Basis: a futures or perpetual contract's mark price minus its index price, in percent of the index, from the venue's mark and index prices; on venues where Market has both."),
    daily: t("A reading of +2 means the contract mark is 2% above its index. Both price series must be available for that contract.") },
  "dmi_adx": { title: t("Directional Movement Index"), description: t("Directional movement lines and Wilder average directional index."),
    daily: t("Compare +DI with −DI for direction. Rising ADX means the trend is strengthening, including during a persistent selloff.") },
  "donchian": { title: t("Donchian Channels"), description: t("Trailing highest-high and lowest-low channel."),
    daily: t("The current bar counts toward both extremes. Compare today's high with yesterday's upper band to check for a fresh breakout.") },
  "ema": { title: t("Moving Average Exponential"), description: t("Exponential Moving Average (EMA)."),
    daily: t("The average follows recent closes faster than a simple average of the same length. Look at both the slope and the price's position.") },
  "fixed_range_volume_profile": { title: t("Fixed Range Volume Profile"), description: t("Fixed Range Volume Profile: volume by price between two times from intrabars, up and down volume, the value area and the point of control, drawn from the start of the range. Without a start it begins with the chart's data; without an end it follows the latest bar."),
    daily: t("Pick the two dates you want to study. The longest horizontal bar marks the busiest price zone in that interval. The daily chart uses 60-minute bars in automatic mode.") },
  "funding_rate": { title: t("Funding Rate"), description: t("Settled funding rate of the chart's perpetual contract in percent, from each settlement on."),
    daily: t("For perpetual contracts a positive rate generally means longs pay shorts at settlement. A daily chart can include several settlements.") },
  "hma": { title: t("Hull Moving Average"), description: t("Hull moving average composed from causal weighted averages."),
    daily: t("Changes of slope reveal shifts in recent prices quickly. In a sideways market the line can turn several times in quick succession.") },
  "ichimoku": { title: t("Ichimoku Cloud"), description: t("Unshifted causal Ichimoku values with independent plot offsets."),
    daily: t("Price above, inside or below the cloud shows its position relative to a trend zone. The cloud drawn ahead uses data already observed.") },
  "keltner": { title: t("Keltner Channels"), description: t("EMA envelope using a causal Wilder average true range."),
    daily: t("The middle line is an EMA. The outer lines widen as daily true ranges grow. Compare the close with the channel to see how far it has moved.") },
  "macd": { title: t("MACD"), description: t("Moving Average Convergence Divergence (MACD): the difference of two EMAs, its EMA signal line and their histogram."),
    daily: t("A positive but shrinking histogram means the fast-slow EMA spread is losing its lead over its signal line. Price can still rise.") },
  "mfi": { title: t("Money Flow Index"), description: t("Volume-weighted money flow index."),
    daily: t("Above 80 or below 20 marks strong one-sided price and volume movement. A reversal still needs confirmation from price.") },
  "momentum": { title: t("Momentum"), description: t("Trailing close-to-close return over a configurable bar window."),
    daily: t("A value of 0.08 means an 8% rise over the lookback. It includes the latest month, unlike the 12–1 stock-ranking factor.") },
  "obv": { title: t("On Balance Volume"), description: t("Cumulative signed volume from close direction."),
    daily: t("An up close versus yesterday adds the day's volume. If price reaches a new high, check whether this cumulative line does too.") },
  "open_interest": { title: t("Open Interest"), description: t("Open interest of the chart's contract as candles, teal when it rose and red when it fell. Market keeps it in 5-minute points, so below 5 minutes it steps every few bars."),
    daily: t("A rise means more contracts remain open. Each contract has both a long and a short side, so read it alongside price.") },
  "pivot_points_standard": { title: t("Pivot Points Standard"), description: t("Traditional pivot levels from the previous completed fixed-size bar period."),
    daily: t("With the default one-bar period, today's pivot uses yesterday's high, low and close. R1–R3 and S1–S3 are reference levels.") },
  "psar": { title: t("Parabolic SAR"), description: t("Iterative parabolic stop-and-reverse points."),
    daily: t("Dots below price track an upswing and dots above track a downswing. A switch of sides signals a change under the SAR rule.") },
  "realized_volatility": { title: t("Realized Volatility"), description: t("Trailing per-bar realized volatility of close returns."),
    daily: t("A reading of 0.02 means the standard deviation of daily returns is about 2% over the window. The chart shows the daily figure without annualizing it.") },
  "relative_volume": { title: t("Relative Volume"), description: t("Compares volume with its rolling median, with zero at the median."),
    daily: t("Zero is the rolling median volume. A value of +1 means twice the median and −0.5 means half.") },
  "rma": { title: t("Smoothed Moving Average"), description: t("Native Wilder moving average with SMA initialization and PyneCore missing-value handling."),
    daily: t("This Wilder average changes gradually. Compare its slope across several sessions to see whether the price trend is turning.") },
  "roc": { title: t("Rate Of Change"), description: t("Percentage rate of change from a prior close."),
    daily: t("A value of +5 means the close is 5% above the close one lookback ago. Negative values mean a decline.") },
  "rsi": { title: t("Relative Strength Index"), description: t("Relative Strength Index (RSI): Wilder-smoothed momentum oscillator."),
    daily: t("Around 50, recent gains and losses balance. The 70 and 30 lines mark strong and weak readings for the stock itself.") },
  "rsi_centered": { title: t("Centered RSI"), description: t("Shared Wilder RSI centered around zero."),
    daily: t("Zero corresponds to RSI 50. A reading of +0.4 corresponds to RSI 70 and −0.4 to RSI 30.") },
  "session_volume_profile": { title: t("Session Volume Profile"), description: t("Session Volume Profile: each day's volume by price from intrabars, up and down volume, the value area and the point of control, drawn from the start of the session."),
    daily: t("Each session gets its own distribution. Compare the busiest price zone across days. Automatic mode on daily charts needs 60-minute data.") },
  "sma": { title: t("Moving Average Simple"), description: t("Average closing price over a rolling window."),
    daily: t("Above the line, today's close exceeds the average close over the window. The slope shows whether that average itself is rising.") },
  "stddev": { title: t("Standard Deviation"), description: t("Population standard deviation of trailing closing prices."),
    daily: t("On a yuan-priced stock, 0.50 means recent daily closes have a standard deviation of 0.50 yuan. Larger values mean a wider spread.") },
  "stoch": { title: t("Stochastic"), description: t("Stochastic oscillator: %K and its moving average %D."),
    daily: t("A %K near 100 means the close is near the top of its recent high-low range. %D smooths %K.") },
  "stoch_rsi": { title: t("Stochastic RSI"), description: t("Stochastic oscillator of causal Wilder RSI."),
    daily: t("A high reading means RSI is near its own recent high. It can reach an extreme before ordinary RSI reaches 70.") },
  "supertrend": { title: t("Supertrend"), description: t("ATR trailing trend line that switches between bullish and bearish bands."),
    daily: t("A green line below price follows an uptrend. A red line above follows a downtrend. Sideways markets can cause repeated flips.") },
  "trend_distance": { title: t("Trend Distance"), description: t("Close distance from its trailing simple moving average."),
    daily: t("A value of +0.10 means the close is 10% above its moving average. A negative value places it below the average.") },
  "ultimate_oscillator": { title: t("Ultimate Oscillator"), description: t("Weighted buying pressure over three trailing ranges."),
    daily: t("Compare buying pressure across short, medium and long windows. A sustained rise shows stronger closes across the weighted periods.") },
  "visible_range_volume_profile": { title: t("Visible Range Volume Profile"), description: t("Visible Range Volume Profile: volume by price over the bars on screen from intrabars, up and down volume, the value area and the point of control, drawn against the right edge of the chart, the right edge of the bars, or the left edge. It is computed again as the chart scrolls."),
    daily: t("Zoom or pan and the busiest price zone can change. Automatic mode uses 60-minute bars for a daily chart.") },
  "volume": { title: t("Volume"), description: t("Volume of each bar."),
    daily: t("Compare today's bar height with nearby sessions. The bar color follows today's close versus its open.") },
  "vwap": { title: t("VWAP"), description: t("Volume Weighted Average Price of the typical price, reset at the start of each trading day in the exchange time zone (UTC midnight for crypto)."),
    daily: t("The average resets daily. Use intraday bars to see it evolve within a session. On daily bars each session contains just one typical price.") },
  "vwma": { title: t("Volume Weighted Moving Average"), description: t("Volume-weighted moving average over a trailing bar window."),
    daily: t("When VWMA is above the simple average of the same length, heavier-volume days generally closed at higher prices.") },
  "williams_r": { title: t("Williams %R"), description: t("Williams percent range oscillator."),
    daily: t("Near zero means a close near the top of its range. Near −100 means a close near the bottom.") },
  "wma": { title: t("Moving Average Weighted"), description: t("Linearly weighted moving average of closing price."),
    daily: t("Each newer close has more weight. With a 9-bar window the newest close weighs nine times the oldest.") },
  "cvd": { title: t("CVD"), description: t("Cumulative Volume Delta from trade buy and sell volumes."), daily: t("Compare cumulative signed volume with price across sessions, using the selected reset period.") },
  "delta": { title: t("Delta"), description: t("Per-bar order-flow delta (buy volume minus sell volume)."), daily: t("Positive daily delta means buyer-initiated volume exceeded seller-initiated volume.") },
  "footprint": { title: t("Volume footprint"), description: t("Volume footprint stacked imbalance alert source."), daily: t("Inspect price levels within a daily bar for clusters of buy or sell imbalance.") },
  "liquidity_heatmap": { title: t("Liquidity heatmap"), description: t("Resting order-book depth painted behind candles from recorded snapshots."), daily: t("Compare the daily price range with areas of concentrated recorded resting orders.") },
  "external_signals": { title: t("External Signal Markers"), description: t("Plot external webhook, WebSocket, and SSE signals as chart labels with hover tooltips."), daily: t("Check the channel and event time before interpreting signals on a daily chart.") },
};

const labels: Record<string, string> = {
  "Histogram": t("Histogram"),
  "Above Grow": t("Above Grow"),
  "Above Fall": t("Above Fall"),
  "Below Grow": t("Below Grow"),
  "Below Fall": t("Below Fall"),
  "Up color": t("Up color"),
  "Down color": t("Down color"),
  "Positive color": t("Positive color"),
  "Negative color": t("Negative color"),
  "Cloud up color": t("Cloud up color"),
  "Cloud down color": t("Cloud down color"),
  "Up Volume": t("Up Volume"),
  "Down Volume": t("Down Volume"),
  "POC": t("POC"),
  "Uptrend background": t("Uptrend background"),
  "Downtrend background": t("Downtrend background"),
  "Bands Fill #1": t("Bands Fill #1"),
  "Bands Fill #2": t("Bands Fill #2"),
  "Bands Fill #3": t("Bands Fill #3"),
  "Accum/Dist": t("Accum/Dist"),
  "Adx Smoothing": t("Adx Smoothing"),
  "Anchor period": t("Anchor period"),
  "Atr Period": t("Atr Period"),
  "Bands #1": t("Bands #1"),
  "Bands #2": t("Bands #2"),
  "Bands #3": t("Bands #3"),
  "Bands Multiplier #1": t("Bands Multiplier #1"),
  "Bands Multiplier #2": t("Bands Multiplier #2"),
  "Bands Multiplier #3": t("Bands Multiplier #3"),
  "Base Period": t("Base Period"),
  "Basis": t("Basis"),
  "Basis %": t("Basis %"),
  "Body Middle": t("Body Middle"),
  "Conversion Period": t("Conversion Period"),
  "D smoothing": t("D smoothing"),
  "Deviation": t("Deviation"),
  "Di Period": t("Di Period"),
  "Down Trend": t("Down Trend"),
  "Ema Period": t("Ema Period"),
  "Fast Period": t("Fast Period"),
  "Fast length": t("Fast length"),
  "From": t("From"),
  "Funding": t("Funding"),
  "Funding rate": t("Funding rate"),
  "Ichimoku": t("Ichimoku"),
  "Increment": t("Increment"),
  "Index": t("Index"),
  "K length": t("K length"),
  "Lagging Span": t("Lagging Span"),
  "Long Period": t("Long Period"),
  "Lower": t("Lower"),
  "Lower Band": t("Lower Band"),
  "Lower Band #1": t("Lower Band #1"),
  "Lower Band #2": t("Lower Band #2"),
  "Lower Band #3": t("Lower Band #3"),
  "Mark": t("Mark"),
  "Maximum": t("Maximum"),
  "Medium Period": t("Medium Period"),
  "Middle Band": t("Middle Band"),
  "Mom": t("Mom"),
  "Moving Averages": t("Moving Averages"),
  "Multiplier": t("Multiplier"),
  "OI": t("OI"),
  "Open Interest": t("Open Interest"),
  "Order flow": t("Order flow"),
  "Oscillators": t("Oscillators"),
  "CVD": t("CVD"),
  "Delta": t("Delta"),
  "Heatmap": t("Heatmap"),
  "Liquidity heatmap": t("Liquidity heatmap"),
  "Mode": t("Mode"),
  "auto": t("Auto (seamless)"),
  "ticks": t("Ticks only"),
  "Reset": t("Reset"),
  "session": t("Session"),
  "none": t("None"),
  "Price step": t("Price step"),
  "Intensity": t("Intensity"),
  "Imbalance ratio": t("Imbalance ratio"),
  "Stacked levels": t("Stacked levels"),
  "Period": t("Period"),
  "Period Bars": t("Period Bars"),
  "Pivots": t("Pivots"),
  "Placement": t("Placement"),
  "Chart right": t("Chart right"),
  "Right of bars": t("Right of bars"),
  "Left": t("Left"),
  "Width %": t("Width %"),
  "Row size": t("Row size"),
  "Rsi Period": t("Rsi Period"),
  "Short Period": t("Short Period"),
  "Signal smoothing": t("Signal smoothing"),
  "Slow Period": t("Slow Period"),
  "Slow length": t("Slow length"),
  "Smooth D": t("Smooth D"),
  "Smooth K": t("Smooth K"),
  "Span B Period": t("Span B Period"),
  "Start": t("Start"),
  "StdDev": t("StdDev"),
  "Stoch": t("Stoch"),
  "Stoch Period": t("Stoch Period"),
  "Stoch RSI": t("Stoch RSI"),
  "Supertrend": t("Supertrend"),
  "Timeframe": t("Timeframe"),
  "To": t("To"),
  "Trend": t("Trend"),
  "Up Trend": t("Up Trend"),
  "Upper": t("Upper"),
  "Upper Band": t("Upper Band"),
  "Upper Band #1": t("Upper Band #1"),
  "Upper Band #2": t("Upper Band #2"),
  "Upper Band #3": t("Upper Band #3"),
  "Use custom timeframe": t("Use custom timeframe"),
  "Value area volume %": t("Value area volume %"),
  "Vol": t("Vol"),
  "Volatility": t("Volatility"),
  "Volume": t("Volume"),
  "Bearish color": t("Bearish color"),
  "Bullish color": t("Bullish color"),
  "External Signal Markers": t("External Signal Markers"),
  "Neutral color": t("Neutral color"),
  "Show labels": t("Show labels"),
  "Signal channel": t("Signal channel"),
  "Signals": t("Signals"),
  "Symbol match": t("Symbol match"),
  "loose": t("Loose"),
  "strict": t("Strict"),
  "Zero": t("Zero"),
  "Zero Line": t("Zero Line"),
  "accumulation_distribution": t("accumulation_distribution"),
  "adx": t("adx"),
  "atr": t("atr"),
  "average": t("average"),
  "awesome_oscillator": t("awesome_oscillator"),
  "cci": t("cci"),
  "chikou": t("chikou"),
  "chop": t("chop"),
  "choppiness": t("choppiness"),
  "cmf": t("cmf"),
  "d": t("d"),
  "ema": t("ema"),
  "hist": t("hist"),
  "hma": t("hma"),
  "k": t("k"),
  "kijun": t("kijun"),
  "lower": t("lower"),
  "macd": t("macd"),
  "median": t("median"),
  "mfi": t("mfi"),
  "middle": t("middle"),
  "minus_di": t("minus_di"),
  "momentum": t("momentum"),
  "neutral": t("neutral"),
  "obv": t("obv"),
  "origin": t("origin"),
  "overbought": t("overbought"),
  "oversold": t("oversold"),
  "pivot": t("pivot"),
  "plus_di": t("plus_di"),
  "psar": t("psar"),
  "r1": t("r1"),
  "r2": t("r2"),
  "r3": t("r3"),
  "realized_volatility": t("realized_volatility"),
  "relative_volume": t("relative_volume"),
  "rma": t("rma"),
  "roc": t("roc"),
  "rsi": t("rsi"),
  "rsi_centered": t("rsi_centered"),
  "s1": t("s1"),
  "s2": t("s2"),
  "s3": t("s3"),
  "senkou_a": t("senkou_a"),
  "senkou_b": t("senkou_b"),
  "signal": t("signal"),
  "sma": t("sma"),
  "stddev": t("stddev"),
  "supertrend": t("supertrend"),
  "tenkan": t("tenkan"),
  "trend": t("trend"),
  "trend_distance": t("trend_distance"),
  "ultimate_oscillator": t("ultimate_oscillator"),
  "upper": t("upper"),
  "volume": t("volume"),
  "vwap": t("vwap"),
  "vwma": t("vwma"),
  "williams_r": t("williams_r"),
  "wma": t("wma"),
  "zero": t("zero"),
};

export function indicatorLabel(source: string, label: string): string {
  return source === "builtin" ? labels[label] ?? label : label;
}

function defaultValue(input: IndicatorInput): string {
  const value = input.default;
  if (typeof value === "boolean") return value ? t("Enabled") : t("Disabled");
  if (input.type === "time" && value === 0) return t("Unspecified");
  if ((input.type === "timeframe" || input.id === "chosen") && /^\d+$/.test(String(value))) return t("{minutes} min", { minutes: String(value) });
  return indicatorLabel("builtin", String(value));
}

/** The picker passes the localized catalog entry. Its inputs come from the installed indicator script. */
export function indicatorGuide(entry: CatalogEntry): string | undefined {
  const guide = entry.source === "builtin" && builtins[entry.id];
  if (!guide || entry.error) return undefined;
  const automaticTimeframe = entry.inputs.some(input => input.id === "custom" && input.default === false);
  const parameters = entry.inputs.filter(input => input.type !== "color" && input.default != null && !(automaticTimeframe && input.id === "chosen"))
    .map(input => `${input.title} ${defaultValue(input)}`);
  return [
    `${t("Purpose")} · ${entry.description}`,
    `${t("Default parameters")} · ${parameters.join(" · ") || t("No calculation parameters")}`,
    `${t("On a daily chart")} · ${guide.daily}`,
  ].join("\n");
}

export function derivedOperandLabel(definition: IndicatorRef, params?: Record<string, Scalar>): string {
  const label = params?.label;
  return typeof label === "string" && label.trim() ? label : definition.id;
}

export function indicatorDisplayName(indicator: Indicator, definition?: CatalogEntry): string {
  if (indicator.name) return indicator.name;
  if (indicator.definition.source === "derived") {
    const label = indicator.params.label;
    if (typeof label === "string" && label.trim()) return label;
    return definition?.shortTitle ?? indicator.definition.id;
  }
  return indicatorLabel(indicator.definition.source, definition?.shortTitle ?? indicator.definition.id);
}

export function derivedStyleLabel(style: string): string {
  if (style === "line") return t("Line");
  if (style === "histogram") return t("Histogram");
  if (style === "area") return t("Area");
  return style;
}

export function displayIndicator(entry: CatalogEntry): CatalogEntry {
  if (entry.source !== "builtin") return entry;
  const guide = builtins[entry.id];
  return { ...entry, title: guide?.title ?? entry.title, description: guide?.description ?? entry.description, shortTitle: indicatorLabel(entry.source, entry.shortTitle),
    category: indicatorLabel(entry.source, entry.category),
    inputs: entry.inputs.map(input => ({ ...input, title: indicatorLabel(entry.source, input.title),
      tooltip: input.tooltip && indicatorLabel(entry.source, input.tooltip) })) };
}

/** A data window row of one indicator output at a bar: a plot's value, or one of a plotcandle's or plotbar's open,
    high, low and close (TradingView lists each of the four). */
export interface DataWindowRow { key: string; label: string; value: number | null; meta: { format?: string; precision?: number } }

const CANDLE_PARTS = [["open", t("Open")], ["high", t("High")], ["low", t("Low")], ["close", t.c("price", "Close")]] as const;

export function dataWindowRows(source: string, meta: { id: string; kind: string; title?: string; display?: string; format?: string; precision?: number }[],
  values: Record<string, (number | null)[]>, index: number): DataWindowRow[] {
  const shown = meta.filter(item => (item.kind === "plot" || item.kind === "candle" || item.kind === "bar") && item.display !== "none");
  const candles = shown.filter(item => item.kind !== "plot").length;
  return shown.flatMap(item => item.kind === "plot"
    ? [{ key: item.id, label: indicatorLabel(source, item.title ?? item.id), value: values[item.id]?.[index] ?? null, meta: item }]
    : CANDLE_PARTS.map(([part, name]) => ({ key: `${item.id} (${part})`, value: values[`${item.id} (${part})`]?.[index] ?? null, meta: item,
      label: candles > 1 && item.title ? `${indicatorLabel(source, item.title)} ${name}` : name })));
}
