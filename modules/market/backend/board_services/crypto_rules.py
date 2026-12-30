"""Pure crypto filtering rules, asset-class inference, sector labels, and treemap builder."""

from __future__ import annotations

import re
from typing import Any

from talyx_sdk.i18n import mark, t

from ..sp500_constituents import SP500_GICS_SECTOR
from .common import _build_map_groups

_STABLECOIN_BASES: frozenset[str] = frozenset({
    "USDT", "USDC", "FDUSD", "USD1", "USDS", "RLUSD", "RWUSD", "BFUSD", "EURI", "XUSD",
    "EURC", "USDD", "DAI", "TUSD", "PYUSD", "BUSD", "USDP", "USDE", "GUSD", "FRAX",
    "LUSD", "EURS", "EURT", "USTC", "U", "USDG", "USD0", "AUSD", "CUSD", "ZUSD", "SUSD",
    "GHO", "CRVUSD", "AEUR", "TRYB", "IDRT", "BIDR", "VAI", "DUSD", "MUSD", "EUSD",
    "OUSD", "HUSD", "USDJ", "USDK", "USDN", "USDX", "FEI", "MIM", "ALUSD", "DOLA",
    "FLEXUSD", "EUR", "GBP", "AUD", "BRL", "TRY", "ZAR", "PLN", "MXN", "ARS", "RON",
    "UAH", "JPY", "KRW", "NGN", "RUB", "CZK", "CAD", "CHF",
    "XAUT", "PAXG", "KAU", "KAG", "WBTC", "WETH", "WBETH", "BETH", "STETH", "WSTETH",
    "CBETH", "RETH", "MSOL", "JITOSOL", "BNSOL", "WEETH", "EZETH", "WBNB", "WSOL",
    "CBBTC", "TBTC", "LBTC", "FBTC", "SolvBTC", "SOLVBTC",
    "SOXLB", "SOXSB", "NVDAB", "QNTB", "SNXXB", "SNDKB", "NBISB", "KORUB", "TSLAB", "AAPLB",
    "AMZNB", "GOOGLB", "METAB", "MSFTB", "COINB", "MSTRB", "SPYB", "QQQB", "AMDB",
    "PLTRB", "NFLXB", "INTCB", "ANTB", "SPCXB", "BMNRB", "CYPHB", "MUUB", "MVLLB",
    "ARMX", "NVDAX", "TSLAX", "AAPLX", "SPYX", "QQQX",
    "MSTRX", "COINX", "METAX", "GOOGLX", "MSFTX", "AMZNX", "CRCLX", "HOODX",
})

