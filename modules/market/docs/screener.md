# Full-Market Screener

## Running Screens (`market.screen`)
- Three modes sharing one engine:
  - `mode: "conditions"` (`effects: ["read"]`): list of structured condition objects `[{field, op, rhs|lo|hi}]`.
  - `mode: "formula"` (`effects: ["read"]`): vectorized expression (DuckDB + NumPy).
  - `mode: "script"` (`effects: ["read", "code"]`): Python script executed in an isolated `screener_worker` subprocess with timeout termination.
- Use `format: "file"` for large match sets (returns Parquet file reference); default `format: "rows"` enforces the 20,000-character AI budget with `nextCursor`.
- Pass `presetId` (e.g. `preset:cn_limit_up`, `preset:cn_margin_net_buy`, `preset:tw_high_yield`, `preset:crypto_highest_funding`) or `screenId` for saved screens.

## Adjustment, Financials & Order Flow
- Technical indicators (`sma`, `ema`, `rma`, `rsi`, `macd`, `macd_signal`, `macd_hist`, `atr`, `bbands`/`bb_mid`/`bb_upper`/`bb_lower`, `stdev`, `change`, `highest`, `lowest`) evaluate on **adjusted** prices (CN `split_dividend`, US/HK/TW `split`, crypto/FX `raw`), aligned `< 1e-6` with Chart Pine built-ins.
- Direct price-level comparisons (`close > 10`) evaluate on **raw** traded prices.
- Cross-sectional ranking: `rank(change(close, 20)) >= 0.90` returns percentile rank in `[0, 1]`.
- **37 Canonical Equity Financials (PIT, `knownAt <= asOf`, decimal ratios/growth e.g. `0.15` = 15%)**:
  - 29 stored fundamentals (`revenue_ttm`, `revenue_q`, `gross_profit_ttm`, `operating_income_ttm`, `ebitda_ttm`, `net_income_ttm`, `net_income_q`, `eps_ttm`, `ocf_ttm`, `fcf_ttm`, `rd_expense_ttm`, `dividends_paid_ttm`, `revenue_yoy`, `net_income_yoy`, `eps_yoy`, `total_assets_mrq`, `total_liabilities_mrq`, `book_value_mrq`, `cash_mrq`, `net_debt_mrq`, `roe_ttm`, `roa_ttm`, `gross_margin_ttm`, `net_margin_ttm`, `operating_margin_ttm`, `rd_to_revenue_ttm`, `debt_to_assets`, `debt_to_equity`, `current_ratio`) + 8 dynamic valuations (`market_cap`, `pe_ttm`, `pb_mrq`, `ps_ttm`, `pcf_ttm`, `ev_ebitda`, `fcf_yield`, `dividend_yield`).
  - `pe`, `pb`, `dy` are **live-quote-only** (not historical PIT; TW official `dy` from TWSE/TPEx is in percent, e.g. `dy >= 5` for 5%+ yield). Crypto `market_cap` continues to use live snapshots.
  - `pitMode`: historical `asOf` screens default to `"strict"` (real filing timestamps: US SEC EDGAR / Sharadar, CN Tushare / BaoStock); live screens (`asOf` omitted) default to `"statutory_lag"` (allows Eastmoney F10 statutory deadlines for CN and non-PIT shares for HK/TW). Pass explicit `pitMode: "strict" | "statutory_lag"` to override.
  - Missing local financials stay `NaN` in `market.screen`; download first via `market.fetch` (`data: [{"kind": "financials"}, {"kind": "shares"}]`, optional `pitMode`) or inspect via `market.read_research` (`scope: "standard"|"raw"|"all"`, `includePrior: true`, 60s `fill_too_large` guard on `fill: "await"`).
- Order-flow columns: `buyVolume`, `sellVolume`, `delta`, and streaming `poc` (computed on-the-fly from stored trades).

## Python Screen Scripts
Saved scripts live in `<userDir>/screens/<id>.py` with a top static literal header parsed via `ast.literal_eval`:
```python
SCREEN = {"lookback_days": 90, "fields": ["open", "high", "low", "close", "volume", "roe_ttm"], "adjusted": True}

def screen(m):
    # Vectorized: m.close is (N, T) float64, m.ta.sma(m.close, 200), m.financials["roe_ttm"]
    # Or stateful per instrument: for s in m.instruments: s.close, s.low, s.volume, s.symbol
    return [s for s in m.instruments if len(s.close) >= 20 and s.close[-1] > s.close[-20:].mean()]
```
- Only fields declared in `SCREEN["fields"]` are populated on `m` / `s` (for example, include `"raw_close"` if accessing `s.raw_close`; `s.close` is adjusted when `adjusted: True`).
- Save via `market.write_screen {operation: {op: "save_script", name, scope, script}}`.
- Missing history `<= 60s` auto-fills when `fill: "auto"`; `> 60s` evaluates stored subset and returns `missingHistory`.
