"""Positions, trades, fills, orders, holdings, costs, and trade-log builders for strategy reports."""
from __future__ import annotations

import json
import math
import sys

import numpy as np
import pandas as pd

from . import i18n
from .figures import Missing, num, reason_of
from .strategy_report_common import (
    AT_END,
    DAY_NS,
    LIQUIDATION_STOP,
    ORDER_TYPES,
    REASONS,
    _is_liquidation_tag,
    clock_ns,
    day_of_ns,
    is_liquidation_stop,
    money,
    ms,
    order_status,
    price_text,
    quantity_text,
)


def collect_native_open_marks(reports, cut_ns):
    """Completed end-of-run open position valuation snapshots keyed by positionId (skipped on stopped runs)."""
    native_open_marks = {}
    if cut_ns is None and isinstance(reports, dict):
        unrealized_table = reports.get("Native position unrealized PnL")
        if isinstance(unrealized_table, pd.DataFrame) and not unrealized_table.empty:
            for snap in unrealized_table.to_dict("records"):
                if snap.get("state") != "completed" or not snap.get("positionId"):
                    continue
                mark_val = snap.get("markPriceNumeric")
                if mark_val is not None and pd.notna(mark_val) and math.isfinite(float(mark_val)):
                    native_open_marks[str(snap["positionId"])] = snap
    return native_open_marks


def open_position_valuation(record, name, pos_id, entry_price, quantity, long, unit_upper, last_ns, native_open_marks, prices):
    """Return `(mark_price, unrealized_pnl_delta, pos_end_ns)` for a position still open at end of run."""
    snap = native_open_marks.get(pos_id) if pos_id else None
    pos_end_ns = last_ns
    if snap is not None:
        mark = float(snap["markPriceNumeric"])
        snap_ts = snap.get("snapshotAtNs") or snap.get("quoteAvailableAtNs")
        if snap_ts is not None and pd.notna(snap_ts):
            pos_end_ns = max(last_ns, int(snap_ts))
        u_val = snap.get("unrealizedPnLNumeric")
        snap_ccy = str(snap.get("currency") or "").upper()
        if u_val is not None and pd.notna(u_val) and math.isfinite(float(u_val)) and (not snap_ccy or snap_ccy == unit_upper):
            return mark, float(u_val), pos_end_ns
        return mark, (mark - entry_price) * float(record.get("quantity") or quantity) * (1 if long else -1), pos_end_ns
    mark = prices.close(name, last_ns)
    if mark is not None:
        return mark, (mark - entry_price) * float(record.get("quantity") or quantity) * (1 if long else -1), pos_end_ns
    return None, 0.0, pos_end_ns


def attribute_position_carry(funding_entries, pos_id, opened, end_ns, unit_upper, rate):
    """Attribute funding/borrow/swap ledger entries to a position (handling NETTING reversal reuse) and convert to quote currency.

    In NETTING mode Nautilus reuses the base position_id across reversals and appends a snapshot UUID to closed
    position_ids (e.g. `<base>-<uuid>`). Whenever both the ledger entry and the position record carry `ts_opened`,
    require them to match even on exact `pos_id`.
    """
    carry_entries = [
        entry for entry in funding_entries
        if (
            entry[3] is None
            or pos_id is None
            or (
                entry[3] == pos_id
                and (entry[5] is None or opened is None or int(entry[5]) == opened)
            )
            or (entry[5] is not None and opened is not None and int(entry[5]) == opened and pos_id.startswith(f"{entry[3]}-"))
        )
        and (opened is None or opened <= entry[0] <= end_ns)
    ]
    native_carry = sum(entry[1] for entry in carry_entries)
    carry = sum(entry[2] for entry in carry_entries)
    quote_carry = 0.0
    for entry in carry_entries:
        entry_ccy = str(entry[4] or "").upper()
        if not entry_ccy or entry_ccy == unit_upper:
            quote_carry += float(entry[1])
        elif rate:
            quote_carry += float(entry[2]) / rate
    return native_carry, carry, quote_carry


