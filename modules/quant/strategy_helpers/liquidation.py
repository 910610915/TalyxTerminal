"""Perpetual and CFD liquidation stop management, worst-loser stop-out, and entry-bar stop enforcement."""
from __future__ import annotations

from . import import_native


def _is_liquidation_tag(tags) -> bool:
    return any(str(tag) == "exit:liquidation" or str(tag).startswith("LIQUIDATION_") for tag in tags or [])


def _stop_out_breached(equity: float, remaining_margin: float, so_ratio: float) -> bool:
    return equity <= 0.0 or (remaining_margin > 0.0 and equity <= remaining_margin * so_ratio)


def stop_in_entry_bar(qmod, strategy, bar):
    """S-07: when the bar a position opened in already went through its stop, close it now priced at the stop trigger."""
    from nautilus_trader.model import OrderSide

    instrument_id = bar.bar_type.instrument_id
    recent = strategy._recent_bars.setdefault(instrument_id, [])
    recent.append((int(bar.ts_event), float(bar.high), float(bar.low)))
    del recent[:-2]
    for position in strategy.cache.positions_open(instrument_id=instrument_id):
        key = str(position.id) + "@" + str(position.ts_opened)
        opened = next((item for item in recent if item[0] == int(position.ts_opened)), None)
        if key in strategy._stops_checked or opened is None:
            continue
        strategy._stops_checked.add(key)
        is_long = float(str(position.signed_qty)) > 0
        orders = (
            strategy.cache.orders_inflight(instrument_id=instrument_id, strategy_id=strategy.strategy_id)
            + strategy.cache.orders_open(instrument_id=instrument_id, strategy_id=strategy.strategy_id)
        )
        if any(getattr(o, "is_reduce_only", False) and str(o.order_type).rsplit(".", 1)[-1] == "MARKET" and not o.is_closed for o in orders):
            continue
        for order in orders:
            if order.is_closed or getattr(order, "is_pending_cancel", False):
                continue
            tags = [str(tag) for tag in order.tags or []]
            if "exit:liquidation" in tags or str(order.order_type).rsplit(".", 1)[-1] != "STOP_MARKET" or (order.side == OrderSide.SELL) != is_long:
                continue
            trigger = float(order.trigger_price.as_double())
            if opened[2] <= trigger if is_long else opened[1] >= trigger:
                strategy.cancel_order(order.client_order_id)
                close = strategy.order_factory.market(instrument_id, order.side, order.quantity, reduce_only=True, tags=tags)
                qmod._entry_bar_stops[str(close.client_order_id)] = (trigger, opened[0])
                strategy.submit_order(close)
            break


def prune_inflight_cfd_liq(strategy, *, client_order_id=None):
    """Remove terminal/matched orders from the per-position CFD liquidation tracking map."""
    if not strategy._inflight_cfd_liq:
        return
    if client_order_id is not None:
        cid_str = str(client_order_id)
        for key in [k for k, cid in strategy._inflight_cfd_liq.items() if str(cid) == cid_str]:
            strategy._inflight_cfd_liq.pop(key, None)
        return
    for key, cid in list(strategy._inflight_cfd_liq.items()):
        order = strategy.cache.order(cid)
        if order is None or order.is_closed:
            strategy._inflight_cfd_liq.pop(key, None)


def _evaluate_cfd_venue_positions(strategy, open_positions, acct_ccy, lev, cfd_mod):
    pnl_total = 0.0
    sum_pos_margin = 0.0
    evaluated = []
    for iid, inst, pos in open_positions:
        size = float(str(pos.signed_qty))
        if not size:
            continue
        mark = (strategy.last_bid(iid) if size > 0 else strategy.last_ask(iid)) or strategy.last_close(iid)
        if mark is None:
            continue
        mark = float(mark)
        spec = strategy._cfd_spec(iid) or {}
        profit_ccy = str(spec.get("currencyProfit") or inst.quote_currency).upper()
        rates = strategy._cfd_fx_rates(iid, mark)
        pnl = size * (mark - float(pos.avg_px_open))
        if profit_ccy != acct_ccy:
            pnl = cfd_mod.fx_convert(pnl, profit_ccy, acct_ccy, rates)
        pnl_total += pnl
        if spec:
            cs = float(spec.get("contractSize") or strategy.contract_size(iid) or 1.0)
            pos_margin = cfd_mod.calc_margin(
                spec,
                cfd_mod.units_to_lots(abs(size), cs),
                mark,
                leverage=lev,
                account_currency=acct_ccy,
                fx_rates=rates,
                side="buy" if size > 0 else "sell",
            )
        else:
            mi = float(getattr(inst, "margin_maint", 0) or getattr(inst, "margin_init", 0) or 0.0)
            pos_margin = abs(size) * mark * mi
            if profit_ccy != acct_ccy and pos_margin > 0:
                pos_margin = cfd_mod.fx_convert(pos_margin, profit_ccy, acct_ccy, rates)
        sum_pos_margin += pos_margin
        evaluated.append((pnl, pos_margin, iid, inst, pos, size))
    return pnl_total, sum_pos_margin, evaluated