_LEVERAGED_SUFFIX_RE = re.compile(r"(?:[2345][LS]|BULL|BEAR)$")
_LEVERAGED_UPDOWN_RE = re.compile(
    r"^(?:BTC|ETH|BNB|SOL|XRP|ADA|DOGE|DOT|LINK|LTC|EOS|TRX|BCH|UNI|AAVE|SUSHI|FIL|XLM|SXP|YFI|1INCH|AVAX|MATIC|ATOM|NEAR|OP|ARB|PEPE|SHIB|WIF|SUI|TON|APT)(?:UP|DOWN)$"
)
_TOKENIZED_STOCK_RE = re.compile(
    r"^(?:SOXL|SOXS|NVDA|NVDL|NVDX|NVDS|TSLA|TSLL|TSLQ|AAPL|AAPU|MSFT|MSFU|AMZN|AMZU|"
    r"GOOGL|GOOG|GGLL|META|METU|QQQ|TQQQ|SQQQ|SPY|SPCX|IWM|DIA|SMH|ARKK|GLD|SLV|TLT|"
    r"MSTR|MSTU|MSTX|MSTZ|COIN|CONL|AMD|AMDL|PLTR|PLTU|SNDK|SNXX|NBIS|KORU|QNT|NFLX|"
    r"INTC|HOOD|CRCL|ARM|AVGO|ORCL|BABA|JD|PDD|TSM|ANT|BMNR|CYPH|MUU|MVLL|MRVL|"
    r"IBIT|BITX|UVXY|RKLB|HIMS|IONQ|SOFI|RBLX|SNAP|SHOP|SPOT|UBER)[BX]$"
)
_XSTOCKS_PREFIX_RE = re.compile(
    r"^X(?:SOXL|SOXS|NVDA|NVDL|NVDX|NVDS|TSLA|TSLL|TSLQ|AAPL|AAPU|MSFT|MSFU|AMZN|AMZU|"
    r"GOOGL|GOOG|GGLL|META|METU|QQQ|TQQQ|SQQQ|SPY|SPCX|IWM|DIA|SMH|ARKK|GLD|SLV|TLT|"
    r"MSTR|MSTU|MSTX|MSTZ|COIN|CONL|AMD|AMDL|PLTR|PLTU|SNDK|SNXX|NBIS|KORU|QNT|NFLX|"
    r"INTC|HOOD|CRCL|ARM|AVGO|ORCL|BABA|JD|PDD|TSM|ANT|BMNR|CYPH|MUU|MVLL|MRVL|"
    r"IBIT|BITX|UVXY|RKLB|HIMS|IONQ|SOFI|RBLX|SNAP|SHOP|SPOT|UBER|JPM|NKE|WMT|DIS|"
    r"CSCO|CRM|ADBE|IBM|UNH|JNJ|LLY|XOM|CVX|CAT|LMT|RTX|ABNB|DASH|SNOW|NET|CRWD|"
    r"PANW|DDOG|OKLO|SMR|VST|CEG|APP|RDDT)$"
)
_REAL_CRYPTO_BX_WHITELIST: frozenset[str] = frozenset({
    "SHIB", "AVAX", "DYDX", "FLUX", "BEAMX", "POLYX", "PUNDIX", "ALCX", "MBOX",
    "DEXE", "APEX", "BOMB", "BLOB", "CLUB", "CRAB", "NOOB", "VOXEL", "ZRX",
})
_REAL_CRYPTO_X_PREFIX_WHITELIST: frozenset[str] = frozenset({
    "XRP", "XLM", "XMR", "XTZ", "XEC", "XAI", "XPL", "XNO", "XDC", "XEM", "XVG",
    "XVS", "XCN", "XCH", "XPR", "XEN", "XION", "XTER", "XCAD", "XETA", "XAVA",
    "XDEFI", "XDB", "XMON", "XPLA", "XPRT", "XRUNE", "XTAG", "XTM", "XYO", "XYM",
    "XCUR", "XCV", "XED", "XELS", "XHV", "XMARK", "XMX", "XNC", "XNK", "XPAT",
    "XPX", "XRT", "XTP", "XWC", "XWG", "XX",
})
_RSTOCKS_PREFIX_RE = re.compile(
    r"^R(?:SOXL|SOXS|NVDA|NVDL|NVDX|NVDS|TSLA|TSLL|TSLQ|AAPL|AAPU|MSFT|MSFU|AMZN|AMZU|"
    r"GOOGL|GOOG|GGLL|META|METU|QQQ|TQQQ|SQQQ|SPY|SPCX|IWM|DIA|SMH|ARKK|GLD|SLV|TLT|"
    r"MSTR|MSTU|MSTX|MSTZ|COIN|CONL|AMD|AMDL|PLTR|PLTU|SNDK|SNXX|NBIS|KORU|QNT|NFLX|"
    r"INTC|HOOD|CRCL|ARM|AVGO|ORCL|BABA|JD|PDD|TSM|ANT|BMNR|CYPH|MUU|MVLL|MRVL|"
    r"IBIT|BITX|UVXY|RKLB|HIMS|IONQ|SOFI|RBLX|SNAP|SHOP|SPOT|UBER|JPM|NKE|WMT|DIS|"
    r"CSCO|CRM|ADBE|IBM|UNH|JNJ|LLY|XOM|CVX|CAT|LMT|RTX|ABNB|DASH|SNOW|NET|CRWD|"
    r"PANW|DDOG|OKLO|SMR|VST|CEG|APP|RDDT)$"
)
_REAL_CRYPTO_R_PREFIX_WHITELIST: frozenset[str] = frozenset({
    "RUNE", "RNDR", "RENDER", "RSR", "RAY", "RON", "RONIN", "RPL", "ROSE", "REQ",
    "RDNT", "RLC", "REEF", "RAD", "RARE", "RARI", "RVN", "RED", "REZ", "RIF",
    "RACA", "ROOK", "RSS3", "RAMP", "REN", "REP", "RBN", "ROOT", "RLB", "RLY",
    "ROUTE", "RMRK", "RFOX", "RGT", "ROCO", "ROND", "RPLUS",
})
_NON_CRYPTO_ASSET_CLASSES: frozenset[str] = frozenset({
    "tokenized_equity", "equity", "index", "fx", "commodity", "precious_metal", "bond", "fund",
})
_TOKENIZED_EQUITY_INFO_TAGS: frozenset[str] = frozenset({
    "equity", "hk_equity", "hk_stock", "kr_equity", "kr_stock", "us_stock", "us_equity",
    "stock", "stocks", "xstocks", "rstocks", "rwa_stock", "tradfi_stock",
    "tokenized_stock", "tokenized_stocks", "tokenized_equity", "tradfi", "etf",
})
# Unambiguous tokenized-stock / leveraged-ETF perpetual bases (strictly zero overlap with real crypto tickers).
_TOKENIZED_EQUITY_BASES: frozenset[str] = frozenset({
    "SKHYNIX", "SAMSUNG", "SOXL", "SOXS", "TQQQ", "SQQQ",
    "NVDA", "NVDL", "NVDX", "NVDS", "TSLA", "TSLL", "TSLQ",
    "AAPL", "AAPU", "MSFT", "MSFU", "AMZN", "AMZU", "GOOGL", "GOOG", "GGLL",
    "PLTR", "PLTU", "MSTR", "MSTU", "MSTX", "MSTZ", "NFLX", "INTC", "AVGO",
    "AMDL", "TSMC", "ASML", "QQQ", "SPY", "IWM", "SMH", "ARKK", "UVXY",
    "IBIT", "BITX", "CONL", "SNDK", "NBIS", "KORU",
    "XIAOMI", "TENCENT", "BABA", "PDD", "HOOD", "CRCL",
    "NVIDIA", "ANTHROPIC", "SPX500", "NAS100", "USOIL", "UKOIL", "SILVER", "XAU", "XAG",
})

