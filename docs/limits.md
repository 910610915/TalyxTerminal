# Data and limitations

TalyxTerminal fetches market data directly from each source, on your own computer. Nothing passes through our servers, and data fetched once is stored locally and read from there afterwards. This page lists what that means in practice: what the free sources cover, where they stop, and how to get more when you need it.

## Terms of use

Data belongs to its sources, and each source sets its own terms. A few examples:

- **Binance** publishes its historical data files (data.binance.vision) under CC BY-NC-SA 4.0: non-commercial use, including academic research, open-source education and personal non-production backtesting.
- **OKX** data, from both its API and its history files (`static.okx.com`), is for your own personal, non-commercial trading and account management under the OKX API Agreement. It may not be resold, redistributed or shown to third parties.
- **Bitget** has no documented download files; TalyxTerminal uses its API only.

TalyxTerminal never redistributes or hosts data: every request goes from your computer to the source.

## Crypto

Exchange data comes from the official APIs and history files: minute bars, funding rates, open interest, long/short ratios and taker volume, with full history where the exchange provides it.

- **History depth differs by exchange.** Some exchanges serve minute bars for only the last few days through their API, and OKX keeps about five days of open-interest history. Where neither the API nor the files cover a period (such as Gate spot 1-minute bars after 2024-04 outside API depth), that period is empty in charts and backtests.
- **Some regions are blocked.** A few exchanges refuse connections from some regions (Bybit, for example, returns 403 in some places); data from that exchange is then unavailable.

## Stocks

**US stocks and ETFs.** Nasdaq’s free list shows stocks listed today. If you use it to pick stocks for a past period, you miss companies that have since delisted. A paid Sharadar key adds delisted US stocks when Sharadar has both a listing (TICKERS) and daily prices (SEP). TALYX uses the day after the last recorded price as an estimate of the delisting date. Free ETF directories list currently traded ETFs only and do not include delisted ETF history (US delisted ETFs belong to Sharadar's separate SFP product).

**China A shares.** Baostock’s free data includes delisted stocks. Its weekly lists show which stocks belonged to the CSI 300, CSI 500 and SSE 50 at the time. Paid Tushare data gives each stock’s weight in the index once a month. Backtests use those weights from the date on each list. Until Tushare reports a new member’s weight, it stays blank. Baostock's directory and daily bars exclude the Beijing Stock Exchange (`.BJ`); `.BJ` listings come from BSE/Eastmoney and daily bars from Sina or Tushare. Sina and Baostock match 100% on closes and volumes across shared trading days from 2005 onward, while early unadjusted daily figures prior to 2000-08 can differ.

**Industry history.** For China A shares, TALYX reads the CSRC industry classification from Baostock every quarter. A backtest uses the latest classification available on the date it is testing, so a change can take up to a quarter to appear. For US and Hong Kong stocks, TALYX uses today’s industry throughout the backtest.

**Hong Kong order sizes.** Each stock has a board lot, the number of shares in one standard order. TALYX uses the latest HKEX list for every date in a backtest. It does not model past changes in lot size, odd-lot market prices, or per-order stamp duty rounding.

A few details affect how to read a stock backtest.

- **When prices stop.** If a stock’s price history ends during a backtest, the backtest closes the position at the last recorded close. After a delisting or takeover, the amount an investor actually received may have been different.
- **Price screens.** Adjusted prices use the latest price as their reference. To find stocks that actually traded below $5 on a past date, use raw prices.
- **Short selling.** Free data does not tell you which stocks you could borrow on a given day. The backtest assumes you can borrow any stock you short.

Stock price coverage also varies by source.

- **Hong Kong hourly bars** go back about 60 days. Yahoo's 60-minute bars do not line up with HKEX sessions, so hourly bars are built from 15-minute bars, which Yahoo keeps for about 60 days.
- **Databento US equities and usage-based billing.** XNAS.ITCH covers Nasdaq trades and EQUS.MINI aggregates its participating exchanges and ATSs from March 28, 2023. EQUS.SUMMARY provides daily bars with extended-hours volume. Hourly bars follow trading sessions. On usage-based (pay-as-you-go) Databento accounts without historical subscription coverage, viewing, panning and zooming charts never trigger paid historical requests; uncovered segments stay empty until explicitly downloaded from Market → Get data after reviewing the estimated cost.
- **Taiwan stocks (Fugle).** Fugle provides TWSE (`.TW`), TPEx (`.TWO`) and Taiwan index bars/quotes with a free Fugle API key (60 requests/min); Yahoo serves as the keyless fallback. Full Taiwan market board, screener and lot/limit-rule support are planned separately.
- **Intraday stock data** carries the source's publication delay.

## MT5 broker CFDs

- **History depth.** Available bar and tick depth for MT5 broker symbols is limited by broker server retention and the `MaxBars` setting in the local MT5 terminal. TalyxTerminal reads `MaxBars` without modifying it and surfaces a note on the Sources page when it is not set to unlimited.

## Fetching, real time and microstructure

- **The first fetch takes time.** Data not yet on your machine is fetched page by page, within each source's page size and rate limits. After that it is read locally.
- **Real-time quotas.** Instruments beyond a source's free real-time quota are shown as delayed.
- **Limited or unavailable microstructure data.** Hong Kong equities do not provide Volume Footprint or Liquidity Heatmap in v0.3.0 (China A shares also do not provide Liquidity Heatmap). Aside from Gate's free full-depth order-book history, free historical order-book data comes from manually starting 1-minute live recording in Market (or connecting a paid source such as Tardis or Databento). Liquidation records and option implied-volatility / Greeks series still have no free source, so indicators that need them are not available yet.

## Other

- **Indicators are Python.** Indicators run as Python scripts on PyneCore. They follow Pine's semantics but are not the Pine language, so TradingView Pine scripts cannot be pasted in and run.
- **Charts per workspace.** A workspace holds at most eight charts.
- **Windows x64 only** for now.
