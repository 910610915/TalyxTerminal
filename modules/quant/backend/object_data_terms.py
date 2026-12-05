"""Instrument trading terms, fee rules, venue construction, and stock session schemas for strategy inputs."""
from __future__ import annotations

import asyncio
import hashlib
import re
from decimal import Decimal

import pyarrow as pa
from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import MarketInstrument

from . import market_inputs as M
from .materials import plain

CAPITAL = 100_000
RAW = {"raw", "not_applicable"}
TERMS_BATCH = 2  # Each dated stock reply carries its full execution history.

# A stock's sessions as the backtest reads them: one row a session, only what the simulated venue uses (`native/stock_execution.conditions`).
# Kept as columns, 559 names' ten years take a few hundred MB in the backtest; one JSON text a stock, parsed whole, took 2.8 GiB.
SESSION_SCHEMA = pa.schema([
    ("instrument", pa.string()),
    ("sessionDate", pa.string()),
    ("openAt", pa.int64()),
    ("closeAt", pa.int64()),
    ("lower", pa.string()),
    ("upper", pa.string()),
    ("priceIncrement", pa.string()),
    ("priceScale", pa.string()),
    ("priceOffset", pa.string()),
    ("priceMaxError", pa.string()),
])


def shared_instrument(record):
    return MarketInstrument.from_wire(record).wire_dict()


def decimals(value):
    return max(0, -Decimal(str(value)).normalize().as_tuple().exponent)


def stock_like(instrument):
    return instrument["assetClass"] in {"equity", "fund"}


def terms_series_for(instrument, series):
    """Stock trading sessions in Market are daily: always request 1d terms for equities even on intraday runs."""
    if stock_like(instrument) and series.get("timeframe") != "1d":
        return M.price_series(instrument, "1d", series.get("adjustment") != "raw")
    return series


async def trading_terms(ctx, instruments, *, selections=None, since=None, until=None, allow_missing_prices=False, index=None, skipped=None, progress=None, windows=None):
    size = 1 if selections is not None else 100
    by_id = {item["instrument"]["instrumentId"]: terms_series_for(item["instrument"], item["series"]) for item in selections} if selections is not None else None
    gate = asyncio.Semaphore(4)
    done = 0

    async def one(batch):
        nonlocal done
        async with gate:
            try:
                args = {"symbols": [item["instrumentId"] for item in batch], "limit": 500}
                if by_id is not None:
                    begin, stop = windows[batch[0]["instrumentId"]] if windows is not None else (since, until)
                    args = {
                        "series": [{"instrumentId": item["instrumentId"], "series": by_id[item["instrumentId"]]} for item in batch],
                        "start": M.timestamp(begin),
                        "end": M.timestamp(stop),
                        "allowMissingPrices": allow_missing_prices,
                    }
                result = plain(await ctx.call("market.instruments.terms", args))
                return await asyncio.to_thread(lambda: [M.stock_times(item) for item in result["items"]])
            except ContractError as error:
                if index is None and skipped is None:
                    raise
                from .index_universe import exclude

                for instrument in batch:
                    if index is not None:
                        exclude(index, instrument["instrumentId"], since, until, "missing_price_evidence", source_reason=error.message)
                    if skipped is not None:
                        skipped.append({"symbol": instrument["displaySymbol"], "reason": error.message, "code": error.code})
                return []
            finally:
                done += len(batch)
                if progress is not None:
                    progress(done)

    tasks = [asyncio.create_task(one(instruments[i:i + size])) for i in range(0, len(instruments), size)]
    try:
        return {item["instrumentId"]: item for batch in await asyncio.gather(*tasks) for item in batch}
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def fees_for(venue, named_terms, account):
    """Each name's maker/taker rate, [fee] in the order of `named_terms` (display symbol, Market trading terms): the account's own when set, else
    Market's for that name (the venue's, or the venue's standard tier: basis market_fee_table). Names on one venue may be charged differently;
    no fee is made up."""
    if account.get("fee"):
        return [account["fee"] for _ in named_terms]
    missing = [f"{name} ({terms['unavailable']['fees']})" for name, terms in named_terms if terms["fees"] is None]
    if missing:
        raise ContractError("unavailable", t("Market has no fees for {missing}. Set the fees in the account settings.", missing=", ".join(missing)), {"venue": venue})
    return [{"maker": terms["fees"]["maker"], "taker": terms["fees"]["taker"]} for _, terms in named_terms]


