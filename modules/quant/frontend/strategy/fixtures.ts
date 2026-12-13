/* Hand-written fixtures for Strategy frontend unit tests. */
import type { RunSettings, RunSettingsView, StrategyRun, StrategyWork } from "./api";

export const SETTINGS: RunSettings = {
  capital: 10_000,
  currency: "USDT",
  maxPosition: 1,
  exchange: {leverage: 1, liquidation: true, maintenancePct: 0.5, stopTrigger: "last"},
  limitThroughTicks: 0,
  costs: {feePct: 0.05, makerPct: 0.02, slippageBps: 0, halfSpreadBps: 1, impact: 0.3, volumeCapPct: null, funding: true},
  fill: "nextOpen",
  shorting: "allowed",
  benchmark: {kind: "hold"},
  riskFree: {basis: "zero"},
};

export const view = (kind: "perpetual" | "stock" | "spot", more: Partial<RunSettings> = {}): RunSettingsView => ({
  objectId: "o1",
  kind,
  effective: {...SETTINGS, ...more},
  defaults: SETTINGS,
  stored: {},
  applicable: {
    exchange: kind === "perpetual" ? ["leverage", "liquidation", "maintenancePct", "stopTrigger"] : kind === "stock" ? ["margin"] : [],
    benchmark: kind === "stock" ? ["symbol", "equal", "none"] : ["symbol", "hold", "none"],
    shorting: kind === "stock",
  },
});

export const STATS = {
  totalReturn: 0.1452, cagr: 0.07, maxDrawdown: -0.1929, sharpe: 0.42, overBenchmark: -1.29,
  costsAYear: 0.1007, trades: 231, sortino: 0.8, volatility: 0.2, calmar: 0.36, winRate: 0.34, profitFactor: 1.08,
};

export const work = (more: Partial<StrategyWork> = {}): StrategyWork => ({
  kind: "single",
  currency: "USDT",
  capital: 10_000,
  annualization: 365,
  benchmarkLabel: "BTC/USDT:USDT hold",
  stats: STATS,
  span: [1_672_531_200_000, 1_735_689_600_000],
  tradesTotal: 231,
  logTotal: 12,
  instrument: null,
  instrumentCount: 1,
  costs: {fees: 2012, spread: 402, impact: 37, funding: 0, borrow: 0, total: 2451, gross: 3904, net: 1452, incomplete: []},
  warnings: [],
  ...more,
});

export const run = (more: Partial<StrategyRun> = {}): StrategyRun => ({
  id: "run-1",
  objectId: "o1",
  number: 11,
  kind: "single",
  state: "completed",
  createdAt: 1_735_689_600_000,
  endedAt: 1_735_689_630_000,
  seconds: 30,
  settings: {data: {}, run: SETTINGS, params: {}},
  stats: STATS,
  failure: null,
  starred: false,
  note: "",
  lookaheadBadge: null,
  publishedVersions: [],
  dataTo: "2024-12-31",
  message: null,
  ...more,
});
