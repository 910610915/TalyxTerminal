---
name: Market
description: Instruments, watchlists, screener, events/filings/calendar, live sectors/breadth, and market data (candles, trades, footprint, quotes, derived values, research, terms).
---

Symbols: `AAPL`, `600519.SH`, `0700.HK`, `US:DASH`, `FX:XAUUSD`, `USDCNY=X`, `^GSPC`, crypto `binance:BTC/USDT` / `okx:BTC/USDT:USDT`, MT5 `mt5:<server>:<symbol>`, or `instrumentId`. `instruments.search` includes `capabilities` (`trades`/`order_book`/`cfd`) and `hasLocalData`.

- `market.read_data {symbols|index, data, provider, key, timeframe, start, end, format}`: candles (`bars`, incl. `turnover`/`buyVolume`/`sellVolume`/`delta`/`poc`), `quotes`, `trades`, crypto (`funding_rate`/`open_interest`/`taker_volume`), or custom `derived_value` (`provider`+`key`; omit `symbols` for `global`). Use `format:"file"` for large reads; run `market.fetch` on `fill_too_large`.
- `market.read_derived_catalog {instrumentId|symbol, provider, binding, query}`: list available `derived_value` series (`instrument`/`asset`/`global`) with style, unit, periods, live mode, and ready-to-use `series` specs.
- `market.read_footprint`: footprint clusters (`buyVolume`/`sellVolume`/`delta`/`poc`/imbalances); auto-fetches short free intraday trade windows when missing.
- `market.screen {mode:"conditions"|"formula"|"script", scope, formula|conditions|script|presetId|screenId, asOf, format}`: live snapshot screening (0 local history) & historical Pine-aligned indicators (`sma`/`ema`/`rsi`/`macd`/`atr`/`bbands`), point-in-time financials (`knownAt <= asOf`), order-flow columns, and Python scripts (`SCREEN = {...}; def screen(m): ...`). Manage saved screens via `read_screen`/`write_screen`.
- `market.read_events {symbol|instrumentId|watchlistId, start, end, kinds}` & `market.read_event_body {eventId}`: `actions`, `earnings`, `filings`, `news`, `macro`, `central_bank`.
- `market.read_watchlist` / `write_watchlist`: global watchlists shared across workspaces (unlimited in Market; Chart <= 200).
- `market.read_research {data, symbols|index|market, boardKind, sector, asOf}`: `actions`, `factors`, `members`, `classification`, `shares`, `financials`, `earnings_dates`, `market_cap`, `st`, `dragon_tiger`, `margin`, `sectors`, `breadth`, `crypto_categories`, `crypto_global`. `instruments.terms` gives fees, ticks, CN limits, MT5 CFD specs.
- `market.read_quotes`, `read_coverage`, `estimate_fetch`, `fetch` (`billing:"free"|"paid"`), `downloads`, `export`, `scan_import`, `write_data`.
- Dates are inclusive (exchange local for stocks, UTC for crypto). Default adjustment: `split` (`split_dividend` for CN). Topics `mt5`, `ashare`, `screener` via `platform.ai.guide`.