def one_fee(fees):
    """The fee when every name pays the same, else None (the settings then show no single rate)."""
    return fees[0] if fees and all(fee == fees[0] for fee in fees) else None


def assumed_fees(terms_by_venue, account):
    """The venues whose fee comes from the venue's standard tier, not the venue's own market list ("assumed" in the settings)."""
    if account.get("fee"):
        return []
    return sorted({
        name
        for name, entries in terms_by_venue.items()
        for native, market, _ in entries
        if native["type"] != "equity" and (market["fees"] or {}).get("basis") == "market_fee_table"
    })


def sized(precision_floor, increment, volume_precision):
    """Size precision and increment: the market's own quantity step when it gives one, never finer data than the data carries."""
    if increment is None:
        precision = max(precision_floor, volume_precision)
        return precision, format(Decimal(1).scaleb(-precision), "f")
    inc = Decimal(str(increment)).normalize()
    inc_precision = max(0, -inc.as_tuple().exponent)
    precision = max(inc_precision, volume_precision)
    return precision, format(inc, f".{precision}f")


def _resolve_kind_and_sizing(instrument, market, raw, price_precision, price_increment, volume_precision, quote):
    market_type, asset = instrument["marketType"], instrument["assetClass"]
    if market_type == "swap" and instrument["contractOrientation"] == "linear":
        increment = market["quantityIncrement"]
        if market["quantityUnit"] == "contracts":
            # The venue counts contracts; the simulator sizes in the base asset, in steps of whole contract steps (a step is `quantityIncrement` contracts of `contractMultiplier` base each).
            if increment is None:
                raise ContractError(
                    "invalid_input",
                    t(
                        "{displaySymbol} is quoted in contracts of {contractMultiplier} {base}, but Market gives no contract step ({quantityIncrement}).",
                        displaySymbol=instrument["displaySymbol"],
                        contractMultiplier=market["contractMultiplier"],
                        base=instrument["base"],
                        quantityIncrement=market["unavailable"]["quantityIncrement"],
                    ),
                )
            increment = (Decimal(str(increment)) * Decimal(str(market["contractMultiplier"]))).normalize()
        elif market["quantityUnit"] != "base":
            raise ContractError(
                "invalid_input",
                (
                    t(
                        "{displaySymbol} is quoted in {unit} ({quantityUnit}); the simulator sizes perpetuals in the base asset.",
                        displaySymbol=instrument["displaySymbol"],
                        unit=market["quantityUnit"] or "an unknown unit",
                        quantityUnit=market["unavailable"]["quantityUnit"],
                    )
                    if market["quantityUnit"] is None
                    else t(
                        "{displaySymbol} is quoted in {unit}; the simulator sizes perpetuals in the base asset.",
                        displaySymbol=instrument["displaySymbol"],
                        unit=market["quantityUnit"] or "an unknown unit",
                    )
                ),
            )
        size_precision, size_increment = sized(6, increment, volume_precision)
        return "perpetual", f"{instrument['base']}{quote}-PERP", price_precision, price_increment, size_precision, size_increment, quote
    if market_type == "spot" and asset == "crypto":
        size_precision, size_increment = sized(6, market["quantityIncrement"], volume_precision)
        return "spot", f"{instrument['base']}{quote}", price_precision, price_increment, size_precision, size_increment, quote
    if market_type == "cfd":
        cfd = market.get("cfd")
        if not cfd or cfd.get("chartMode") == "last":
            raise ContractError("invalid_input", t("{displaySymbol}: this MT5 instrument type has no execution terms for backtesting yet.", displaySymbol=instrument["displaySymbol"]))
        from ..native.cfd_execution import unit_size_precision

        digits = int(cfd.get("digits", price_precision))
        price_precision = max(price_precision, digits)
        price_increment = Decimal(str(cfd.get("point"))) if cfd.get("point") else Decimal(1).scaleb(-digits)
        contract_size = float(cfd.get("contractSize") or 100_000.0)
        volume_step = float(cfd.get("volumeStep") or 0.01)
        size_precision, size_increment = unit_size_precision(volume_step, contract_size)
        return "cfd", raw, price_precision, price_increment, size_precision, size_increment, cfd.get("currencyProfit") or quote or "USD"
    if market_type == "spot" and asset in {"equity", "fund"}:
        if "stock" not in market and str(instrument.get("venueId", "")).startswith("mt5:"):
            raise ContractError("invalid_input", t("{displaySymbol}: this MT5 instrument type has no execution terms for backtesting yet.", displaySymbol=instrument["displaySymbol"]))
        if volume_precision:
            raise ContractError("invalid_input", t("{displaySymbol} has fractional share volume; the equity simulator needs whole shares.", displaySymbol=instrument["displaySymbol"]))
        return "equity", raw, price_precision, price_increment, 0, "1", quote
    if str(instrument.get("venueId", "")).startswith("mt5:"):
        raise ContractError("invalid_input", t("{displaySymbol}: this MT5 instrument type has no execution terms for backtesting yet.", displaySymbol=instrument["displaySymbol"]))
    raise ContractError(
        "invalid_input",
        t("{displaySymbol} is a {market_type} {asset}; strategy backtests cover spot, linear perpetual, CFD and equity data.", displaySymbol=instrument["displaySymbol"], market_type=market_type, asset=asset),
    )


