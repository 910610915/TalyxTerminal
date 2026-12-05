"""Verified S&P 500 constituents mapped to the 11 standard GICS sectors.

Used by the US Market board "S&P 500" heatmap so non-S&P 500 foreign ADRs
(TSM, BABA, PDD, HSBC, ASML, SAP, TM, NVS, SHEL, etc.) and malformed tickers
(SPCX, GOOGM, GOOGN, ANT) never leak into the S&P 500 treemap, and every
constituent sits in its exact GICS 11 sector with dynamic EN/ZH localization.
"""

from __future__ import annotations

from talyx_sdk.i18n import mark, t

GICS_SECTORS: tuple[str, ...] = (
    mark("Information Technology"),
    mark("Health Care"),
    mark("Financials"),
    mark("Consumer Discretionary"),
    mark("Communication Services"),
    mark("Industrials"),
    mark("Consumer Staples"),
    mark("Energy"),
    mark("Utilities"),
    mark("Real Estate"),
    mark("Materials"),
)

_BY_SECTOR: dict[str, tuple[str, ...]] = {
    "Information Technology": (
        "AAPL", "ACN", "ADBE", "ADI", "ADSK", "AKAM", "AMAT", "AMD", "ANET", "ANSS",
        "APH", "APP", "AVGO", "CDNS", "CDW", "CIEN", "CRM", "CRWD", "CSCO", "CTSH",
        "DDOG", "DELL", "ENPH", "EPAM", "FFIV", "FICO", "FSLR", "FTNT", "GDDY", "GEN",
        "GLW", "HPE", "HPQ", "IBM", "INTC", "INTU", "IT", "JBL", "JNPR", "KEYS",
        "KLAC", "LRCX", "MCHP", "MPWR", "MSFT", "MSI", "MU", "NOW", "NTAP", "NVDA",
        "NXPI", "ON", "ORCL", "PANW", "PLTR", "PTC", "QCOM", "QRVO", "ROP", "SMCI",
        "SNDK", "SNPS", "STX", "SWKS", "TDY", "TEL", "TER", "TRMB", "TXN", "TYL",
        "VRSN", "WDAY", "WDC", "ZBRA",
    ),
    "Health Care": (
        "A", "ABBV", "ABT", "ALGN", "AMGN", "BAX", "BDX", "BIIB", "BIO", "BMY",
        "BSX", "CAH", "CI", "CNC", "COO", "COR", "CRL", "CVS", "DGX", "DHR",
        "DVA", "DXCM", "ELV", "EW", "GEHC", "GILD", "HCA", "HOLX", "HSIC", "HUM",
        "IDXX", "INCY", "IQV", "ISRG", "JNJ", "LH", "LLY", "MCK", "MDT", "MOH",
        "MRK", "MRNA", "MTD", "PFE", "PODD", "REGN", "RMD", "RVTY", "SOLV", "STE",
        "SYK", "TECH", "TFX", "TMO", "UHS", "UNH", "VRTX", "VTRS", "WAT", "WST",
        "ZBH", "ZTS",
    ),
    "Financials": (
        "ACGL", "AFL", "AIG", "AIZ", "AJG", "ALL", "AMP", "AON", "APO", "ARES",
        "AXP", "BAC", "BEN", "BK", "BLK", "BRK.B", "BRK-B", "BRO", "BX", "C",
        "CB", "CBOE", "CFG", "CINF", "CME", "COF", "COIN", "CPAY", "EG", "ERIE",
        "FDS", "FI", "FIS", "FISV", "FITB", "GL", "GPN", "GS", "HBAN", "HIG",
        "HOOD", "IBKR", "ICE", "IVZ", "JKHY", "JPM", "KEY", "KKR", "L", "MA",
        "MCO", "MET", "MKTX", "MMC", "MS", "MSCI", "MTB", "NDAQ", "NTRS", "PFG",
        "PGR", "PNC", "PRU", "PYPL", "RF", "RJF", "SCHW", "SPGI", "STT", "SYF",
        "TFC", "TROW", "TRV", "USB", "V", "WFC", "WRB", "WTW", "XYZ",
    ),
    "Consumer Discretionary": (
        "ABNB", "AMZN", "APTV", "AZO", "BBY", "BKNG", "BWA", "CCL", "CMG", "CVNA",
        "CZR", "DASH", "DECK", "DHI", "DPZ", "DRI", "EBAY", "ETSY", "EXPE", "F",
        "GM", "GPC", "GRMN", "HAS", "HD", "HLT", "KMX", "LEN", "LKQ", "LOW",
        "LULU", "LVS", "MAR", "MCD", "MGM", "MHK", "NCLH", "NKE", "NVR", "ORLY",
        "PHM", "POOL", "RCL", "RL", "ROST", "SBUX", "TJX", "TPR", "TSCO", "TSLA",
        "ULTA", "WSM", "WYNN", "YUM",
    ),
    "Communication Services": (
        "CHTR", "CMCSA", "DIS", "EA", "FOX", "FOXA", "GOOG", "GOOGL", "IPG", "LYV",
        "META", "MTCH", "NFLX", "NWS", "NWSA", "OMC", "PARA", "PSKY", "T", "TKO",
        "TMUS", "TTD", "TTWO", "VZ", "WBD",
    ),
    "Industrials": (
        "AAL", "ADP", "ALLE", "AME", "AOS", "AXON", "BA", "BLDR", "BR", "CARR",
        "CAT", "CHRW", "CMI", "CPRT", "CSX", "CTAS", "DAL", "DAY", "DE", "DOV",
        "EFX", "EME", "EMR", "ETN", "EXPD", "FAST", "FDX", "FIX", "FTV", "GD",
        "GE", "GEV", "GNRC", "GWW", "HII", "HON", "HUBB", "HWM", "IEX", "IR",
        "ITW", "J", "JBHT", "JCI", "LDOS", "LHX", "LII", "LMT", "LUV", "MAS",
        "MMM", "NDSN", "NOC", "NSC", "ODFL", "OTIS", "PAYC", "PAYX", "PCAR", "PH",
        "PNR", "PWR", "ROK", "ROL", "RSG", "RTX", "SNA", "SWK", "TDG", "TT",
        "TXT", "UAL", "UBER", "UNP", "UPS", "URI", "VLTO", "VRSK", "WAB", "WM",
        "XYL",
    ),
    "Consumer Staples": (
        "ADM", "BF.B", "BF-B", "BG", "CAG", "CHD", "CL", "CLX", "COST", "CPB",
        "DG", "DLTR", "EL", "GIS", "HRL", "HSY", "K", "KDP", "KHC", "KMB",
        "KO", "KR", "KVUE", "LW", "MDLZ", "MKC", "MNST", "MO", "PEP", "PG",
        "PM", "SJM", "STZ", "SYY", "TAP", "TGT", "TSN", "WBA", "WMT",
    ),
    "Energy": (
        "APA", "BKR", "COP", "CTRA", "CVX", "DVN", "EOG", "EQT", "EXE", "FANG",
        "HAL", "HES", "KMI", "MPC", "OKE", "OXY", "PSX", "SLB", "TPL", "TRGP",
        "VLO", "WMB", "XOM",
    ),
    "Utilities": (
        "AEE", "AEP", "AES", "ATO", "AWK", "CEG", "CMS", "CNP", "D", "DTE",
        "DUK", "ED", "EIX", "ES", "ETR", "EVRG", "EXC", "FE", "LNT", "NEE",
        "NI", "NRG", "PCG", "PEG", "PNW", "PPL", "SO", "SRE", "VST", "WEC",
        "XEL",
    ),
    "Real Estate": (
        "AMT", "ARE", "AVB", "BXP", "CBRE", "CCI", "CPT", "CSGP", "DLR", "DOC",
        "EQIX", "EQR", "ESS", "EXR", "FRT", "HST", "INVH", "IRM", "KIM", "MAA",
        "O", "PLD", "PSA", "REG", "SBAC", "SPG", "UDR", "VICI", "VTR", "WELL",
        "WY",
    ),
    "Materials": (
        "ALB", "AMCR", "APD", "AVY", "BALL", "CE", "CF", "CRH", "CTVA", "DD",
        "DOW", "ECL", "EMN", "FCX", "FMC", "IFF", "IP", "LIN", "LYB", "MLM",
        "MOS", "NEM", "NUE", "PKG", "PPG", "SHW", "STLD", "SW", "VMC",
    ),
}