def build_trade_rows(report):
    """One row per round trip (a position from open to flat), with its exit reason, costs and how far it went against and for."""
    try:
        positions = report.engine.generate_positions_report()
    except Exception as error:
        raise Missing(f"Nautilus could not report positions: {reason_of(error)}") from error
    if positions is None or positions.empty:
        return []
    orders = {str(order.client_order_id): order for order in report.engine.cache.orders()}
    fills = report.fill_rows()
    cost_by_order = {}
    for row, (spread, impact) in zip(fills, report.order_costs(fills), strict=True):
        item = cost_by_order.setdefault(row["client_order_id"], [0.0, 0.0, 0.0])
        item[0] += spread
        item[1] += impact
        item[2] += row["commission"]
    funding = {}
    for entry in report.ledger.entries:
        if entry["kind"] in ("funding", "borrow", "swap"):
            funding.setdefault(entry["instrument"], []).append(
                (entry["t"], entry["amount"], report.entry_cost(entry), entry.get("position_id"), entry.get("currency"), entry.get("ts_opened"))
            )
    rows, quote_fundings = [], []
    last_ns = report.prices_end()
    native_open_marks = collect_native_open_marks(report.reports, report.cut_ns)
    records = positions.reset_index().to_dict("records")
    for number, record in enumerate(records, 1):
        row, q_fund = _build_single_trade_row(report, number, record, orders, cost_by_order, funding, last_ns, native_open_marks)
        rows.append(row)
        quote_fundings.append(q_fund)
    # S-20: the engine's own positions report has no funding or borrow in its realized P&L (TALYX charges them as cash adjustments): it
    # keeps its columns and gains the carry and the P&L after it, both expressed in the position's quote currency.
    native = report.reports.get("Positions") if isinstance(report.reports, dict) else None
    if isinstance(native, pd.DataFrame) and len(native) == len(rows):
        native["funding"] = quote_fundings
        native["realized_pnl_after_funding"] = [
            None if pd.isna(record.get("ts_closed")) or record.get("ts_closed") in (None, "") else num(money(record.get("realized_pnl")) - (q_fund or 0), 6)
            for record, q_fund in zip(records, quote_fundings, strict=True)
        ]
    return rows


def _build_single_trade_row(report, number, record, orders, cost_by_order, funding, last_ns, native_open_marks):
    name = str(record.get("instrument_id"))
    pos_id = str(record.get("position_id")) if record.get("position_id") not in (None, "") else None
    opened, closed = clock_ns(record.get("ts_opened")), clock_ns(record.get("ts_closed"))
    entry_price = float(record.get("avg_px_open") or 0)
    exit_price = float(record["avg_px_close"]) if closed and record.get("avg_px_close") not in (None, "") and pd.notna(record.get("avg_px_close")) else None
    quantity = float(record.get("peak_qty") or record.get("quantity") or 0)
    long = str(record.get("entry")).upper().endswith("BUY")
    unit = report.instruments[name].get("settlementCurrency") or report.instruments[name]["currency"]
    unit_upper = str(unit).upper()
    pnl = money(record.get("realized_pnl"))
    mark, pos_end_ns = None, last_ns
    if closed is None:
        mark, unrealized_delta, pos_end_ns = open_position_valuation(
            record, name, pos_id, entry_price, quantity, long, unit_upper, last_ns, native_open_marks, report.prices
        )
        pnl += unrealized_delta
    ids = report.position_orders(record)
    spread = sum(cost_by_order.get(item, (0.0, 0.0))[0] for item in ids)
    impact = sum(cost_by_order.get(item, (0.0, 0.0))[1] for item in ids)
    if getattr(report.ledger, "cn_open", False):
        pnl -= sum(sum(cost_by_order[key][:2]) for key in ids if key in report.ledger.separate and key in cost_by_order)
    end_ns = closed or pos_end_ns
    fees = sum(cost_by_order[item][2] for item in ids if item in cost_by_order)
    rate = report.rate(unit, pd.Timestamp(end_ns, unit="ns", tz="UTC"))
    native_carry, carry, quote_carry = attribute_position_carry(funding.get(name, ()), pos_id, opened, end_ns, unit_upper, rate)
    entry_ns = report.moment(record.get("opening_order_id"), opened)
    exit_ns = report.moment(record.get("closing_order_id"), closed) if closed else None
    mae, mfe, bars = report.excursion(name, entry_ns, exit_ns or end_ns, entry_price, long)
    notional = entry_price * quantity
    closing = orders.get(str(record.get("closing_order_id"))) if closed else None
    row = {
        "id": number,
        "instrument": report.display.get(name, name),
        "nativeInstrument": name,
        "side": "Long" if long else "Short",
        "entry": ms(entry_ns),
        "exit": ms(exit_ns),
        "entryPrice": num(entry_price, 10),
        "exitPrice": num(exit_price if exit_price is not None else None, 10),
        "markPrice": num(mark, 10),
        "exitBy": report.exit_reason(closing) if closed else "open at the end",
        "qty": num(quantity, 10),
        "pnl": num(pnl * rate - carry, 6),
        "nativeFunding": num(native_carry, 6),
        "ret": num((pnl * rate - carry) / (notional * rate) if notional and rate else None),
        "fees": num(fees),
        "spread": num(spread),
        "impact": num(impact),
        "funding": num(carry),
        "mae": mae,
        "mfe": mfe,
        "bars": bars,
        "days": num(((exit_ns or end_ns) - entry_ns) / DAY_NS if entry_ns else None, 3),
    }
    return row, num(quote_carry, 6)