def instrument_terms(instrument, frame, market, *, execution_venue=None):
    """Native prices use Market's trading step when known and retain the precision of the observed prices. Sizes follow the market's
    quantity step in the base asset (1e-6 when the market gives none); a perpetual quoted in contracts is sized in base asset steps of
    contracts times Market's contract multiplier. Equities trade whole shares."""
    asset = instrument["assetClass"]
    venue = re.sub(r"[^A-Za-z0-9_]", "_", instrument["venueId"]).upper()
    raw = re.sub(r"[^A-Za-z0-9_-]", "_", instrument["symbol"])
    price_precision = max(M.decimal_scale(pa.array(frame[column])) for column in ("open", "high", "low", "close"))
    if market["priceIncrement"] is None:
        price_increment = Decimal(1).scaleb(-price_precision)
    else:
        price_increment = Decimal(str(market["priceIncrement"]))
        price_precision = max(price_precision, decimals(price_increment))
    volume_precision = M.decimal_scale(pa.array(frame["volume"]))
    quote = instrument.get("quote") or instrument.get("currency")
    kind, symbol, price_precision, price_increment, size_precision, size_increment, quote = _resolve_kind_and_sizing(
        instrument, market, raw, price_precision, price_increment, volume_precision, quote
    )
    if not quote:
        raise ContractError("invalid_input", t("Market gives {displaySymbol} no quote currency.", displaySymbol=instrument["displaySymbol"]))
    tz = (market.get("cfd") or {}).get("timezone") or (market.get("stock") or {}).get("timezone") or instrument.get("timezone") or "UTC"
    cal_id = instrument.get("calendarId") or ""
    default_day_start = "17:00" if (cal_id == "FX_24_5" or (cal_id.startswith("mt5:") and tz == "America/New_York")) else None
    terms = {
        "id": f"{symbol}.{venue}",
        "type": kind,
        "symbol": symbol,
        "currency": quote,
        "pricePrecision": price_precision,
        "sizePrecision": size_precision,
        "priceIncrement": f"{price_increment:.{price_precision}f}",
        "sizeIncrement": size_increment,
        "timezone": tz,
        "dayStart": (market.get("cfd") or {}).get("dayStart") or instrument.get("dayStart") or default_day_start or "00:00",
    }
    if execution_venue is not None:
        terms["symbol"] = f"{symbol}-{venue}-" + hashlib.sha256(instrument["instrumentId"].encode()).hexdigest()[:8]
        venue = execution_venue
        terms["id"] = f"{terms['symbol']}.{venue}"
    if kind == "cfd":
        terms["cfd"] = dict(market["cfd"])
        terms["assetClass"] = asset
        if len(frame):
            terms["referencePrice"] = float(frame["open"].iloc[0])
        if market["cfd"].get("currencyBase"):
            terms["baseCurrency"] = market["cfd"]["currencyBase"]
        elif instrument.get("base"):
            terms["baseCurrency"] = instrument["base"]
    elif kind != "equity":
        terms["baseCurrency"] = instrument["base"]
    if kind == "perpetual":
        terms["settlementCurrency"] = instrument.get("settle") or quote
    if kind == "equity":
        if "stock" not in market:
            raise ContractError("unavailable", t("{displaySymbol}: Market has no verified equity execution conditions", displaySymbol=instrument["displaySymbol"]))
        # the backtest reads no corporate actions (the prices are adjusted); a ten-year history of them was most of the invocation
        terms["stock"] = {key: value for key, value in market["stock"].items() if key != "corporateActions"}
    return terms, venue


