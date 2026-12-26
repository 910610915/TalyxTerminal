---
name: Market
description: Instruments, watchlists, screener, events/filings/calendar, live sectors/breadth, and market data (candles, trades, footprint, quotes, derived values, research, terms).
---

Symbols: `AAPL`, `600519.SH`, `0700.HK`, `2330.TW`, `6488.TWO`, `US:DASH`, `FX:XAUUSD`, `USDCNY=X`, `^GSPC`, `^TWII`, `^TPEX`, `binance:BTC/USDT`, `okx:BTC/USDT:USDT`, `mt5:<server>:<symbol>`, or `instrumentId`. `instruments.search` includes `capabilities` and `hasLocalData`.

- `market.read_data {symbols|index, data, provider, key, timeframe, start, end, format}`: `bars` (incl. `turnover`/`buyVolume`/`sellVolume`/`delta`/`poc`), `quotes`, `trades`, crypto derivatives (`funding_rate`/`open_interest`/`taker_volume`), or `derived_value` (`provider`+`key`; omit `symbols` for `global`). Use `format:"file"` for large reads; `market.fetch` on `fill_too_large`.
- `market.read_derived_catalog {instrumentId|symbol, provider, binding, query}`: list `derived_value` series (`instrument`/`asset`/`global`) with style, unit, periods, live mode, and ready `series` specs.
- `market.read_footprint`: footprint clusters (`buyVolume`/`sellVolume`/`delta`/`poc`/imbalances); auto-fetches short free intraday trade windows.
- `market.screen {mode:"conditions"|"formula"|"script", scope, formula|conditions|script|presetId|screenId, asOf, pitMode, format}`: snapshots, Pine indicators, 37 PIT financials (decimal, `knownAt<=asOf`; see `screener`), order flow, and scripts (`SCREEN={...}; def screen(m): ...`). Saved: `read_screen`/`write_screen`.
- `market.read_events {symbol|instrumentId|watchlistId, start, end, kinds}` & `market.read_event_body {eventId}`: `actions`, `earnings`, `filings`, `news`, `macro`, `central_bank`.
- `market.read_watchlist` / `write_watchlist`: global watchlists across workspaces (Chart <= 200).
- `market.read_research {data, symbols|index|market, boardKind, sector, asOf, pitMode, scope, includePrior, format, fill}`: `actions`, `factors`, `members`, `classification`, `shares`, `financials` (`strict`/`statutory_lag`, 60s guard), `earnings_dates`, `market_cap`, `st`, `dragon_tiger`, `margin`, `sectors`, `breadth`, `categories`, `crypto_categories`, `crypto_global`. `instruments.terms`: fees, ticks, CN/TW limits & taxes, MT5 CFD specs.
- `market.read_quotes`, `read_coverage`, `estimate_fetch`, `fetch` (`billing:"free"|"paid"`), `downloads`, `export`, `scan_import`, `write_data`.
- Inclusive dates (exchange local for stocks, UTC for crypto). Default adjustment: `split` (`split_dividend` for CN). Topics `mt5`, `ashare`, `screener` via `platform.ai.guide`.
