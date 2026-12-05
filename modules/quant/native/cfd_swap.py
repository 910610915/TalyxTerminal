"""MQL5 overnight CFD swap formulas (modes 0..8), rollover calendar rules, and nightly SimulationModule engine."""
from __future__ import annotations

import sys
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from .cfd_fx import fx_convert
from .cfd_quotes import NS_SECOND
from .cfd_specs import units_to_lots

_repo_root = next((parent for parent in Path(__file__).resolve().parents if (parent / "vocabulary").is_dir()), None)
if _repo_root is not None and str(_repo_root) not in sys.path:
    sys.path.append(str(_repo_root))

from vocabulary.trading_day import trading_day, trading_day_start_utc  # noqa: E402

# MQL5 ENUM_SYMBOL_SWAP_MODE
SWAP_DISABLED = 0
SWAP_POINTS = 1
SWAP_CURRENCY_SYMBOL = 2
SWAP_CURRENCY_MARGIN = 3
SWAP_CURRENCY_DEPOSIT = 4
SWAP_INTEREST_CURRENT = 5
SWAP_INTEREST_OPEN = 6
SWAP_REOPEN_CURRENT = 7
SWAP_REOPEN_BID = 8


def mql5_weekday(day) -> int:
    """Convert Python `date.weekday()` (Mon=0..Sun=6) to MQL5 `ENUM_DAY_OF_WEEK` (Sun=0, Mon=1..Sat=6)."""
    return (day.weekday() + 1) % 7


def rollover_nights(prev_day, curr_day, swap_rollover3days: int = 3) -> int:
    """Count total swap night multiples accrued when holding across server midnight from `prev_day` to `curr_day`.

    - Intraday (`curr_day <= prev_day`): 0 nights.
    - Each weekday `d` in `[prev_day, curr_day)` whose server midnight was crossed adds 3 if `mql5_weekday(d) == swap_rollover3days`, else 1.
    - Saturday and Sunday do not trigger extra rollovers (covered by the 3x rollover day).
    """
    if curr_day <= prev_day:
        return 0
    nights = 0
    day = prev_day
    while day < curr_day:
        if day.weekday() < 5:  # Mon..Fri
            nights += 3 if mql5_weekday(day) == int(swap_rollover3days) else 1
        day = day + timedelta(days=1)
    return nights


def calc_swap_per_night(
    spec: dict,
    signed_lots: float,
    *,
    current_price: float,
    open_price: float | None = None,
    bid_price: float | None = None,
    account_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
) -> float:
    """Calculate single-night swap cash adjustment in `account_currency` per MQL5 `ENUM_SYMBOL_SWAP_MODE` (modes 0..8).

    Sign convention matches MT5: negative = debit (cost paid by account), positive = credit (income earned by account).
    """
    if signed_lots == 0.0:
        return 0.0
    mode = int(spec.get("swapMode", SWAP_DISABLED))
    if mode == SWAP_DISABLED:
        return 0.0
    swap_val = float(spec.get("swapLong", 0.0) if signed_lots > 0 else spec.get("swapShort", 0.0))
    if swap_val == 0.0:
        return 0.0
    abs_lots = abs(float(signed_lots))
    contract_size = float(spec.get("contractSize", 100_000.0))
    point = float(spec.get("point", 0.00001))
    base_ccy = (spec.get("currencyBase") or "").upper()
    profit_ccy = (spec.get("currencyProfit") or account_currency).upper()
    margin_ccy = (spec.get("currencyMargin") or base_ccy or account_currency).upper()
    acct_ccy = (account_currency or "USD").upper()
    rates = dict(fx_rates or {})
    if base_ccy and profit_ccy and current_price > 0:
        rates.setdefault(f"{base_ccy}{profit_ccy}", float(current_price))

    if mode == SWAP_POINTS:
        return fx_convert(abs_lots * swap_val * point * contract_size, profit_ccy, acct_ccy, rates)
    if mode == SWAP_CURRENCY_SYMBOL:
        return fx_convert(abs_lots * swap_val, base_ccy or profit_ccy, acct_ccy, rates)
    if mode == SWAP_CURRENCY_MARGIN:
        return fx_convert(abs_lots * swap_val, margin_ccy, acct_ccy, rates)
    if mode == SWAP_CURRENCY_DEPOSIT:
        return abs_lots * swap_val
    if mode == SWAP_INTEREST_CURRENT:
        raw_profit = abs_lots * contract_size * float(current_price) * (swap_val / 100.0) / 360.0
        return fx_convert(raw_profit, profit_ccy, acct_ccy, rates)
    if mode == SWAP_INTEREST_OPEN:
        ref = float(open_price if open_price is not None else current_price)
        raw_profit = abs_lots * contract_size * ref * (swap_val / 100.0) / 360.0
        return fx_convert(raw_profit, profit_ccy, acct_ccy, rates)
    if mode in (SWAP_REOPEN_CURRENT, SWAP_REOPEN_BID):
        # Position closed at current/Bid price and reopened at price - sign * swap_val * point.
        _ = bid_price
        return fx_convert(abs_lots * swap_val * point * contract_size, profit_ccy, acct_ccy, rates)
    raise ValueError(f"Unsupported MQL5 swap_mode: {mode}")