def extract_position_orders(record):
    events = record.get("events")
    if isinstance(events, str):
        try:
            events = json.loads(events.replace("'", '"'))
        except ValueError:
            events = []
    ids = {str(item.get("client_order_id")) for item in events or [] if isinstance(item, dict)}
    for key in ("opening_order_id", "closing_order_id"):
        if record.get(key):
            ids.add(str(record[key]))
    return ids


def compute_excursion(prices, name, opened, closed, entry, long):
    """Worst and best move against the entry price while the position was open (a share; MAE is ≤ 0), and the bars it lasted."""
    found = prices.by.get(name)
    if found is None or opened is None or not entry:
        return None, None, None
    start = int(np.searchsorted(found["times"], opened, side="left"))
    stop = int(np.searchsorted(found["times"], closed, side="right"))
    if stop <= start:
        return 0.0, 0.0, 0
    high, low = float(found["high"][start:stop].max()), float(found["low"][start:stop].min())
    if long:
        return num(min(0.0, low / entry - 1)), num(max(0.0, high / entry - 1)), stop - start
    return num(min(0.0, entry / high - 1) if high else None), num(max(0.0, entry / low - 1) if low else None), stop - start


def resolve_exit_reason(order):
    """The exit a person gave (`tags=["exit:<why>"]`, or `self.close(reason=...)`), else what the closing order was."""
    if order is None:
        return "signal"
    for tag in order.tags or []:
        text = str(tag)
        if text.startswith("LIQUIDATION_"):
            return "liquidation"
        if text.startswith("exit:"):
            return text[5:] or "signal"
    kind = str(order.order_type).rsplit(".", 1)[-1]
    return {
        "STOP_MARKET": "stop",
        "STOP_LIMIT": "stop",
        "TRAILING_STOP_MARKET": "trail",
        "TRAILING_STOP_LIMIT": "trail",
        "MARKET_IF_TOUCHED": "target",
        "LIMIT_IF_TOUCHED": "target",
        "LIMIT": "limit",
    }.get(kind, "signal")


def build_fill_rows(report):
    if hasattr(report, "_fills"):
        return report._fills
    try:
        table = report.engine.generate_fills_report()
    except Exception as error:  # C-03: was taken as no fills, so turnover, costs and trades came out as nothing traded
        raise Missing(f"Nautilus could not report the fills: {reason_of(error)}") from error
    rows = []
    if table is not None and not table.empty:
        for record in table.reset_index().to_dict("records"):
            name = str(record["instrument_id"])
            instrument = report.instruments[name]
            quote = instrument["currency"]
            t = report.moment(record["client_order_id"], clock_ns(record["ts_event"]))
            at = pd.Timestamp(t, unit="ns", tz="UTC")
            quote_rate = report.rate(quote, at)
            px, qty = float(record["last_px"]), float(record["last_qty"])
            raw_fee = record.get("commission")
            parts = str(raw_fee).split()
            unit = parts[-1] if len(parts) == 2 else quote
            fee_rate = px * quote_rate if unit == instrument.get("baseCurrency") else report.rate(unit, at)
            rows.append({
                "client_order_id": str(record.get("client_order_id")),
                "instrument": name,
                "side": str(record.get("order_side")),
                "last_qty": qty,
                "last_px": px,
                "quoteRate": quote_rate,
                "notional": abs(qty * px) * quote_rate,
                "t": t,
                "commissionNative": money(raw_fee),
                "commissionCurrency": unit,
                "commission": money(raw_fee) * fee_rate,
            })
    if report.cut_ns is not None:
        rows = [row for row in rows if row["t"] <= report.cut_ns]
    report._fills = rows
    return rows


