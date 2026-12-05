"""Account balance caching, valuation/equity, FX conversion, margin, and lot/affordability sizing collaborators."""
from __future__ import annotations

import math
from decimal import Decimal

from . import import_native


def on_step(strategy, instrument_id, price, buy, kind):
    """Snap `price` onto the price step the venue takes for `instrument_id` now."""
    if price is None:
        return None
    costs = import_native("strategy_costs")
    instrument = strategy.cache.instrument(instrument_id)
    step = (
        strategy._price_steps.at(instrument, strategy.clock.timestamp_ns())
        if strategy._price_steps is not None
        else instrument.price_increment.as_decimal()
    )
    return costs.on_step(instrument, price, step, costs.order_rounding(buy, kind))


def read_cached_balance(strategy, instrument, currency=None):
    """Cached total balance of `instrument`'s venue account in `currency`, invalidated on fills or ledger updates."""
    account = strategy.cache.account_for_venue(instrument.id.venue)
    currency = currency or strategy._account_currency_obj(instrument, account)
    now = strategy.clock.timestamp_ns()
    entries = len(strategy._ledger.entries) if strategy._ledger is not None else 0
    if entries != strategy._entries_seen:
        strategy._entries_seen, strategy._balance_changed = entries, now
    key = (str(instrument.id.venue), str(currency))
    kept = strategy._balances.get(key)
    if kept is None or kept[0] <= strategy._balance_changed:
        bal = account.balance_total(currency)
        if bal is None and getattr(account, "base_currency", None) is not None:
            bal = account.balance_total(account.base_currency)
        kept = (now, float(str(bal.as_decimal())) if bal is not None else 0.0)
        strategy._balances[key] = kept
    return kept[1]


