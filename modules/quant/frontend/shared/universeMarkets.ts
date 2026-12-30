/* Single-source-of-truth frontend universe market classification shared by Signal, Strategy, DataSettings, and FundamentalsControls. */
import type { DataSettings } from "../objects";

export const EQUITY_MARKETS = new Set(["CN", "US", "HK", "TW"]);
export const CN_VENUES = new Set(["XSHG", "XSHE", "BJSE", "SSE", "SZSE", "CN", "CN_A"]);
export const HK_VENUES = new Set(["XHKG", "HKEX", "HK"]);
export const TW_VENUES = new Set(["XTAI", "ROCO", "TWSE", "TPEX", "TW"]);
export const NON_EQUITY_ASSET_CLASSES = new Set([
  "crypto",
  "fx",
  "forex",
  "metal",
  "precious_metal",
  "cfd",
  "future",
  "option",
  "index",
  "rate",
  "rates",
]);
export const NON_EQUITY_VENUES = new Set([
  "FX",
  "MT5",
  "BINANCE",
  "OKX",
  "BYBIT",
  "COINBASE",
  "KRAKEN",
  "BITGET",
  "GATE",
  "HUOBI",
  "HTX",
  "KUCOIN",
  "DERIBIT",
  "MEXC",
  "HYPERLIQUID",
  "BITFINEX",
  "CRYPTO",
]);

const PERP_SETTLE_SUFFIXES = [":USDT", ":USD", ":USDC", ":BUSD", ":BTC", ":ETH"];
const PERP_MARKERS = ["-SWAP", "_SWAP", "-PERP", "_PERP", ".PERP", "_SWAP_"];

function looksLikePerpSymbol(raw: string): boolean {
  const up = raw.trim().toUpperCase();
  if (!up) return false;
  const colon = up.indexOf(":");
  const body = colon > 0 && !up.slice(0, colon).includes("/") ? up.slice(colon + 1) : up;
  if (body.includes("/") && PERP_SETTLE_SUFFIXES.some(sfx => body.endsWith(sfx))) return true;
  if (PERP_MARKERS.some(marker => body.includes(marker))) return true;
  return (body.endsWith("SWAP") || body.endsWith("PERP")) && /[-_:]/.test(body);
}

function scopeHasList(scope: unknown): boolean {
  if (!scope || typeof scope !== "object") return false;
  const rec = scope as Record<string, unknown>;
  return Boolean(rec.list || rec.listId);
}

/** Return true only when the universe can contain equities (hidden on pure crypto / FX / CFD universes). */
export function isEquityUniverse(data: DataSettings | undefined, markets?: readonly string[]): boolean {
  if (Array.isArray(markets) && markets.length > 0) {
    return markets.some(m => EQUITY_MARKETS.has(String(m).toUpperCase()));
  }
  if (!data) return false;
  if (data.index || scopeHasList(data)) return true;
  const scope = data.universe === "code" ? data.candidates : data;
  if (!scope) return false;
  if (scope.index || scopeHasList(scope)) return true;
  const syms: readonly unknown[] = Array.isArray(scope.symbols) ? scope.symbols : [];
  if (syms.length === 0) return false;
  return syms.some(entry => {
    if (typeof entry === "string") {
      const upper = entry.trim().toUpperCase();
      if (!upper) return false;
      const prefix = upper.includes(":") ? upper.split(":", 1)[0] : "";
      if (prefix && EQUITY_MARKETS.has(prefix)) return true;
      if (prefix && (NON_EQUITY_VENUES.has(prefix) || prefix.startsWith("MT5"))) return false;
      if (upper.includes("/") || upper.endsWith("=X") || upper.endsWith("=F") || upper.startsWith("^")) return false;
      return true;
    }
    const rec = entry && typeof entry === "object" ? (entry as Record<string, unknown>) : undefined;
    const inst = (rec && typeof rec.instrument === "object" && rec.instrument !== null
      ? rec.instrument
      : rec) as Record<string, unknown> | undefined;
    if (!inst) return false;
    const ac = String(inst.assetClass ?? "").toLowerCase();
    const mt = String(inst.marketType ?? "").toLowerCase();
    const venue = String(inst.venueId ?? "").toUpperCase();
    if (NON_EQUITY_ASSET_CLASSES.has(ac) || mt === "swap" || mt === "cfd" || mt === "future" || mt === "option") {
      return false;
    }
    if (NON_EQUITY_VENUES.has(venue) || venue.startsWith("MT5")) return false;
    return true;
  });
}