def _cancel_non_liquidation_orders(strategy, entries):
    for iid, _ in entries:
        orders = (
            strategy.cache.orders_inflight(instrument_id=iid, strategy_id=strategy.strategy_id)
            + strategy.cache.orders_open(instrument_id=iid, strategy_id=strategy.strategy_id)
        )
        for order in orders:
            if not _is_liquidation_tag(order.tags):
                strategy.cancel_order(order.client_order_id)


def _collect_inflight_cfd_liq(strategy, entries):
    strategy._prune_inflight_cfd_liq()
    inflight_liq = set(strategy._inflight_cfd_liq.keys())
    for iid, _ in entries:
        orders = (
            strategy.cache.orders_inflight(instrument_id=iid, strategy_id=strategy.strategy_id)
            + strategy.cache.orders_open(instrument_id=iid, strategy_id=strategy.strategy_id)
        )
        for order in orders:
            pos_id = getattr(order, "position_id", None)
            if pos_id is not None and _is_liquidation_tag(order.tags):
                inflight_liq.add(str(pos_id))
    return inflight_liq


def _submit_cfd_stop_out_orders(strategy, evaluated, *, equity, remaining_margin, scale, so_ratio, inflight_liq):
    from nautilus_trader.model import OrderSide

    # Sort by account-currency unrealized PnL ascending (most losing position first).
    evaluated.sort(key=lambda item: item[0])
    for _pnl, pos_margin, iid, inst, pos, size in evaluated:
        if not _stop_out_breached(equity, remaining_margin, so_ratio):
            break
        pos_key = str(pos.id)
        if pos_key in inflight_liq:
            remaining_margin = max(0.0, remaining_margin - pos_margin * scale)
            continue
        if strategy.warming_up():
            continue
        close = strategy.order_factory.market(
            iid,
            OrderSide.SELL if size > 0 else OrderSide.BUY,
            inst.make_qty(abs(size)),
            reduce_only=True,
            tags=["exit:liquidation"],
        )
        strategy._liquidation_orders[iid] = close.client_order_id
        strategy._inflight_cfd_liq[pos_key] = close.client_order_id
        try:
            strategy.submit_order(close, position_id=pos.id)
        except Exception:
            strategy._inflight_cfd_liq.pop(pos_key, None)
            raise
        if pos_key in strategy._inflight_cfd_liq:
            inflight_liq.add(pos_key)
            remaining_margin = max(0.0, remaining_margin - pos_margin * scale)


def sync_cfd_liquidation(qmod, strategy):
    """Pure-Bar CFD stop-out (MT5 rule): liquidate only the worst-losing position(s) until margin level recovers."""
    if not strategy._is_cfd_bars_mode():
        return
    cfds = strategy._cfds()
    if not cfds:
        return
    exchange = qmod._run_settings.get("exchange") or {}
    if exchange.get("liquidation") is False:
        return
    cfd_mod = import_native("cfd_execution")
    lev = float(qmod._run_settings.get("leverage") or exchange.get("leverage") or 1.0)
    by_venue = {}
    for iid in cfds:
        inst = strategy.cache.instrument(iid)
        if inst is not None:
            by_venue.setdefault(inst.id.venue, []).append((iid, inst))
    for venue, entries in by_venue.items():
        open_positions = [(iid, inst, pos) for iid, inst in entries for pos in strategy.cache.positions_open(instrument_id=iid)]
        if not open_positions:
            continue
        account = strategy.cache.account_for_venue(venue)
        currency = strategy._account_currency_obj(entries[0][1], account)
        acct_ccy = str(currency).upper()
        bal = account.balance_total(currency)
        base_equity = float(str(bal.as_decimal())) if bal is not None else 0.0
        maint_money = account.total_maintenance_margin(currency) if account.is_margin_account() else None
        total_margin = float(maint_money.as_double()) if maint_money is not None else 0.0
        pnl_total, sum_pos_margin, evaluated = _evaluate_cfd_venue_positions(strategy, open_positions, acct_ccy, lev, cfd_mod)
        if not evaluated:
            continue
        equity = base_equity + pnl_total
        remaining_margin = total_margin if total_margin > 0.0 else sum_pos_margin
        scale = (remaining_margin / sum_pos_margin) if (total_margin > 0.0 and sum_pos_margin > 0.0) else 1.0
        so_ratio = strategy._cfd_stop_out_ratio()
        if not _stop_out_breached(equity, remaining_margin, so_ratio):
            continue
        _cancel_non_liquidation_orders(strategy, entries)
        inflight_liq = _collect_inflight_cfd_liq(strategy, entries)
        _submit_cfd_stop_out_orders(
            strategy, evaluated, equity=equity, remaining_margin=remaining_margin, scale=scale, so_ratio=so_ratio, inflight_liq=inflight_liq,
        )