def calc_swap(
    spec: dict,
    signed_lots: float,
    prev_day,
    curr_day,
    *,
    current_price: float,
    open_price: float | None = None,
    bid_price: float | None = None,
    account_currency: str = "USD",
    fx_rates: dict[str, float] | None = None,
) -> tuple[float, int]:
    """Calculate total swap cash adjustment and night count between `prev_day` and `curr_day`."""
    nights = rollover_nights(prev_day, curr_day, int(spec.get("swapRollover3Days", 3)))
    if nights == 0:
        return 0.0, 0
    one = calc_swap_per_night(
        spec,
        signed_lots,
        current_price=current_price,
        open_price=open_price,
        bid_price=bid_price,
        account_currency=account_currency,
        fx_rates=fx_rates,
    )
    return one * nights, nights


def _next_boundary_ns(ts_ns: int, tz: str, day_start: str) -> int:
    day = trading_day(ts_ns, timezone=tz, day_start=day_start)
    return int(trading_day_start_utc(day + timedelta(days=1), timezone=tz, day_start=day_start).timestamp() * NS_SECOND)


def _accrue_position_swap(
    position,
    name: str,
    spec: dict,
    cal: tuple[str, str],
    prev_day,
    curr_day,
    ts_int: int,
    *,
    signed_units: float,
    account_currency: str,
    ledger,
    price_lookup,
    fx_lookup,
) -> float:
    cs = float(spec.get("contractSize", 100_000.0))
    signed_lots = units_to_lots(signed_units, cs)
    open_px = float(position.avg_px_open)
    rollover3 = int(spec.get("swapRollover3Days", 3))
    pos_cash = 0.0
    day = prev_day
    while day < curr_day:
        if day.weekday() < 5:
            nights = 3 if mql5_weekday(day) == rollover3 else 1
            roll_ns = int(trading_day_start_utc(day + timedelta(days=1), timezone=cal[0], day_start=cal[1]).timestamp() * NS_SECOND)
            cur_px = price_lookup(name, roll_ns) if price_lookup is not None else None
            if cur_px is None or cur_px <= 0:
                cur_px = open_px
            rates = fx_lookup(roll_ns) if fx_lookup is not None else {}
            one = calc_swap_per_night(
                spec,
                signed_lots,
                current_price=cur_px,
                open_price=open_px,
                bid_price=cur_px,
                account_currency=account_currency,
                fx_rates=rates,
            )
            swap_cash = one * nights
            if abs(swap_cash) > 1e-12:
                pos_cash += swap_cash
                if ledger is not None:
                    ledger.entries.append({
                        "t": ts_int,
                        "instrument": name,
                        "kind": "swap",
                        "amount": -swap_cash,
                        "currency": account_currency,
                        "nights": int(nights),
                        "position_id": str(position.id),
                        "ts_opened": int(position.ts_opened),
                    })
        day = day + timedelta(days=1)
    return pos_cash


def _advance_rollovers(state, cal_keys: list[tuple[str, str]], ts_ns: int) -> None:
    for cal in cal_keys:
        nxt = state._next_by_cal.get(cal)
        if nxt is None or ts_ns >= nxt:
            state._next_by_cal[cal] = _next_boundary_ns(ts_ns, cal[0], cal[1])
    state._min_next_ns = min(state._next_by_cal.values()) if state._next_by_cal else None