def currency_rate(qmod, strategy, currency):
    """One unit of `currency` in the run's report currency at the latest observed close (1 for the report currency)."""
    import numpy as np
    import pandas as pd

    if currency == qmod._accounts.get("reportCurrency"):
        return 1.0
    if currency not in qmod._rates:
        found = next((item for item in qmod._accounts.get("conversions") or [] if item["currency"] == currency), None)
        if found is None:
            raise ValueError(
                f"equity() adds accounts in {currency} and {qmod._accounts.get('reportCurrency')}; "
                f"the run has no {currency} rate to convert with."
            )
        table = pd.read_parquet(found["path"]).sort_values("time")
        qmod._rates[currency] = (table["time"].astype("int64").to_numpy(), table["close"].astype(float).to_numpy())
    times, closes = qmod._rates[currency]
    index = int(np.searchsorted(times, strategy.clock.timestamp_ns() // 1_000_000, side="right")) - 1
    if index < 0:
        raise ValueError(f"No known {currency} conversion at this simulation time.")
    return float(closes[index])


def compute_affordable(qmod, strategy, instrument_id, price):
    """Largest new position in `instrument_id` the account's free balance pays for at `price`, margin and fees included."""
    instrument = strategy.cache.instrument(instrument_id)
    account = strategy.cache.account_for_venue(instrument.id.venue)
    currency = strategy._account_currency_obj(instrument, account)
    bal = account.balance_free(currency)
    free = float(bal.as_double()) if bal is not None else 0.0
    margin = 1.0 if str(account.account_type).endswith("CASH") else float(getattr(instrument, "margin_init", 0) or 0) or 1.0
    costs = qmod._run_settings.get("costs") or {}
    fee = costs.get("feePct")
    fee = float(fee) / 100 if fee is not None else float((getattr(instrument, "info", None) or {}).get("taker_fee", 0) or 0)
    unit_price = float(price)
    if type(instrument).__name__ == "Cfd":
        unit_price = strategy.amount_in_account_currency(instrument_id, unit_price, ref_price=unit_price)
        comm_per_lot = float(costs.get("commissionPerLot") or qmod._run_settings.get("commissionPerLot") or 0.0)
        if comm_per_lot > 0 and free > 0 and unit_price > 0:
            cs = strategy.contract_size(instrument_id)
            if cs > 0:
                room = 0.01
                unit_cost = unit_price * (1.0 + room) * (margin + fee) + (comm_per_lot / cs)
                return free / unit_cost if unit_cost > 0 else 0.0
    return qmod.fit_size(free, unit_price, margin, fee)


def _open_positions_value(strategy, instrument_id, instrument, currency, *, is_margin):
    quote = strategy.last_quote(instrument_id)
    close = strategy.last_close(instrument_id) if quote is None else None
    if quote is None and close is None:
        return 0.0
    profit_ccy = str((strategy._cfd_spec(instrument_id) or {}).get("currencyProfit") or instrument.quote_currency).upper()
    acct_ccy = str(currency).upper()
    is_cfd = type(instrument).__name__ == "Cfd"
    cfd_fx = import_native("cfd_execution").fx_convert if (is_cfd and profit_ccy != acct_ccy) else None
    subtotal = 0.0
    for position in strategy.cache.positions_open(instrument_id=instrument_id):
        size = float(str(position.signed_qty))
        mark = (quote[0] if size > 0 else quote[1]) if quote is not None else close
        pnl = size * (mark - float(position.avg_px_open)) if is_margin else size * mark
        if cfd_fx is not None:
            pnl = cfd_fx(pnl, profit_ccy, acct_ccy, strategy._cfd_fx_rates(instrument_id, mark))
        subtotal += pnl
    return subtotal


def compute_equity(strategy):
    """Accounts' total value in the first instrument's account/quote currency."""
    first_inst = strategy.cache.instrument(strategy.instrument_ids[0])
    first = strategy._account_currency_obj(first_inst)
    total, venues = 0.0, {}  # venue -> whether its account is a margin account, read once per call
    for instrument_id in strategy.instrument_ids:
        instrument = strategy.cache.instrument(instrument_id)
        venue = instrument.id.venue
        account = strategy.cache.account_for_venue(venue)
        currency = strategy._account_currency_obj(instrument, account)
        value = 0.0
        if venue not in venues:
            venues[venue] = "MARGIN" in str(account.account_type)
            value += strategy._balance(instrument, currency)
        # A margin account's cash does not fall when it buys, so only the open profit or loss counts; a cash account paid for what it holds.
        is_margin = type(instrument).__name__ in ("CryptoPerpetual", "Cfd") or venues[venue]
        value += _open_positions_value(strategy, instrument_id, instrument, currency, is_margin=is_margin)
        total += value if str(currency) == str(first) else value * strategy._rate(str(currency)) / strategy._rate(str(first))
    return total


class SizingMixin:
    """Market data snapshots, CFD specifications, account balance/margin/equity, and lot/affordability sizing methods."""

    def last_quote(self, instrument_id=None):
        """Latest `(bid, ask)` quote tuple for `instrument_id`, or None if no quote has arrived yet."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        tick = self.cache.quote(iid)
        return None if tick is None else (float(tick.bid_price.as_double()), float(tick.ask_price.as_double()))

    def last_bid(self, instrument_id=None):
        q_val = self.last_quote(instrument_id)
        return q_val[0] if q_val is not None else self.last_close(self.instrument_id if instrument_id is None else instrument_id)

    def last_ask(self, instrument_id=None):
        q_val = self.last_quote(instrument_id)
        return q_val[1] if q_val is not None else self.last_close(self.instrument_id if instrument_id is None else instrument_id)

    def _cfd_spec(self, instrument_id=None):
        iid = self.instrument_id if instrument_id is None else instrument_id
        inst = self.cache.instrument(iid)
        info = getattr(inst, "info", None) or {}
        return info.get("cfd") if isinstance(info, dict) else None

    def _account_currency_obj(self, instrument, account=None):
        account = account or self.cache.account_for_venue(instrument.id.venue)
        return getattr(account, "base_currency", None) or getattr(instrument, "settlement_currency", None) or instrument.quote_currency

    def account_currency(self, instrument_id=None):
        """Account base / settlement currency code (e.g. 'USD', 'EUR')."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        inst = self.cache.instrument(iid)
        acct = self.cache.account_for_venue(inst.id.venue)
        base = getattr(acct, "base_currency", None)
        if base is not None:
            return str(base)
        return str(getattr(inst, "settlement_currency", None) or inst.quote_currency)

    def balance(self, instrument_id=None):
        """Account total balance in `account_currency()`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        inst = self.cache.instrument(iid)
        acct = self.cache.account_for_venue(inst.id.venue)
        return float(acct.balance_total(self._account_currency_obj(inst, acct)).as_double())

    def margin_used(self, instrument_id=None):
        """Total margin currently locked on the venue account in `account_currency()`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        inst = self.cache.instrument(iid)
        acct = self.cache.account_for_venue(inst.id.venue)
        return float(acct.balance_locked(self._account_currency_obj(inst, acct)).as_double())

    def margin_free(self, instrument_id=None):
        """Free margin available on the venue account in `account_currency()`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        inst = self.cache.instrument(iid)
        acct = self.cache.account_for_venue(inst.id.venue)
        return float(acct.balance_free(self._account_currency_obj(inst, acct)).as_double())

    def contract_size(self, instrument_id=None):
        """Contract size for one lot (e.g. 100,000 for FX, 100 for XAUUSD, 1 for stocks/crypto)."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        spec = self._cfd_spec(iid)
        if spec and spec.get("contractSize"):
            return float(spec["contractSize"])
        inst = self.cache.instrument(iid)
        lot = getattr(inst, "lot_size", None)
        return float(lot.as_double()) if lot is not None else 1.0

    def point(self, instrument_id=None):
        """Minimal price point (e.g. 0.00001 for 5-digit FX, 0.01 for XAUUSD)."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        spec = self._cfd_spec(iid)
        if spec and spec.get("point"):
            return float(spec["point"])
        inst = self.cache.instrument(iid)
        return float(inst.price_increment.as_double())

    def volume_min(self, instrument_id=None):
        """Minimum order volume in lots (or base units for non-CFD)."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        spec = self._cfd_spec(iid)
        if spec and spec.get("volumeMin") is not None:
            return float(spec["volumeMin"])
        inst = self.cache.instrument(iid)
        return float(inst.min_quantity.as_double()) if getattr(inst, "min_quantity", None) is not None else float(inst.size_increment.as_double())

    def volume_step(self, instrument_id=None):
        """Order volume step in lots (or base units for non-CFD)."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        spec = self._cfd_spec(iid)
        if spec and spec.get("volumeStep") is not None:
            return float(spec["volumeStep"])
        inst = self.cache.instrument(iid)
        return float(inst.size_increment.as_double())

    def volume_max(self, instrument_id=None):
        """Maximum order volume in lots (or base units for non-CFD)."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        spec = self._cfd_spec(iid)
        if spec and spec.get("volumeMax") is not None:
            return float(spec["volumeMax"])
        inst = self.cache.instrument(iid)
        return float(inst.max_quantity.as_double()) if getattr(inst, "max_quantity", None) is not None else float("inf")

    def round_lots(self, lots, instrument_id=None):
        """Round requested lots down to `volume_step`, clamped to `[volume_min, volume_max]` (0.0 if below `volume_min`)."""
        vmax = self.volume_max(instrument_id)
        return import_native("cfd_execution").round_lots(
            lots, self.volume_min(instrument_id), self.volume_step(instrument_id), None if not math.isfinite(vmax) else vmax,
        )

    def lots_to_qty(self, lots, instrument_id=None):
        """Convert rounded MT5 lots into a Nautilus `Quantity` (in base units = lots * contract_size), or None if below `volume_min`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        rounded = self.round_lots(lots, iid)
        if rounded <= 0:
            return None
        inst = self.cache.instrument(iid)
        return inst.make_qty(import_native("cfd_execution").lots_to_units(rounded, self.contract_size(iid)), round_down=True)

    def qty_to_lots(self, qty, instrument_id=None):
        """Convert a Nautilus `Quantity` or base unit float into MT5 lots."""
        raw = qty.as_double() if hasattr(qty, "as_double") else float(qty)
        cs = self.contract_size(instrument_id)
        return raw / cs if cs else 0.0

    def _cfd_fx_rates(self, instrument_id=None, price=None):
        rates = {}
        fx_fn = getattr(self._ledger, "_cfd_fx", None) if getattr(self, "_ledger", None) is not None else None
        if fx_fn is not None:
            rates.update(fx_fn(self.clock.timestamp_ns()))
        for other_id in getattr(self, "instrument_ids", ()):
            qt = self.cache.quote(other_id)
            if qt is not None:
                other_inst = self.cache.instrument(other_id)
                if other_inst is not None:
                    rates[str(other_inst.raw_symbol)] = float(qt.bid_price.as_double())
        if instrument_id is not None and price is not None and price > 0:
            spec = self._cfd_spec(instrument_id)
            if spec:
                base_ccy = (spec.get("currencyBase") or "").upper()
                profit_ccy = (spec.get("currencyProfit") or "").upper()
                if base_ccy and profit_ccy:
                    rates.setdefault(f"{base_ccy}{profit_ccy}", float(price))
        return rates

    def amount_in_account_currency(self, instrument_id, amount, *, ref_price=None):
        """Convert a quote/profit-currency amount (price or price distance) of `instrument_id` into `account_currency()`."""
        val = float(amount)
        instrument = self.cache.instrument(instrument_id)
        if instrument is None:
            return val
        account = self.cache.account_for_venue(instrument.id.venue)
        acct_ccy = str(self._account_currency_obj(instrument, account)).upper()
        spec = self._cfd_spec(instrument_id) or {}
        quote_ccy = str(spec.get("currencyProfit") or getattr(instrument, "quote_currency", acct_ccy)).upper()
        if quote_ccy == acct_ccy:
            return val
        if type(instrument).__name__ == "Cfd":
            px = float(ref_price) if ref_price is not None else self.last_close(instrument_id)
            return import_native("cfd_execution").fx_convert(val, quote_ccy, acct_ccy, self._cfd_fx_rates(instrument_id, px))
        return val * self._rate(quote_ccy) / self._rate(acct_ccy)

    def price_in_account_currency(self, instrument_id=None, price=None):
        """Unit price of `instrument_id` (defaults to `last_close`) converted into `account_currency()`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        px = self.last_close(iid) if price is None else float(price)
        if px is None:
            return None
        return self.amount_in_account_currency(iid, px, ref_price=px)

    def margin_per_lot(self, instrument_id=None, price=None, side="buy"):
        """Required initial margin for 1.0 lot at `price` (defaults to current Ask for buy / Bid for sell) in `account_currency()`."""
        iid = self.instrument_id if instrument_id is None else instrument_id
        px = price if price is not None else (self.last_ask(iid) if side.lower() == "buy" else self.last_bid(iid))
        if px is None or px <= 0:
            return 0.0
        spec = self._cfd_spec(iid)
        run_settings = self._qmod._run_settings
        lev = float(run_settings.get("leverage") or (run_settings.get("exchange") or {}).get("leverage") or 1.0)
        if spec:
            fx = self._cfd_fx_rates(iid, float(px))
            return import_native("cfd_execution").calc_margin_per_lot(
                spec, float(px), leverage=lev, account_currency=self.account_currency(iid), fx_rates=fx, side=side,
            )
        inst = self.cache.instrument(iid)
        margin_init = float(getattr(inst, "margin_init", 0) or 0) or (1.0 / lev)
        return self.contract_size(iid) * float(px) * margin_init

    def last_close(self, instrument_id):
        """The close of the newest bar the strategy has seen for this instrument, or latest bid if quote-only, or None."""
        bar_type = next((item for item in self.bar_types if item.instrument_id == instrument_id), None)
        if bar_type is not None:
            bar = self.cache.bar(bar_type)
            if bar is not None:
                return float(bar.close)
        tick = self.cache.quote(instrument_id)
        return None if tick is None else float(tick.bid_price.as_double())

    def position_size(self, instrument_id):
        """What the strategy holds of this instrument in base units: more than zero long, less than zero short."""
        return sum(float(str(position.signed_qty)) for position in self.cache.positions_open(instrument_id=instrument_id))

    def affordable(self, instrument_id, price):
        """Largest new position in this instrument the account's free balance pays for at `price`, margin and fees included."""
        return compute_affordable(self._qmod, self, instrument_id, price)

    def equity(self):
        """Accounts' total value in the first instrument's account/quote currency."""
        return compute_equity(self)

    def _rate(self, currency):
        """One unit of `currency` in the run's report currency at the latest observed close."""
        return currency_rate(self._qmod, self, currency)

    def _balance(self, instrument, currency=None):
        """Total balance of the instrument's venue account in `currency`, cached between fills/ledger updates."""
        return read_cached_balance(self, instrument, currency=currency)

    def _scale_of(self, instrument):
        if self._price_steps is not None:
            return self._price_steps.share_scale(instrument, self.clock.timestamp_ns())
        return Decimal(1)

    @property
    def max_position(self):
        """The largest position as a share of equity in this run's settings (Max position)."""
        return float(self._qmod._run_settings.get("maxPosition", 1))

    @property
    def stop_trigger(self):
        """The price a stop is triggered by in this run's settings (last, mark or index), as a Nautilus TriggerType for stop orders."""
        from nautilus_trader.model import TriggerType

        return {"last": TriggerType.LAST_PRICE, "mark": TriggerType.MARK_PRICE, "index": TriggerType.INDEX_PRICE}[
            (self._qmod._run_settings.get("exchange") or {}).get("stopTrigger", "last")
        ]