def compute_liquidation_price(strategy, instrument_id):
    """Where a leveraged perpetual position is closed out."""
    held = strategy.position_size(instrument_id)
    if not held:
        return None
    maintenance = strategy._maintenance_rate()
    instrument = strategy.cache.instrument(instrument_id)
    equity = strategy._balance(instrument)
    for other in strategy._perpetuals():
        close = strategy.last_close(other)
        if other != instrument_id and close is not None and strategy.cache.instrument(other).id.venue == instrument.id.venue:
            for item in strategy.cache.positions_open(instrument_id=other):
                size = float(str(item.signed_qty))
                equity += size * (close - float(item.avg_px_open)) - maintenance * abs(size) * close
    average = float(strategy.cache.positions_open(instrument_id=instrument_id)[0].avg_px_open)
    price = (average - equity / held) / (1 - maintenance) if held > 0 else (average + equity / -held) / (1 + maintenance)
    return price if price > 0 else None


def venues_under_maintenance(strategy):
    """Venues whose margin account perpetual equity is at or under maintenance margin."""
    maintenance, found = strategy._maintenance_rate(), {}
    for instrument_id in strategy._perpetuals():
        positions = strategy.cache.positions_open(instrument_id=instrument_id)
        instrument = strategy.cache.instrument(instrument_id)
        venue = instrument.id.venue
        if venue not in found:
            found[venue] = [strategy._balance(instrument), 0.0, 0]
        if not positions:
            continue
        close = strategy.last_close(instrument_id)
        for item in positions:
            size = float(str(item.signed_qty))
            found[venue][0] += size * (close - float(item.avg_px_open))
            found[venue][1] += maintenance * abs(size) * close
        found[venue][2] += 1
    strategy._crowded = any(held > 1 for _, _, held in found.values())
    return {venue for venue, (equity, margin, held) in found.items() if held and equity <= margin}


def _has_closing_inflight(strategy, instrument_id, last_px):
    from nautilus_trader.model import OrderSide

    active_orders = (
        strategy.cache.orders_inflight(instrument_id=instrument_id, strategy_id=strategy.strategy_id)
        + strategy.cache.orders_open(instrument_id=instrument_id, strategy_id=strategy.strategy_id)
    )
    for order in active_orders:
        if order.is_closed or getattr(order, "is_pending_cancel", False):
            continue
        if "exit:liquidation" in [str(tag) for tag in order.tags or []]:
            continue
        if not getattr(order, "is_reduce_only", False):
            continue
        kind = str(order.order_type).rsplit(".", 1)[-1]
        if kind == "MARKET":
            return True
        if kind == "STOP_MARKET" and last_px is not None:
            if (order.side == OrderSide.SELL and last_px <= float(order.trigger_price)) or (
                order.side == OrderSide.BUY and last_px >= float(order.trigger_price)
            ):
                return True
    return False


def _submit_perp_market_liquidation(strategy, instrument_id, instrument, mine):
    from nautilus_trader.model import OrderSide

    if mine and str(mine[0].order_type).rsplit(".", 1)[-1] != "MARKET":
        strategy.cancel_order(mine[0].client_order_id)
    elif mine:
        return  # being closed out already
    for position in strategy.cache.positions_open(instrument_id=instrument_id):
        size = float(str(position.signed_qty))
        close = strategy.order_factory.market(
            instrument_id, OrderSide.SELL if size > 0 else OrderSide.BUY, instrument.make_qty(abs(size)),
            reduce_only=True, tags=["exit:liquidation"],
        )
        strategy._liquidation_orders[instrument_id] = close.client_order_id
        strategy.submit_order(close, position_id=position.id)