export interface SignalUniverseFlags {
  hasPerp: boolean;
  hasCn: boolean;
  hasStampDutyMarket: boolean;
  hasPriceLimitMarket: boolean;
  hasEquity: boolean;
  isPurePerp: boolean;
  isPureCryptoOrFx: boolean;
  resolved: boolean;
}

/** Derive market capability flags for Signal setup, formula picker, and results. */
export function signalUniverseFlags(
  data: DataSettings | undefined,
  markets?: readonly string[],
): SignalUniverseFlags {
  const normMarkets = Array.isArray(markets)
    ? [...new Set(markets.map(m => String(m ?? "").trim().toUpperCase()).filter(Boolean))]
    : [];
  if (normMarkets.length > 0) {
    const hasPerp = normMarkets.includes("CRYPTO_PERP");
    const hasCn = normMarkets.includes("CN");
    const hasHk = normMarkets.includes("HK");
    const hasTw = normMarkets.includes("TW");
    const hasEquity = normMarkets.some(m => EQUITY_MARKETS.has(m));
    const isPurePerp = normMarkets.every(m => m === "CRYPTO_PERP");
    const isPureCryptoOrFx = normMarkets.every(m => m === "CRYPTO_SPOT" || m === "CRYPTO_PERP" || m === "FX" || m === "MT5_CFD");
    return {
      hasPerp,
      hasCn,
      hasStampDutyMarket: hasCn || hasHk || hasTw,
      hasPriceLimitMarket: hasCn || hasTw,
      hasEquity,
      isPurePerp,
      isPureCryptoOrFx,
      resolved: true,
    };
  }
  const unresolved: SignalUniverseFlags = {
    hasPerp: true,
    hasCn: true,
    hasStampDutyMarket: true,
    hasPriceLimitMarket: true,
    hasEquity: true,
    isPurePerp: false,
    isPureCryptoOrFx: false,
    resolved: false,
  };
  if (!data) return unresolved;
  const scope = data.universe === "code" ? data.candidates : data;
  if (!scope || scopeHasList(scope) || (!scope.symbols?.length && !scope.index)) {
    return unresolved;
  }

  let hasPerp = false;
  let hasNonPerp = false;
  let hasCn = false;
  let hasHk = false;
  let hasTw = false;
  let hasEquity = false;
  let hasNonCryptoOrFx = false;
  let count = 0;

  // An index universe in Quant represents equity constituents (e.g. S&P 500, CSI 300, HSI, TAIEX).
  if (scope.index) {
    count += 1;
    hasEquity = true;
    hasNonPerp = true;
    hasNonCryptoOrFx = true;
    const rawIdx: unknown = typeof scope.index === "object" && scope.index !== null && "instrument" in scope.index && scope.index.instrument
      ? scope.index.instrument
      : scope.index;
    const idxRec = rawIdx && typeof rawIdx === "object" ? (rawIdx as Record<string, unknown>) : null;
    const idxSym = typeof rawIdx === "string"
      ? rawIdx.trim().toUpperCase()
      : String(idxRec?.symbol ?? idxRec?.displaySymbol ?? "").trim().toUpperCase();
    const idxVenue = idxRec
      ? String(idxRec.venueId ?? "").trim().toUpperCase()
      : (idxSym.includes(":") ? idxSym.split(":", 1)[0] : "");
    if (CN_VENUES.has(idxVenue) || idxSym.endsWith(".SH") || idxSym.endsWith(".SS") || idxSym.endsWith(".SZ") || idxSym.endsWith(".BJ")) hasCn = true;
    if (HK_VENUES.has(idxVenue) || idxSym.endsWith(".HK") || idxSym === "^HSI" || idxSym === "^HSCE" || idxSym === "^HSTECH") hasHk = true;
    if (TW_VENUES.has(idxVenue) || idxSym.endsWith(".TW") || idxSym.endsWith(".TWO") || idxSym === "^TWII") hasTw = true;
  }

  for (const raw of (scope.symbols ?? []) as readonly unknown[]) {
    if (typeof raw === "string") {
      const up = raw.trim().toUpperCase();
      if (!up) continue;
      count += 1;
      const prefix = up.includes(":") ? up.split(":", 1)[0] : "";
      const isPerp = looksLikePerpSymbol(up);
      if (isPerp) hasPerp = true;
      else hasNonPerp = true;
      if (CN_VENUES.has(prefix) || up.endsWith(".SH") || up.endsWith(".SS") || up.endsWith(".SZ") || up.endsWith(".BJ")) hasCn = true;
      if (HK_VENUES.has(prefix) || up.endsWith(".HK") || up === "^HSI" || up === "^HSCE" || up === "^HSTECH") hasHk = true;
      if (TW_VENUES.has(prefix) || up.endsWith(".TW") || up.endsWith(".TWO") || up === "^TWII") hasTw = true;
      const isCryptoOrFx = Boolean(
        isPerp
        || (prefix && (NON_EQUITY_VENUES.has(prefix) || prefix.startsWith("MT5")))
        || up.includes("/")
        || up.endsWith("=X"),
      );
      if (!isCryptoOrFx) hasNonCryptoOrFx = true;
      if (!isCryptoOrFx && !up.endsWith("=F") && !up.startsWith("^")) hasEquity = true;
      continue;
    }
    const rec = raw && typeof raw === "object" ? (raw as Record<string, unknown>) : null;
    if (!rec) continue;
    const inst = (rec.instrument && typeof rec.instrument === "object" ? rec.instrument : rec) as Record<string, unknown>;
    count += 1;
    const mt = String(inst.marketType ?? "").toLowerCase();
    const ac = String(inst.assetClass ?? "").toLowerCase();
    const venue = String(inst.venueId ?? "").toUpperCase();
    const sym = String(inst.symbol ?? inst.displaySymbol ?? "").toUpperCase();
    const isPerp = mt === "swap" || mt === "perpetual" || mt === "perp" || ac === "crypto_perp" || (!mt && looksLikePerpSymbol(sym));
    if (isPerp) hasPerp = true;
    else hasNonPerp = true;
    if (CN_VENUES.has(venue) || sym.endsWith(".SH") || sym.endsWith(".SS") || sym.endsWith(".SZ") || sym.endsWith(".BJ")) hasCn = true;
    if (HK_VENUES.has(venue) || sym.endsWith(".HK") || sym === "^HSI" || sym === "^HSCE" || sym === "^HSTECH") hasHk = true;
    if (TW_VENUES.has(venue) || sym.endsWith(".TW") || sym.endsWith(".TWO") || sym === "^TWII") hasTw = true;
    const isCryptoOrFx = Boolean(
      isPerp
      || ac === "crypto"
      || ac === "fx"
      || ac === "forex"
      || ac === "precious_metal"
      || ac === "cfd"
      || NON_EQUITY_VENUES.has(venue)
      || venue.startsWith("MT5")
      || sym.includes("/")
      || sym.endsWith("=X"),
    );
    if (!isCryptoOrFx) hasNonCryptoOrFx = true;
    const isNonEquity = NON_EQUITY_ASSET_CLASSES.has(ac) || mt === "swap" || mt === "cfd" || mt === "future" || mt === "option" || isCryptoOrFx;
    if (!isNonEquity) hasEquity = true;
  }
  return {
    hasPerp,
    hasCn,
    hasStampDutyMarket: hasCn || hasHk || hasTw,
    hasPriceLimitMarket: hasCn || hasTw,
    hasEquity,
    isPurePerp: hasPerp && !hasNonPerp,
    isPureCryptoOrFx: !hasNonCryptoOrFx && count > 0,
    resolved: count > 0,
  };
}