def _process_nightly_swap(
    state,
    ts_now,
    positions,
    *,
    specs: dict[str, dict],
    calendars: dict[str, tuple[str, str]],
    cal_keys: list[tuple[str, str]],
    account_currency: str,
    ledger,
    price_lookup,
    fx_lookup,
) -> float | None:
    ts_int = int(ts_now)
    if state._min_next_ns is None:
        _advance_rollovers(state, cal_keys, ts_int)
        return None
    if ts_int < state._min_next_ns:
        return None
    _advance_rollovers(state, cal_keys, ts_int)
    if not positions:
        state._position_days.clear()
        return None
    active_keys = set()
    total_cash = 0.0
    day_cache: dict[tuple[str, str], object] = {}
    for position in positions:
        signed_units = float(position.signed_qty)
        if not signed_units:
            continue
        name = str(position.instrument_id)
        spec = specs.get(name)
        if not spec:
            continue
        # Key by (position_id, ts_opened) so NETTING position reopenings never dedup against closed positions.
        pos_key = (str(position.id), int(position.ts_opened))
        active_keys.add(pos_key)
        cal = calendars.get(name, ("UTC", "00:00"))
        curr_day = day_cache.get(cal)
        if curr_day is None:
            curr_day = trading_day(ts_int, timezone=cal[0], day_start=cal[1])
            day_cache[cal] = curr_day
        prev_day = state._position_days.get(pos_key)
        if prev_day is None:
            prev_day = trading_day(int(position.ts_opened), timezone=cal[0], day_start=cal[1])
        state._position_days[pos_key] = curr_day
        if curr_day <= prev_day:
            continue
        total_cash += _accrue_position_swap(
            position, name, spec, cal, prev_day, curr_day, ts_int,
            signed_units=signed_units, account_currency=account_currency,
            ledger=ledger, price_lookup=price_lookup, fx_lookup=fx_lookup,
        )
    for stale in set(state._position_days) - active_keys:
        state._position_days.pop(stale, None)
    return None if abs(total_cash) <= 1e-12 else total_cash


def cfd_nightly_swap_module(
    specs: dict[str, dict],
    calendars: dict[str, tuple[str, str]],
    account_currency: str,
    ledger,
    price_lookup,
    fx_lookup=None,
):
    """Nautilus `SimulationModule` accruing MQL5 overnight CFD swaps nightly at server rollover.

    Applies nightly cash adjustments directly to the venue account so account equity, free margin,
    stop-out checks, and daily equity snapshots reflect accrued swap in real time. Uses a single
    integer rollover-timestamp guard so non-rollover ticks return immediately with minimal overhead.
    """
    from nautilus_trader.backtest import SimulationModule
    from nautilus_trader.model import Currency, Money

    acct_ccy = Currency.from_str(account_currency)
    cal_keys = sorted({calendars.get(name, ("UTC", "00:00")) for name in specs})

    class CfdNightlySwapModule(SimulationModule):
        def __init__(self):
            super().__init__()
            # (position_id, ts_opened) -> last server trading_day charged (handles NETTING reopenings cleanly)
            self._position_days: dict[tuple[str, int], object] = {}
            self._next_by_cal: dict[tuple[str, str], int] = {}
            self._min_next_ns: int | None = None

        def pre_process(self, data):
            pass

        def process(self, ts_now, ctx):
            total_cash = _process_nightly_swap(
                self, ts_now, ctx.positions,
                specs=specs, calendars=calendars, cal_keys=cal_keys,
                account_currency=account_currency, ledger=ledger,
                price_lookup=price_lookup, fx_lookup=fx_lookup,
            )
            if total_cash is None:
                return None
            return [Money(Decimal(f"{total_cash:.8f}"), acct_ccy)]

        def acknowledge(self, outcomes):
            if ledger is None:
                return
            for outcome in outcomes or ():
                if not outcome.applied:
                    ledger.entries.append({
                        "t": 0, "instrument": None, "kind": "rejected",
                        "amount": 0.0, "currency": account_currency, "error": outcome.error,
                    })

        def log_diagnostics(self):
            pass

        def reset(self):
            self._position_days.clear()
            self._next_by_cal.clear()
            self._min_next_ns = None

    return CfdNightlySwapModule()
