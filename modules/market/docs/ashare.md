# A-Shares (CN) & HK Data Reference

## Symbols & Sources
- CN symbols use exchange suffixes: `600519.SH` (SSE), `000001.SZ` (SZSE), `920000.BJ` (BSE; legacy `43/83/87` dead codes are excluded).
- Daily bars: Sina Finance (default free, 1 req/s), Baostock (5-year chunked, single connection, 30s timeout reconnect, includes delisted & daily `isST`), Tushare Pro (optional paid).
- Live snapshots & intraday trades: Tencent (`qt.gtimg.cn` up to 800 symbols/request; volume normalized to shares — non-STAR CN boards ×100, STAR `688*`/HK/US raw shares; turnover exact CNY/HKD/USD).

## Price Limits, ST & Trading Terms
- Call `market.instruments.terms {symbols: ["600519.SH"], start, end}` for exact daily price limits (`ROUND_HALF_UP` to tick size 0.01 CNY, ETFs 0.001 CNY), ex-dividend reference prices, and ST status (`isST` via Baostock; returns `null` limits if `isST` is unavailable).
- Mainboard ±10% (ST ±5%, transitioning to ±10% from 2026-07-06); ChiNext ±20% from 2020-08-24; STAR ±20%; BSE ±30% from trading day 2 (no limit on IPO day).

## Research, Boards & Filings
- `market.read_research`: `data: "dragon_tiger"` (Eastmoney LHB, exact 0.01 CNY, `knownAt = T+1 08:00 CST`), `data: "margin"` (exact 1 CNY / 1 share, `knownAt = T+1 15:00 CST`), `data: "st"`, `data: "members"` (`000300.SH`, `000905.SH`, `000016.SH`).
- Limit pools (`preset:cn_limit_up`, `preset:cn_broken_limit`, `preset:cn_limit_down`, `preset:cn_yesterday_limit_up`) and net financing bought (`preset:cn_margin_net_buy`) run through `market.screen`.
- HK minimum tick sizes follow the HKEX 3-phase schedule (2025-08-04, 2026-08-03) and ETP Part B/D schedules.
- `market.read_events`: CN filings (Eastmoney / CNINFO), HK filings (HKEXnews), corporate actions (`D`/`S`), and earnings (`E`).