CRYPTO_SECTOR_LABELS: dict[str, str] = {
    "Layer 1": mark("Layer 1"),
    "Layer 2": mark("Layer 2"),
    "DeFi": mark("DeFi"),
    "AI": mark("AI"),
    "Meme": mark("Meme"),
    "RWA": mark("RWA"),
    "Gaming": mark("Gaming"),
    "DePIN": mark("DePIN"),
    "Storage": mark("Storage"),
    "Exchange": mark("Exchange"),
    "Infrastructure": mark("Infrastructure"),
    "Privacy": mark("Privacy"),
    "Payments": mark("Payments"),
    "Other": mark("Other"),
}

_COIN_SECTOR: dict[str, str] = {
    "BTC": "Layer 1", "ETH": "Layer 1", "SOL": "Layer 1", "ADA": "Layer 1", "AVAX": "Layer 1",
    "SUI": "Layer 1", "TON": "Layer 1", "TRX": "Layer 1", "DOT": "Layer 1", "NEAR": "Layer 1",
    "APT": "Layer 1", "ATOM": "Layer 1", "ICP": "Layer 1", "HBAR": "Layer 1", "SEI": "Layer 1",
    "TIA": "Layer 1", "ALGO": "Layer 1", "FTM": "Layer 1", "S": "Layer 1", "INJ": "Layer 1",
    "EGLD": "Layer 1", "FLOW": "Layer 1", "MINA": "Layer 1", "KAVA": "Layer 1", "KAS": "Layer 1",
    "XTZ": "Layer 1", "EOS": "Layer 1", "A": "Layer 1", "NEO": "Layer 1", "VET": "Layer 1",
    "CFX": "Layer 1", "ROSE": "Layer 1", "KSM": "Layer 1", "BERA": "Layer 1", "IP": "Layer 1",
    "ETC": "Layer 1", "BCH": "Layer 1", "LTC": "Layer 1", "QTUM": "Layer 1", "ZIL": "Layer 1",
    "ONE": "Layer 1", "CELO": "Layer 1", "IOTA": "Layer 1", "KAIA": "Layer 1", "MOVE": "Layer 1",
    "INIT": "Layer 1", "HYPE": "Layer 1",
    "ARB": "Layer 2", "OP": "Layer 2", "POL": "Layer 2", "MATIC": "Layer 2", "STRK": "Layer 2",
    "ZK": "Layer 2", "IMX": "Layer 2", "MNT": "Layer 2", "METIS": "Layer 2", "SCR": "Layer 2",
    "STX": "Layer 2", "LRC": "Layer 2", "MANTA": "Layer 2", "BLAST": "Layer 2", "LINEA": "Layer 2",
    "TAIKO": "Layer 2", "MODE": "Layer 2", "ZKJ": "Layer 2", "CELR": "Layer 2", "CTSI": "Layer 2",
    "UNI": "DeFi", "AAVE": "DeFi", "MKR": "DeFi", "SKY": "DeFi", "LDO": "DeFi", "ENA": "DeFi",
    "JUP": "DeFi", "CRV": "DeFi", "PENDLE": "DeFi", "CAKE": "DeFi", "COMP": "DeFi", "SNX": "DeFi",
    "SUSHI": "DeFi", "1INCH": "DeFi", "DYDX": "DeFi", "GMX": "DeFi", "RUNE": "DeFi", "RAY": "DeFi",
    "ORCA": "DeFi", "AERO": "DeFi", "VELODROME": "DeFi", "MORPHO": "DeFi", "ETHFI": "DeFi",
    "EIGEN": "DeFi", "JTO": "DeFi", "KMNO": "DeFi", "DRIFT": "DeFi", "COW": "DeFi", "YFI": "DeFi",
    "BAL": "DeFi", "FXS": "DeFi", "CVX": "DeFi", "RPL": "DeFi", "SSV": "DeFi", "OSMO": "DeFi",
    "SUN": "DeFi", "JST": "DeFi", "LQTY": "DeFi", "RDNT": "DeFi", "LISTA": "DeFi", "THE": "DeFi",
    "TAO": "AI", "FET": "AI", "RENDER": "AI", "RNDR": "AI", "WLD": "AI", "VIRTUAL": "AI",
    "GRT": "AI", "AKT": "AI", "AIOZ": "AI", "IO": "AI", "AIXBT": "AI", "ARKM": "AI",
    "NMR": "AI", "AGIX": "AI", "OCEAN": "AI", "PHB": "AI", "NFP": "AI", "AI": "AI",
    "CGPT": "AI", "COOKIE": "AI", "KAITO": "AI", "SHELL": "AI", "SAHARA": "AI", "GRASS": "AI",
    "DOGE": "Meme", "SHIB": "Meme", "PEPE": "Meme", "WIF": "Meme", "BONK": "Meme", "FLOKI": "Meme",
    "TRUMP": "Meme", "PENGU": "Meme", "POPCAT": "Meme", "MEW": "Meme", "BOME": "Meme",
    "TURBO": "Meme", "NEIRO": "Meme", "PNUT": "Meme", "MEME": "Meme", "PEOPLE": "Meme",
    "ORDI": "Meme", "1000SATS": "Meme", "SATS": "Meme", "DOGS": "Meme", "NOT": "Meme",
    "HMSTR": "Meme", "ACT": "Meme", "MOODENG": "Meme", "FARTCOIN": "Meme", "SPX": "Meme",
    "BRETT": "Meme", "MOG": "Meme", "BABYDOGE": "Meme", "1000PEPE": "Meme", "1000SHIB": "Meme",
    "1000BONK": "Meme", "1000FLOKI": "Meme", "ANIME": "Meme", "MELANIA": "Meme",
    "ONDO": "RWA", "OM": "RWA", "LINK": "RWA", "POLYX": "RWA", "TRU": "RWA", "CFG": "RWA",
    "RSR": "RWA", "PLUME": "RWA", "USUAL": "RWA", "SYRUP": "RWA",
    "AXS": "Gaming", "SAND": "Gaming", "MANA": "Gaming", "GALA": "Gaming", "BEAM": "Gaming",
    "BEAMX": "Gaming", "ILV": "Gaming", "ENJ": "Gaming", "GMT": "Gaming", "APE": "Gaming",
    "RON": "Gaming", "RONIN": "Gaming", "PIXEL": "Gaming", "PORTAL": "Gaming", "XAI": "Gaming",
    "PRIME": "Gaming", "SUPER": "Gaming", "YGG": "Gaming", "BIGTIME": "Gaming", "CHZ": "Gaming",
    "MAGIC": "Gaming", "SLP": "Gaming", "ALICE": "Gaming", "TLM": "Gaming", "DAR": "Gaming",
    "ACE": "Gaming", "BLUR": "Gaming", "ME": "Gaming",
    "HNT": "DePIN", "THETA": "DePIN", "TFUEL": "DePIN", "IOTX": "DePIN", "LPT": "DePIN",
    "JASMY": "DePIN", "ANKR": "DePIN", "FLUX": "DePIN", "GLM": "DePIN", "NOS": "DePIN",
    "HONEY": "DePIN", "MOBILE": "DePIN", "DIMO": "DePIN", "GEOD": "DePIN",
    "FIL": "Storage", "AR": "Storage", "STORJ": "Storage", "SC": "Storage", "BTT": "Storage",
    "HOT": "Storage", "BLZ": "Storage", "WAL": "Storage",
    "BNB": "Exchange", "OKB": "Exchange", "CRO": "Exchange", "BGB": "Exchange", "KCS": "Exchange",
    "GT": "Exchange", "LEO": "Exchange", "HT": "Exchange", "HTX": "Exchange", "MX": "Exchange",
    "WOO": "Exchange", "FTT": "Exchange", "NEXO": "Exchange",
    "PYTH": "Infrastructure", "ZRO": "Infrastructure", "W": "Infrastructure", "AXL": "Infrastructure",
    "ENS": "Infrastructure", "QNT": "Infrastructure", "API3": "Infrastructure", "BAND": "Infrastructure",
    "UMA": "Infrastructure", "TRB": "Infrastructure", "BICO": "Infrastructure", "ALT": "Infrastructure",
    "OMNI": "Infrastructure", "REZ": "Infrastructure", "BB": "Infrastructure", "SAGA": "Infrastructure",
    "RED": "Infrastructure", "LAYER": "Infrastructure", "HYPER": "Infrastructure",
    "XMR": "Privacy", "ZEC": "Privacy", "DASH": "Privacy", "SCRT": "Privacy", "ZEN": "Privacy",
    "DUSK": "Privacy", "NYM": "Privacy", "RAIL": "Privacy",
    "XRP": "Payments", "XLM": "Payments", "XNO": "Payments", "AMP": "Payments", "ACH": "Payments",
    "COTI": "Payments", "REQ": "Payments", "PUNDIX": "Payments", "XEC": "Payments",
}