SP500_GICS_SECTOR: dict[str, str] = {}
for _sector, _tickers in _BY_SECTOR.items():
    for _tk in _tickers:
        SP500_GICS_SECTOR[_tk] = _sector


def normalize_us_ticker(symbol: str) -> str:
    """Normalize US ticker for S&P 500 lookup (handles BRK.B / BRK-B / BRK/B and BF.B / BF-B / BF/B)."""
    s = (symbol or "").strip().upper()
    if s in SP500_GICS_SECTOR:
        return s
    alt = s.replace("-", ".").replace("/", ".")
    if alt in SP500_GICS_SECTOR:
        return alt
    alt2 = s.replace(".", "-").replace("/", "-")
    if alt2 in SP500_GICS_SECTOR:
        return alt2
    return s


SP500_CANONICAL_TICKERS: tuple[str, ...] = tuple(
    dict.fromkeys(
        tk.replace("-", ".") for tk in SP500_GICS_SECTOR if tk not in ("BRK-B", "BF-B")
    )
)

# Secondary share classes of dual-class S&P 500 issuers (drop when primary class is present to avoid 2x market cap).
SP500_DUAL_CLASS_PRIMARY: dict[str, str] = {
    "GOOG": "GOOGL",
    "FOX": "FOXA",
    "NWS": "NWSA",
}


def sp500_gics_sector(symbol: str, *, translate: bool = True) -> str | None:
    """Return the official GICS 11 sector name for an S&P 500 ticker, or None if not an S&P 500 member."""
    key = normalize_us_ticker(symbol)
    raw = SP500_GICS_SECTOR.get(key)
    if raw is None:
        return None
    return t(raw) if translate else raw
