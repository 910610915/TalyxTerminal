import type { SavedLayout } from "./views";

export const kinds = {
  crossUp: ["上穿", "元", "前一报价不高于目标价，最新价高于目标价"],
  crossDown: ["下穿", "元", "前一报价不低于目标价，最新价低于目标价"],
  above: ["价格高于", "元", "从不高于变为高于目标价时提醒"],
  below: ["价格低于", "元", "从不低于变为低于目标价时提醒"],
  gain: ["涨幅达到", "%", "最新价相对所选基准上涨到设定幅度"],
  loss: ["跌幅达到", "%", "最新价相对所选基准下跌到设定幅度，跌幅填正数"],
  volume: ["分钟放量", "倍", "最近完整一分钟成交量达到此前五分钟均量的指定倍数"],
  unseal: ["涨停打开", "", "上次报价处于涨停，本次低于腾讯返回的涨停价"],
};
export const bases = {
  prevClose: ["昨日收盘价", "比较最新价与昨收，包含隔夜跳空", "昨收 10 元，涨到 10.30 元即上涨 3%。"],
  open: ["今日开盘价", "比较最新价与今天的开盘价", "今开 10 元，跌到 9.70 元即下跌 3%。"],
  start: ["启动盯盘价", "每只股票独立锁定启动时的首份有效报价，暂停和重启后仍沿用", "启动时 10 元，之后涨到 10.30 元即上涨 3%。"],
  minutes: ["N 分钟前", "使用当天 N 个交易分钟前的分钟收盘价，跳过午休", "选 5 分钟，5 分钟前收在 10 元，涨到 10.30 元即快速上涨 3%。"],
  high: ["今日最高价", "从今天的最高价计算回落幅度，自动使用跌幅", "日内最高 10 元，跌到 9.70 元即回落 3%。"],
  low: ["今日最低价", "从今天的最低价计算反弹幅度，自动使用涨幅", "日内最低 10 元，涨到 10.30 元即反弹 3%。"],
  custom: ["自定义价格", "为每只股票分别填写固定价格，可用持仓成本", "成本为 10 元，跌到 9.50 元即下跌 5%。"],
};
export type Basis = keyof typeof bases;
export type Rule = {kind: keyof typeof kinds; value: number; minutes: number; cooldown: number;
  basis?: Basis; customPrice?: number; prices?: Record<string, number>};
export type Settings = {rules: Rule[]; cooldown: number; sound: boolean};
export type Stock = Settings & {name: string; enabled: boolean; startPrice?: number; startTime?: number};
export type Config = {revision: number; stocks: Record<string, Stock>};
export type Quote = {price: number; prevClose: number; high: number; low: number; changePct: number; time: number};
export type Bar = [number, number, number, number, number, number];
export type Evidence = {
  kind: "signal" | "tip" | "guard"; stage?: string | null; side: number;
  one: number; two: number; five: number; t1: number; t5: number;
  from1: number; from5: number; high5: number; low5: number;
  volume: number; baseline: number; history: number; opening: boolean;
  recent: number | null; typical: number | null;
};
export type Snapshot = {pushEnabled?: boolean; pushPending?: boolean; smart?: {mode:"off"|"important"|"direction"; status:string}; config: Config; quotes: Record<string, Quote>; events: {
  time: number; name: string; symbol: string; rule: string; price: number; level?: 0 | 1 | 2; evidence?: Evidence | null; failed?: boolean; explanation?: {
    verdict:string; lines:string[]; clues:{title:string;label:string;url?:string;reason:string}[];
  };
}[]; charts: Record<string, Bar[]>; session: string; time: number; error: string; missing: string[]; layout?: SavedLayout};
export const pct = (q?: Quote) => q?.changePct == null ? "—" : (q.changePct > 0 ? "+" : "") + q.changePct.toFixed(2) + "%";
export const tone = (q?: Quote) => (q?.changePct ?? 0) > 0 ? "var(--tx-up)" : (q?.changePct ?? 0) < 0 ? "var(--tx-down)" : "inherit";
export const stamp = (ms: number) => new Date(ms + 8 * 3600000).toISOString().slice(5, 19).replace("T", " ");