def _upsert_perp_liquidation_stop(strategy, instrument_id, instrument, mine, price):
    from nautilus_trader.model import OrderSide

    if price is None:
        for order in mine:
            strategy.cancel_order(order.client_order_id)
        return
    held = strategy.position_size(instrument_id)
    target, quantity = strategy.on_step(instrument_id, price, held < 0, "stop"), instrument.make_qty(abs(held))
    if mine:
        current = mine[0]
        if abs(float(current.trigger_price) - float(target)) < float(instrument.price_increment) / 2 and float(current.quantity) == float(quantity):
            return
        if (current.side == OrderSide.SELL) == (held > 0):
            strategy.modify_order(current.client_order_id, quantity=quantity, trigger_price=target)
            return
        strategy.cancel_order(current.client_order_id)
    stop = strategy.order_factory.stop_market(
        instrument_id, OrderSide.SELL if held > 0 else OrderSide.BUY, quantity, target,
        trigger_type=strategy.stop_trigger, reduce_only=True, tags=["exit:liquidation"],
    )
    strategy._liquidation_orders[instrument_id] = stop.client_order_id
    strategy.submit_order(stop)


def sync_liquidation(qmod, strategy):
    """Bring CFD bars stop-out and perpetual liquidation stops in line with open positions and balance."""
    if strategy._is_cfd_bars_mode():
        strategy._sync_cfd_liquidation()
    exchange = qmod._run_settings.get("exchange") or {}
    if not exchange.get("liquidation"):
        return
    under = strategy._under_maintenance()
    perpetuals = strategy._perpetuals()
    orders = {item: strategy.cache.order(strategy._liquidation_orders[item]) for item in perpetuals if item in strategy._liquidation_orders}
    seen = (
        strategy._fills,
        tuple(value for _, value in strategy._balances.values()),
        frozenset(under),
        tuple(order is None or order.is_closed for order in orders.values()),
        strategy.clock.timestamp_ns() if strategy._crowded else None,
    )
    if seen == strategy._liquidation_seen:
        return
    strategy._liquidation_seen = seen
    for instrument_id in perpetuals:
        instrument = strategy.cache.instrument(instrument_id)
        order = orders.get(instrument_id)
        mine = [order] if order is not None and not order.is_closed else []
        if _has_closing_inflight(strategy, instrument_id, strategy.last_close(instrument_id)):
            for existing in mine:
                if str(existing.order_type).rsplit(".", 1)[-1] != "MARKET":
                    strategy.cancel_order(existing.client_order_id)
            continue
        if instrument.id.venue in under:
            _submit_perp_market_liquidation(strategy, instrument_id, instrument, mine)
            continue
        if mine and str(mine[0].order_type).rsplit(".", 1)[-1] == "MARKET":
            continue
        price = strategy.liquidation_price(instrument_id) if exchange.get("positionMode") != "hedge" else None
        _upsert_perp_liquidation_stop(strategy, instrument_id, instrument, mine, price)


class LiquidationMixin:
    """Perpetual and CFD liquidation stop-out and entry-bar stop methods."""

    def _stop_in_entry_bar(self, bar):
        stop_in_entry_bar(self._qmod, self, bar)

    def _maintenance_rate(self):
        return float((self._qmod._run_settings.get("exchange") or {}).get("maintenancePct", 0.5)) / 100

    def _perpetuals(self):
        ids = tuple(self.instrument_ids)
        if self._perpetual_ids[0] != ids:
            self._perpetual_ids = (ids, [item for item in ids if type(self.cache.instrument(item)).__name__ == "CryptoPerpetual"])
        return self._perpetual_ids[1]

    def _cfds(self):
        ids = tuple(self.instrument_ids)
        if self._cfd_ids[0] != ids:
            self._cfd_ids = (ids, [item for item in ids if type(self.cache.instrument(item)).__name__ == "Cfd"])
        return self._cfd_ids[1]

    def _is_cfd_bars_mode(self):
        exchange = self._qmod._run_settings.get("exchange") or {}
        mode = self._qmod._run_settings.get("executionMode") or exchange.get("executionMode")
        return mode == "bars"

    def _cfd_stop_out_ratio(self):
        exchange = self._qmod._run_settings.get("exchange") or {}
        if "maintenancePct" in exchange and exchange["maintenancePct"] is not None:
            return float(exchange["maintenancePct"]) / 100.0
        return 0.5

    def _prune_inflight_cfd_liq(self, *, client_order_id=None):
        prune_inflight_cfd_liq(self, client_order_id=client_order_id)

    def _sync_cfd_liquidation(self):
        sync_cfd_liquidation(self._qmod, self)

    def liquidation_price(self, instrument_id):
        """Where a leveraged perpetual position is closed out."""
        return compute_liquidation_price(self, instrument_id)

    def _under_maintenance(self):
        """The venues whose account, its perpetual positions valued at their last close, has equity at or under its maintenance margin."""
        return venues_under_maintenance(self)

    def _sync_liquidation(self):
        """Liquidation, as a venue does it on one margin account."""
        sync_liquidation(self._qmod, self)
