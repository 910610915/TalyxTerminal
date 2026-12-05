# Full-Market Screener

## Running Screens (`market.screen`)
- Three modes sharing one engine:
  - `mode: "conditions"` (`effects: ["read"]`): list of structured condition objects `[{field, op, rhs|lo|hi}]`.
  - `mode: "formula"` (`effects: ["read"]`): vectorized expression (DuckDB + NumPy).
  - `mode: "script"` (`effects: ["read", "code"]`): Python script executed in an isolated `screener_worker` subprocess with timeout termination.
- Use `format: "file"` for large match sets (returns Parquet file reference); default `format: "rows"` enforces the 20,000-character AI budget with `nextCursor`.
- Pass `presetId` (e.g. `preset:cn_limit_up`, `preset:cn_margin_net_buy`, `preset:crypto_highest_funding`) or `screenId` for saved screens.

## Adjustment, Financials & Order Flow
- Technical indicators (`sma`, `ema`, `rma`, `rsi`, `macd`, `macd_signal`, `macd_hist`, `atr`, `bbands`/`bb_mid`/`bb_upper`/`bb_lower`, `stdev`, `change`, `highest`, `lowest`) evaluate on **adjusted** prices (CN `split_dividend`, US/HK `split`, crypto/FX `raw`), aligned `< 1e-6` with Chart Pine built-ins.
- Direct price-level comparisons (`close > 10`) evaluate on **raw** traded prices.
- Cross-sectional ranking: `rank(change(close, 20)) >= 0.90` returns percentile rank in `[0, 1]`.
- Point-in-time financials (`roe`, `revenue`, `net_income`, `rev_yoy`, `net_yoy`, `eps`, `pe`, `pb`, or exact source concepts) strictly enforce `knownAt <= asOf`.
- Order-flow columns: `buyVolume`, `sellVolume`, `delta`, and streaming `poc` (computed on-the-fly from stored trades).

## Python Screen Scripts
Saved scripts live in `<userDir>/screens/<id>.py` with a top static literal header parsed via `ast.literal_eval`:
```python
SCREEN = {"lookback_days": 90, "fields": ["open", "high", "low", "close", "volume"], "adjusted": True}

def screen(m):
    # Vectorized: m.close is (N, T) float64, m.ta.sma(m.close, 200), m.financials["roe"]
    # Or stateful per instrument: for s in m.instruments: s.close, s.low, s.volume, s.symbol
    return [s for s in m.instruments if len(s.close) >= 20 and s.close[-1] > s.close[-20:].mean()]
```
- Only fields declared in `SCREEN["fields"]` are populated on `m` / `s` (for example, include `"raw_close"` if accessing `s.raw_close`; `s.close` is adjusted when `adjusted: True`).
- Save via `market.write_screen {operation: {op: "save_script", name, scope, script}}`.
- Missing history `<= 60s` auto-fills when `fill: "auto"`; `> 60s` evaluates stored subset and returns `missingHistory`.