_QUOTE_PRIORITY = {"USDT": 0, "USD": 1, "USDC": 2}
CRYPTO_MIN_TURNOVER_USD = 500_000.0
CRYPTO_TREEMAP_POWER = 0.65


def is_tokenized_equity_base(
    base: str,
    *,
    asset_class: str | None = None,
) -> bool:
    """True for unambiguous tokenized-equity / leveraged-ETF symbols (never excludes real crypto coins)."""
    if asset_class and str(asset_class).strip().lower() in _NON_CRYPTO_ASSET_CLASSES:
        return True
    b = (base or "").strip().upper()
    if not b:
        return False
    if b in _TOKENIZED_EQUITY_BASES or _TOKENIZED_STOCK_RE.match(b):
        return True
    if len(b) > 5 and b.endswith("STOCK"):
        return True
    if _XSTOCKS_PREFIX_RE.match(b) and b not in _REAL_CRYPTO_X_PREFIX_WHITELIST:
        return True
    return bool(_RSTOCKS_PREFIX_RE.match(b) and b not in _REAL_CRYPTO_R_PREFIX_WHITELIST)


def is_excluded_crypto_base(
    base: str,
    *,
    asset_class: str | None = None,
    known_us_tickers: set[str] | frozenset[str] | None = None,
) -> bool:
    """True for non-crypto assets (tokenized equities), stablecoins, wrapped/pegged tokens, and leveraged tokens."""
    if is_tokenized_equity_base(base, asset_class=asset_class):
        return True
    b = (base or "").strip().upper()
    if not b or b in _STABLECOIN_BASES:
        return True
    if _LEVERAGED_SUFFIX_RE.search(b) or _LEVERAGED_UPDOWN_RE.match(b):
        return True
    if (
        len(b) >= 4 and b[-1] in ("B", "X")
        and b not in _COIN_SECTOR and b not in _REAL_CRYPTO_BX_WHITELIST
    ):
        stem = b[:-1]
        if stem in SP500_GICS_SECTOR or (known_us_tickers and stem in known_us_tickers):
            return True
    if (
        len(b) >= 3 and b[0] == "X"
        and b not in _COIN_SECTOR and b not in _REAL_CRYPTO_X_PREFIX_WHITELIST
    ):
        stem = b[1:]
        if len(stem) >= 2 and (stem in SP500_GICS_SECTOR or (known_us_tickers and stem in known_us_tickers)):
            return True
    if (
        len(b) >= 4 and b[0] == "R"
        and b not in _COIN_SECTOR and b not in _REAL_CRYPTO_R_PREFIX_WHITELIST
    ):
        stem = b[1:]
        if len(stem) >= 2 and (stem in SP500_GICS_SECTOR or (known_us_tickers and stem in known_us_tickers)):
            return True
    return False


