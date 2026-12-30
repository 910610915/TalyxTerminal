/* Live domain types for the Market board (markets, watchlists, screener, events, shared detail). */

export type MarketCode = "CN" | "HK" | "US" | "TW" | "CR" | "FX";
export type InstrumentKind = "equity" | "index" | "fx" | "perp" | "spot";

export interface Session {
  T: number;
  labels: [string, string, string];
  mid?: number;
  roll?: boolean;
  shut?: string;
}

export interface BoardCandle {
  t: string;
  o: number;
  h: number;
  l: number;
  c: number;
  v: number;
}

export interface IntradayPoint {
  t: string;
  c: number;
  v: number;
}

export interface BoardInstrument {
  instrumentId?: string | null;
  symbol?: string;
  name: string;
  shortName?: string;
  code: string;
  market: MarketCode;
  venue?: string;
  kind?: InstrumentKind;
  marketType?: string | null;
  assetClass?: string | null;
  supportsPriceBasis?: boolean;
  ccy?: string;
  last: number | null;
  pct: number | null;
  dp: number;
  prev?: number | null;
  chg?: number | null;
  open?: number | null;
  high?: number | null;
  low?: number | null;
  turnover?: number | null;
  volume?: number | null;
  cap?: number | null;
  marketCap?: number | null;
  fdv?: number | null;
  circulatingSupply?: number | null;
  totalSupply?: number | null;
  attribution?: string | null;
  industry?: string;
  limit?: "up" | "down" | null;
  turnPct?: number | null;
  volRatio?: number | null;
  pe?: number | null;
  pb?: number | null;
  dy?: number | null;
  roe?: number | null;
  revenue?: number | null;
  netIncome?: number | null;
  revYoy?: number | null;
  netYoy?: number | null;
  p5?: number | null;
  p1m?: number | null;
  p3m?: number | null;
  ytd?: number | null;
  p1y?: number | null;
  sym?: boolean;
  crypto?: boolean;
  noCode?: boolean;
  session?: Session;
  where?: string;
  unit?: string;
  isYield?: boolean;
  bp?: number | null;
  big?: boolean;
  delay?: string;
  spread?: number | null;
  funding8h?: number | null;
  fundingAnnual?: number | null;
  nextFunding?: string;
  oi?: number | null;
  oiUsd?: boolean;
  basisPct?: number | null;
  lsRatio?: number | null;
  ratios?: {
    longShortAccountRatio?: number;
    topTraderAccountRatio?: number;
    topTraderPositionRatio?: number;
    takerVolumeRatio?: number;
  } | null;
  longShortAccountRatio?: number | null;
  topTraderAccountRatio?: number | null;
  topTraderPositionRatio?: number | null;
  takerVolumeRatio?: number | null;
  liq24hUsd?: number | null;
  liqLong24hUsd?: number | null;
  liqShort24hUsd?: number | null;
  liqPartialHours?: number | null;
  liqPartialUsd?: number | null;
  liqPartialLongUsd?: number | null;
  liqPartialShortUsd?: number | null;
  globalOiShare?: {
    coin: string;
    venueOiUsd: number;
    globalOiUsd: number;
    share: number;
    sharePct: number;
    venueCount: number;
  } | null;
  financingNetBuy?: number | null;
  financingBalance?: number | null;
  closed?: boolean;
  halted?: boolean;
  volatility?: number | null;
  spark?: number[];
  intradaySpark?: number[];
  dailySpark?: number[];
  intraday?: IntradayPoint[];
}

export interface AvailableListItem {
  id: string;
  name: string;
  section: string;
}

export interface Bucket {
  n: number;
  flat?: boolean;
}

export interface Breadth {
  total: number;
  up: number;
  flat: number;
  down: number;
  buckets: Bucket[];
  edges: string[];
  turnover?: number | null;
  turnoverVsYesterday?: number | null;
}

export interface MapStock {
  name: string;
  code?: string;
  instrumentId?: string | null;
  cap: number;
  rawCap?: number | null;
  turnover?: number | null;
  pct: number;
}