def stock_commission(stock, account):
    if account.get("stockCommission") is None:
        return stock["commission"]
    override = {key: None if value is None else str(value) for key, value in account["stockCommission"].items()}
    return {**stock["commission"], **override, "assumption": "User account commission override", "evidence": "Quant account settings"}


def venue_for(terms_by_venue, account, *, execution_mode=None):
    """One simulated venue per source venue; each entry is (native terms, Market trading terms, display symbol). The account fee overrides Market's."""
    venues = []
    for name, entries in terms_by_venue.items():
        terms = [native for native, _, _ in entries]
        for item in terms:
            if item["type"] == "equity":
                item["stockCommission"] = stock_commission(item["stock"], account)
        is_cfd = any(item["type"] == "cfd" for item in terms)
        if is_cfd:
            acct_ccy = account.get("currency") or "USD"
            per_lot = float(account.get("commissionPerLot") or 0.0)
            lev = float(account.get("leverage") or 100)
            oms = "HEDGING" if str(account.get("positionMode") or "hedge").lower() == "hedge" else "NETTING"
            for item in terms:
                if item["type"] == "cfd" and "marginInit" not in item:
                    cfd_spec = item.get("cfd") or {}
                    ref_price = float(item.get("referencePrice") or 0.0)
                    text = None
                    if cfd_spec and ref_price > 0:
                        from ..native.cfd_execution import effective_nautilus_margin_init

                        try:
                            text = str(effective_nautilus_margin_init(cfd_spec, ref_price, leverage=lev, account_currency=acct_ccy))
                        except ValueError:
                            text = None
                    if text is None:
                        from ..native.cfd_execution import fallback_nautilus_margin_init

                        text = fallback_nautilus_margin_init(cfd_spec, leverage=lev)
                    item["marginInit"] = text
                    item["marginMaint"] = text
            venues.append({
                "name": name,
                "accountType": "MARGIN",
                "omsType": oms,
                "balances": [f"{account.get('capital', 10_000)} {acct_ccy}"],
                "baseCurrency": acct_ccy,
                "fees": {"type": "cfd_per_lot", "commissionPerLot": per_lot, "currency": acct_ccy},
                "leverage": lev,
                "marginModel": "standard",
                "liquidityConsumption": False,
                "barExecution": execution_mode == "bars",
            })
            continue
        margin = any(item["type"] == "perpetual" for item in terms)
        currency = terms[0]["currency"]
        traded = [(native, (label, market)) for native, market, label in entries if native["type"] != "equity"]
        for (item, _), fee in zip(traded, fees_for(name, [named for _, named in traded], account), strict=True):
            # Each name its own rate; the risk check estimates a buy's commission from the taker rate.
            item["makerFee"], item["takerFee"] = format(Decimal(str(fee["maker"])), "f"), format(Decimal(str(fee["taker"])), "f")
        venue = {
            "name": name,
            "accountType": "MARGIN" if margin else "CASH",
            "omsType": "NETTING",
            "balances": [f"{account.get('capital', CAPITAL)} {currency}"],
            "baseCurrency": currency if margin else None,
            "fees": {"type": "per_instrument"} if traded else {"type": "instrument_conditions"},
            "leverage": account.get("leverage", 1),
        }
        if not margin:
            venue.pop("baseCurrency")
        venues.append(venue)
    return venues


def session_table(native_id, sessions):
    column = lambda key: [row[key] for row in sessions]
    price_map = lambda key: [row["priceMap"][key] for row in sessions]
    return pa.table(
        {
            "instrument": [native_id] * len(sessions),
            "sessionDate": column("sessionDate"),
            "openAt": column("openAt"),
            "closeAt": column("closeAt"),
            "lower": column("lower"),
            "upper": column("upper"),
            "priceIncrement": column("priceIncrement"),
            "priceScale": price_map("scale"),
            "priceOffset": price_map("offset"),
            "priceMaxError": price_map("maxError"),
        },
        schema=SESSION_SCHEMA,
    )