def build_order_rows(report):
    if hasattr(report, "_orders"):
        return report._orders
    rows = []
    filled_at = {fill["client_order_id"]: ms(fill["t"]) for fill in report.fill_rows()}
    quant_mod = sys.modules.get("talyx_quant")
    rebalance_origins = getattr(quant_mod, "_rebalance_origins", {}) if quant_mod is not None else {}
    for order in report.engine.cache.orders():
        value = order.to_dict()
        identity = str(value.get("client_order_id"))
        reason = None
        for event in order.events():
            detail = event.to_dict()
            kind = str(detail.get("type", ""))
            if kind in ("OrderRejected", "OrderDenied", "OrderModifyRejected", "OrderCancelRejected"):
                reason = str(detail.get("reason") or kind)
            elif kind == "OrderExpired" and reason is None:
                reason = "Expired at its time in force"
        reason = report.ledger.unfilled.get(identity, reason) if value.get("status") != "FILLED" or identity in report.ledger.unfilled else reason
        for needle, words in REASONS:
            if reason and needle in reason:
                reason = words
                break
        status = order_status(value.get("status"), identity in report.ledger.at_end)
        if status == AT_END and reason is None:
            reason = "Still working when the run ended."
        kind = str(value.get("type"))
        price = value.get("avg_px") or value.get("price") or value.get("trigger_price")
        linked = value.get("linked_order_ids") or value.get("parent_order_id") or (
            "liquidation" if any(_is_liquidation_tag(tag) for tag in value.get("tags") or []) else None
        )
        origin_ns = rebalance_origins.get(identity)
        rows.append({
            "id": identity,
            "time": ms(origin_ns if origin_ns is not None else clock_ns(value.get("ts_init"))),
            "instrument": report.display.get(str(value.get("instrument_id")), str(value.get("instrument_id"))),
            "side": "Buy" if str(value.get("side")) == "BUY" else "Sell",
            "type": ORDER_TYPES.get(kind, kind.replace("_", " ").title()),
            "qty": num(value.get("quantity"), 10),
            "filled": num(value.get("filled_qty"), 10),
            "price": num(price, 10),
            "trigger": num(value.get("trigger_price"), 10) if value.get("trigger_price") else None,
            "tif": str(value.get("time_in_force") or ""),
            "status": status,
            "filledAt": filled_at.get(identity),
            "reason": reason,
            "linked": ", ".join(map(str, linked)) if isinstance(linked, list) else (str(linked) if linked else None),
            "tags": [str(tag) for tag in value.get("tags") or []],
        })
    report._orders = rows
    return rows


def build_holdings_by_day(report, days):
    """Signed quantity of each instrument at each day's end, from the fills."""
    fills = report.fill_rows()
    if not fills:
        return pd.DataFrame(index=days)
    table = pd.DataFrame(fills)
    table["signed"] = np.where(table["side"].str.upper().str.endswith("BUY"), table["last_qty"], -table["last_qty"])
    table["at"] = day_of_ns(table["t"].astype("int64").to_numpy())
    change = table.pivot_table(index="at", columns="instrument", values="signed", aggfunc="sum")
    return change.reindex(change.index.union(days)).fillna(0.0).cumsum().reindex(days).ffill().fillna(0.0)


def build_cost_totals(report, fills, equity):
    fees = sum(item["commission"] for item in fills)
    spread_impact = report.order_costs(fills)
    spread = sum(item[0] for item in spread_impact)
    impact = sum(item[1] for item in spread_impact)
    funding = sum(report.entry_cost(entry) for entry in report.ledger.entries if entry["kind"] == "funding")
    borrow = sum(report.entry_cost(entry) for entry in report.ledger.entries if entry["kind"] == "borrow")
    swap = sum(report.entry_cost(entry) for entry in report.ledger.entries if entry["kind"] == "swap")
    incomplete = [
        {"instrument": report.display.get(name, name), "from": ms(gap[0]), "to": ms(gap[1]), "reason": gap[2] if len(gap) > 2 else None}
        for name, gaps in report.ledger.gaps.items()
        for gap in gaps
    ]
    # Each part is written to 6 decimals, and the total and gross are made from the written parts, so the page's own numbers add up.
    parts = [round(value, 6) for value in (fees, spread, impact, funding, borrow, swap)]
    total = sum(parts)
    net = round(float(equity.iloc[-1] - equity.iloc[0]), 6)
    return {
        "fees": parts[0],
        "spread": parts[1],
        "impact": parts[2],
        "funding": parts[3],
        "borrow": parts[4],
        "swap": parts[5],
        "total": num(total),
        "gross": num(net + total),
        "net": num(net),
        "incomplete": incomplete,
        "fundingIncluded": any(entry["kind"] == "funding" for entry in report.ledger.entries) or bool(report.invocation.get("fundingRates")),
    }


