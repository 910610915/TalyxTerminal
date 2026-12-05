# MetaTrader 5 & Public Precious Metals

## Identities
- **Public precious metals (no MT5 needed)**: `FX:XAUUSD`, `FX:XAGUSD` (`assetClass="precious_metal"`, `calendarId="FX_24_5"`, NY 17:00 daily rollover, Dukascopy 1m mid-price history + Swissquote BBO live).
- **MT5 broker instruments**: `mt5:<server>:<symbol>` (e.g. `mt5:MetaQuotes-Demo:XAUUSD`, `mt5:MetaQuotes-Demo:EURUSD`). Strict separate identity from public spot; search lists public spot first, then MT5 broker symbols.

## Connecting & Launching
- Market connects only to the single MT5 terminal manually selected by the user in **Data → Sources → MetaTrader 5**; it never silently launches or closes MT5.
- Starting MT5 requires the user-only action `market.launch_source {source: "mt5"}` (detached from TALYX's Job Object so MT5 survives Market restart / app exit).
- Server clock timezone is inferred automatically (filtering Friday 23:00 low-volume ghost bars); if ambiguous, pick a preset rule (`ny17`, `eu`, `utc`, `fixed:<h>`).

## Data & CFD Backtesting
- Read bars via `market.read_data` or tick quotes via `market.read_data {data: "quotes", format: "file"}` / `market.export {data: "quotes"}`.
- Quote Parquet schema: `time` (int64 ns), `bid` (float64), `ask` (float64), `flags` (int32).
- Broker trading specs (contract size, tick size, swap long/short, swap mode, triple swap day, margin rate, leverage) are returned by `market.instruments.terms` under `cfd`.