def _market_asset_class(market_meta: dict[str, Any] | None) -> str:
    """Infer assetClass from a CCXT market entry's raw metadata when available."""
    if not isinstance(market_meta, dict):
        return "crypto"
    if market_meta.get("assetClass") in _NON_CRYPTO_ASSET_CLASSES:
        return str(market_meta["assetClass"])
    info = market_meta.get("info") if isinstance(market_meta.get("info"), dict) else {}
    inst_cat = str(info.get("instCategory") or "").strip()
    if inst_cat == "3":
        return "tokenized_equity"
    if inst_cat == "4":
        base_ccy = str(market_meta.get("base") or info.get("baseCcy") or "").strip().upper()
        return "precious_metal" if base_ccy in {"XAU", "XAG", "XPT", "XPD", "PAXG", "XAUT"} else "commodity"
    underlying_type = str(info.get("underlyingType") or "").strip().upper()
    if underlying_type in ("EQUITY", "HK_EQUITY"):
        return "tokenized_equity"
    if underlying_type in ("INDEX", "COMMODITY", "FOREX"):
        return {"INDEX": "index", "COMMODITY": "commodity", "FOREX": "fx"}[underlying_type]
    contract_type = str(info.get("contract_type") or "").strip().lower()
    if contract_type in ("stock", "stocks", "equity", "etf", "tradfi", "indices", "metals", "forex", "commodities"):
        return {
            "stock": "tokenized_equity",
            "stocks": "tokenized_equity",
            "equity": "tokenized_equity",
            "etf": "tokenized_equity",
            "tradfi": "tokenized_equity",
            "indices": "index",
            "metals": "precious_metal",
            "forex": "fx",
            "commodities": "commodity",
        }[contract_type]
    for field in (
        "tags", "permissions", "permissionSets", "category", "instFamily",
        "symbolType", "zone", "conceptPlate", "assetType",
    ):
        raw = info.get(field)
        if not raw:
            continue
        flat: list[str] = []
        if isinstance(raw, list):
            for elem in raw:
                if isinstance(elem, list):
                    flat.extend(str(x).strip().lower() for x in elem)
                else:
                    flat.append(str(elem).strip().lower())
        elif isinstance(raw, str):
            flat.append(raw.strip().lower())
        if any(tok in _TOKENIZED_EQUITY_INFO_TAGS or "xstock" in tok or "rstock" in tok for tok in flat):
            return "tokenized_equity"
    return "crypto"


