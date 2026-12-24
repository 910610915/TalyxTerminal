"""Market's canonical codes and each source's spelling of them."""

from __future__ import annotations

import re

from talyx_sdk.i18n import t

from .common import MarketError

MARKET_CALENDARS = {"US": "XNYS", "CN": "XSHG", "HK": "XHKG", "TW": "XTAI", "FX": "24_7", "COIN": "24_7"}
MARKET_CURRENCIES = {"US": "USD", "CN": "CNY", "HK": "HKD", "TW": "TWD"}


_USD_FX = re.compile(r"^USD([A-Z]{3})=X$")
_HK_INDICES = frozenset({"^HSI", "^HSTECH", "^HSCE"})
_TW_INDICES = frozenset({"^TWII"})


def fx_canonical(code: str) -> str:
    """Normalize USD<CCY>=X (e.g. USDCNY=X, USDJPY=X) to Yahoo's canonical <CCY>=X spelling."""
    match = _USD_FX.fullmatch(code.upper())
    if match and match.group(1) != "USD":
        return f"{match.group(1)}=X"
    return code.upper()


def yahoo_symbol(market: str, code: str) -> str:
    """Market code → Yahoo symbol (BRK.B → BRK-B, ABR$D → ABR-PD, 600519.SH → 600519.SS, 00700.HK → 0700.HK)."""
    if market == "FX":
        return fx_canonical(code)
    if market == "US":
        if code.startswith("^") or code.endswith(("=F", "=X")) or code.upper() == "DX-Y.NYB":
            return code
        match = re.fullmatch(r"([A-Z0-9]+)\$([A-Z]?)", code)
        if match:
            return f"{match.group(1)}-P{match.group(2)}"
        for suffix, yahoo in ((".U", "-UN"), (".W", "-WT"), (".R", "-RI")):
            if code.endswith(suffix):
                return code[: -len(suffix)] + yahoo
        return code.replace(".", "-")
    if market == "CN":
        number, exchange = code.split(".")
        if exchange == "SH":
            return f"{number}.SS"
        if exchange == "SZ":
            return f"{number}.SZ"
        raise MarketError("unsupported", t("Yahoo has no Beijing listings ({code})", code=code), source_id="yfinance")
    if market == "HK":
        if code.startswith("^"):
            return code
        number = code.split(".")[0]
        return (number[1:] if number.startswith("0") else number) + ".HK"
    if market == "TW":
        upper = code.upper()
        if upper == "^TWII":
            return "^TWII"
        if upper == "^TPEX":
            raise MarketError("unsupported", t("Yahoo has no Taiwan TPEx index ({code})", code=code), source_id="yfinance")
        return code
    return code


def market_from_yahoo(symbol: str, exchange: str | None = None) -> tuple[str, str] | None:
    """Yahoo symbol → (market, code), for searches of sources Market has no list for."""
    upper = symbol.upper()
    if upper.endswith(".SS"):
        return "CN", symbol[:-3] + ".SH"
    if upper.endswith(".SZ"):
        return "CN", symbol
    if upper.endswith(".HK"):
        return "HK", symbol[:-3].zfill(5) + ".HK"
    if upper.endswith(".TW") or upper.endswith(".TWO"):
        return "TW", upper
    if upper.endswith("=X"):
        return "FX", fx_canonical(symbol)
    if upper == "DX-Y.NYB":
        return "FX", "DX-Y.NYB"
    if upper in _TW_INDICES:
        return "TW", upper
    if "." in symbol or exchange in {"LSE", "TOR", "GER", "PAR"}:
        return None
    if upper in _HK_INDICES or (symbol.startswith("^") and exchange == "HKG"):
        return "HK", upper
    if symbol.startswith("^") or symbol.endswith("=F"):
        return "US", symbol
    match = re.fullmatch(r"([A-Z0-9]+)-P([A-Z]?)", symbol)
    if match:
        return "US", f"{match.group(1)}${match.group(2)}"
    for yahoo, suffix in (("-UN", ".U"), ("-WT", ".W"), ("-RI", ".R")):
        if symbol.endswith(yahoo):
            return "US", symbol[: -len(yahoo)] + suffix
    return "US", symbol.replace("-", ".")


def cn_code(number: str) -> str:
    """Six-digit A-share number → Market code by exchange prefix (funds: 5 Shanghai, 1 Shenzhen)."""
    if number.startswith(("4", "8", "92")):
        return f"{number}.BJ"
    if number.startswith(("6", "9", "5")):
        return f"{number}.SH"
    if number.startswith(("0", "2", "3", "1")):
        return f"{number}.SZ"
    raise MarketError("invalid_input", t("Unknown A-share number {number}", number=number))


def baostock_code(code: str) -> str:
    number, exchange = code.split(".")
    return f"{exchange.lower()}.{number}"


def tushare_code(code: str) -> str:
    return code


def alpaca_symbol(code: str) -> str:
    # Alpaca writes class shares with a dot (BRK.B), as Market does.
    return code


def market_codes(market: str, code: str) -> list[str]:
    """The codes `market` may hold for a user's spelling of one: Taiwan listings carry their exchange suffix."""
    if market == "TW" and "." not in code and not code.startswith("^"):
        return [f"{code}.TW", f"{code}.TWO"]
    return [code]


def _normalize_for_market(market: str, value: str) -> str:
    """Normalize a code whose market prefix is already known so e.g. TW:006208 never becomes an A-share."""
    if market == "FX" and value.endswith("=X"):
        return fx_canonical(value)
    if market == "CN":
        match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ|SS)", value)
        if match:
            exchange = "SH" if match.group(2) == "SS" else match.group(2)
            return f"{match.group(1)}.{exchange}"
        if re.fullmatch(r"\d{6}", value):
            return cn_code(value)
        return value
    if market == "HK":
        match = re.fullmatch(r"(\d{1,5})\.HK", value)
        if match:
            return match.group(1).zfill(5) + ".HK"
        return value
    return value


def parse_typed(text: str) -> tuple[str | None, str]:
    """User text -> (market or None, code). Handles MARKET:CODE, mt5:<server>:<symbol> and exchange suffixes."""
    raw = text.strip()
    if raw.lower().startswith("mt5:"):
        rest = raw[4:]
        if ":" in rest:
            server, sym = rest.split(":", 1)
            server, sym = server.strip(), sym.strip()
            if server and sym:
                return f"mt5:{server}", sym
    value = raw.upper()
    if ":" in value:
        prefix, rest = value.split(":", 1)
        if prefix in MARKET_CALENDARS:
            return prefix, _normalize_for_market(prefix, rest.strip())
    if value in ("XAUUSD", "XAGUSD"):
        return "FX", value
    if value == "DX-Y.NYB":
        return "FX", "DX-Y.NYB"
    if value.endswith("=X"):
        return "FX", fx_canonical(value)
    match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ|SS)", value)
    if match:
        exchange = "SH" if match.group(2) == "SS" else match.group(2)
        return "CN", f"{match.group(1)}.{exchange}"
    match = re.fullmatch(r"(\d{1,5})\.HK", value)
    if match:
        return "HK", match.group(1).zfill(5) + ".HK"
    match = re.fullmatch(r"([A-Z0-9]{4,8})\.(TW|TWO)", value)
    if match:
        return "TW", value
    if re.fullmatch(r"\d{6}", value):
        return "CN", cn_code(value)
    return None, value