export interface MapGroup {
  name: string;
  cap: number;
  rawCap?: number | null;
  pct: number;
  stocks: MapStock[];
}

export interface BoardSectorRow {
  code: string;
  name: string;
  kind: string;
  last: number | null;
  pct: number;
  turnover: number | null;
  up: number | null;
  down: number | null;
  total: number | null;
  leader: { name: string; code?: string; pct?: number | null } | null;
}

export interface FinancialSummaryRow {
  periodEnd: string;
  periodLabel: string;
  periodScope: "single_quarter" | "cumulative";
  reportedDate: string;
  revenue: number | null;
  revenueYoY: number | null;
  netIncome: number | null;
  netIncomeYoY: number | null;
}

export interface FilingLinkRow {
  id: string;
  date: string;
  title: string;
  provider?: string;
  url?: string | null;
}

export interface BoardEventRow {
  id: string;
  kind: "macro" | "central_bank" | "earnings" | "filing" | "news";
  provider: string;
  title: string;
  summary: string;
  country?: string | null;
  currency?: string | null;
  importance: number;
  time: string;
  timeNs?: number;
  actual?: string | null;
  forecast?: string | null;
  previous?: string | null;
  period?: string | null;
  instrumentId?: string | null;
  symbol?: string | null;
  coin?: string | null;
  url?: string | null;
  meta?: Record<string, unknown>;
}

export interface MarginPoint {
  date: string;
  balance?: number;
  financingBalance?: number | null;
  totalBalance?: number | null;
  sseClose?: number | null;
}

export interface CryptoScopeOption {
  id: string;
  label: string;
  venue: string;
  marketType: "spot" | "swap";
}

export interface CryptoCategoryRow {
  id: string;
  name: string;
  marketCap: number | null;
  change24h: number | null;
  volume24h: number | null;
  topCoins?: string[];
}

export interface CryptoGlobalStats {
  totalMarketCapUsd: number | null;
  totalVolume24hUsd: number | null;
  btcDominance: number | null;
  ethDominance: number | null;
  marketCapChange24h: number | null;
  attribution?: string | null;
}

export interface CryptoAggregateVenueRow {
  venueId: string;
  venueName?: string | null;
  instrumentId?: string | null;
  symbol?: string | null;
  oiUsd?: number | null;
  oiShare?: number | null;
  funding8h?: number | null;
  basisPct?: number | null;
  lsRatio?: number | null;
  liq24hUsd?: number | null;
}

export interface CryptoAggregateRow {
  coin: string;
  refPrice: number | null;
  change24hPct?: number | null;
  oiUsd: number | null;
  oiCoin?: number | null;
  oiChange24hPct?: number | null;
  turnover24hUsd?: number | null;
  marketCapUsd?: number | null;
  oiToTurnover?: number | null;
  oiToMarketCap?: number | null;
  funding8h?: number | null;
  fundingAnnual?: number | null;
  fundingSpread8h?: number | null;
  liqLong24hUsd?: number | null;
  liqShort24hUsd?: number | null;
  liqTotal24hUsd?: number | null;
  liqCoveredVenues?: string[];
  defaultInstrumentId?: string | null;
  venues?: CryptoAggregateVenueRow[];
}

export interface CryptoAggregateLists {
  topOi?: CryptoAggregateRow[];
  fundingArb?: CryptoAggregateRow[];
  crowdedLeverage?: CryptoAggregateRow[];
  topLiquidations?: CryptoAggregateRow[];
}

export interface CryptoCollisionRow {
  coin: string;
  venueId: string;
  unitPrice?: number | null;
  refPrice?: number | null;
  reason?: string;
}

export interface CryptoLsRatiosLeaderboard {
  crowdedLongs: BoardInstrument[];
  crowdedShorts: BoardInstrument[];
}

export interface PerformanceFillState {
  state: "prompt" | "running";
  missing: number;
  total: number;
  done?: number;
  jobId?: string | null;
  estimatedSeconds: number;
}