def crypto_sector_for(base: str, *, translate: bool = True) -> str:
    """Return the clean mainstream crypto sector name for a base asset."""
    b = (base or "").strip().upper()
    if b not in _COIN_SECTOR and b.startswith("1000") and len(b) > 4:
        b = b[4:]
    raw = _COIN_SECTOR.get(b, "Other")
    return t(CRYPTO_SECTOR_LABELS[raw]) if translate else raw


def clean_crypto_rows(
    rows: list[dict[str, Any]],
    *,
    min_turnover: float = CRYPTO_MIN_TURNOVER_USD,
    translate_sectors: bool = True,
    known_us_tickers: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Filter excluded bases, apply min 24h turnover, deduplicate by base currency, and assign mainstream sectors."""
    best_by_base: dict[str, tuple[tuple[int, float], dict[str, Any]]] = {}
    for r in rows:
        base = str(r.get("base") or "").upper()
        asset_cls = r.get("assetClass")
        if not base or is_excluded_crypto_base(base, asset_class=asset_cls, known_us_tickers=known_us_tickers):
            continue
        to = float(r.get("turnover") or 0.0)
        if to < min_turnover:
            continue
        q_prio = _QUOTE_PRIORITY.get(str(r.get("ccy") or "").upper(), 9)
        score = (q_prio, -to)
        prev = best_by_base.get(base)
        if prev is None or score < prev[0]:
            best_by_base[base] = (score, {**r, "industry": crypto_sector_for(base, translate=translate_sectors)})
    cleaned = [entry[1] for entry in best_by_base.values()]
    cleaned.sort(key=lambda r: -(r.get("turnover") or 0.0))
    return cleaned


def build_crypto_map_groups(
    items: list[dict[str, Any]],
    *,
    weight_key: str,
    min_turnover: float = CRYPTO_MIN_TURNOVER_USD,
    known_us_tickers: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Build Crypto treemap grouped by mainstream sector with nonlinear area compression (``val ** 0.65``)."""
    cleaned = clean_crypto_rows(
        items,
        min_turnover=min_turnover,
        translate_sectors=True,
        known_us_tickers=known_us_tickers,
    )
    return _build_map_groups(
        cleaned,
        weight_key=weight_key,
        market="crypto",
        is_crypto=True,
        area_power=CRYPTO_TREEMAP_POWER,
    )