def build_daily_costs(report, days, *, include_funding=True):
    fills = report.fill_rows()
    amounts = []
    for row, (spread, impact) in zip(fills, report.order_costs(fills), strict=True):
        amounts.append((row["t"], row["commission"] + spread + impact))
    kinds = ("funding", "borrow", "swap") if include_funding else ("borrow", "swap")
    amounts.extend(
        (entry["t"], report.entry_cost(entry))
        for entry in report.ledger.entries
        if entry["kind"] in kinds
    )
    if not amounts:
        return pd.Series(0.0, index=days)
    table = pd.DataFrame(amounts, columns=["t", "amount"])
    table["at"] = day_of_ns(table["t"].astype("int64").to_numpy())
    return table.groupby("at")["amount"].sum().reindex(days).fillna(0.0)


def build_log_lines(report, trades):
    import talyx_quant as q

    lines = [{**line, "instrument": report.display.get(line["instrument"], line["instrument"])} for line in q._log]
    for order in report.order_rows():
        # An order canceled as the code or TALYX replaced it is routine and has no line; one refused, expired, cut short (halted, volume cap)
        # or still unfilled when the run ended has.
        if order["status"] in ("Rejected", "Expired", AT_END) or order["reason"] and order["status"] != "Filled":
            # The stop TALYX keeps at a position's liquidation price is moved and replaced as the position changes: its own kind, which the log
            # leaves out unless asked for (a filled one is the trade's "Liquidated" line).
            own = is_liquidation_stop(order)
            lines.append({
                "t": order["time"],
                "instrument": order["instrument"],
                "kind": LIQUIDATION_STOP if own else "Not filled",
                "text": f"{order['side']} {quantity_text(order['qty'])} {order['type'].lower()}"
                + (f" at {price_text(order['trigger'])}" if own and order["trigger"] else "")
                + f": {order['reason'] or order['status']}",
            })
    for item in trades:
        lines.append({
            "t": item["entry"],
            "instrument": item["instrument"],
            "kind": "Trade",
            "trade": item["id"],
            "text": i18n.t(
                "{side} {quantity} at {price}",
                side=i18n.t("Long") if item["side"] == "Long" else i18n.t("Short"),
                quantity=quantity_text(item["qty"]),
                price=price_text(item["entryPrice"]),
            ),
        })
        if item["exit"] is not None:
            lines.append({
                "t": item["exit"],
                "instrument": item["instrument"],
                "kind": "Stop" if item["exitBy"] in ("stop", "trail", "liquidation") else "Trade",
                "trade": item["id"],
                "text": (
                    f"Liquidated at {price_text(item['exitPrice'])}, P&L {item['pnl']:.2f}"
                    if item["exitBy"] == "liquidation"
                    else f"Exit ({item['exitBy']}) at {price_text(item['exitPrice'])}, P&L {item['pnl']:.2f}"
                )
                if item["pnl"] is not None
                else f"Exit ({item['exitBy']})",
            })
    funding = [entry for entry in report.ledger.entries if entry["kind"] == "funding"]
    for entry in funding:
        wording = (
            i18n.mark("Funding {rate}%: paid {amount} {currency}")
            if entry["amount"] > 0
            else i18n.mark("Funding {rate}%: received {amount} {currency}")
        )
        lines.append({
            "t": ms(entry["t"]),
            "instrument": report.display.get(entry["instrument"], entry["instrument"]),
            "kind": "Funding",
            "text": i18n.t(wording, rate=f"{entry['rate'] * 100:.4f}", amount=f"{abs(entry['amount']):.2f}", currency=entry["currency"]),
        })
    lines = [line for line in lines if line.get("t") is not None]
    lines.sort(key=lambda line: line["t"])
    return lines
