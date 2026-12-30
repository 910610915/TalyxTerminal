/* The Market panel's data: the local library, fetch jobs and sources from Market's backend, in the shapes the panel draws.
   Everything here comes from the private route `market.panel` (same numbers as read_data view=local) and the public
   actions fetch, export, write_data, read_source and write_source. */

import { t } from "../i18n";
import { failure, language, Platform, type Json, type ModuleContext, type TaskRef } from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";

export type SeriesStatus = "current" | "behind" | "updating" | "failed" | "delisted" | "ended";

export interface Gap { from: string; to: string; missing: string; reason: string; fillable: boolean }
export interface Action { date: string; event: string; factor: string }
export interface Identity { from: string; to: string; code: string; name: string }

export interface Series {
  id: string;
  group: string;
  code: string;
  name: string;
  kind: string;
  from: string;
  to: string;
  rows: number;
  /** Stretches between the first and last stored row that were never fetched (detail lists them). */
  gapCount: number;
  gaps: Gap[];
  source: string;
  bytes: number;
  status: SeriesStatus;
  statusText?: string;
  identity?: Identity[];
  instrumentId: string;
  /** The stored kind as the library names it: a capability, or import:<id>. */
  storedKind: string;
  capability: string;
  sessionScope?: string;
  timeframe: string | null;
  /** Trades (last), mark, index or premium prices: two series of one contract differ only in this. */
  priceBasis: string;
  importId: string | null;
  market: string;
  provider?: string | null;
  key?: string | null;
  metricLabel?: string | null;
}

export interface JobFailure {
  target: string;
  instrumentId?: string | null;
  kind: string;
  problem?: { code?: string; message?: string } | null;
}

export interface Group { id: string; label: string }
export interface Task {
  id: string;
  title: string;
  done: number;
  total: number;
  rows?: number;
  bytes?: number;
  failed?: number;
  canRetry?: boolean;
  failures?: JobFailure[];
  billing?: "free" | "paid";
  state: "running" | "waiting" | "failed" | "interrupted" | "done" | "cancelled";
  text: string;
  detail: string;
}

const MARKETS: Record<string, string> = { US: t("US stocks"), CN: t("China A shares"), HK: t("Hong Kong"), TW: t("Taiwan") };
const VENUES: Record<string, string> = {
  binance: "Binance", bitfinex: "Bitfinex", bitget: "Bitget", bybit: "Bybit", coinbase: "Coinbase", cryptocom: "Crypto.com",
  deribit: "Deribit", gate: "Gate", htx: "HTX", hyperliquid: "Hyperliquid", kraken: "Kraken", kucoin: "KuCoin", mexc: "MEXC", okx: "OKX",
};
const ORDER = ["us", "cn", "hk", "tw", ...Object.keys(VENUES), "imported"];

export function groupOf(venue: string, importId: string | null): Group {
  if (importId) return { id: "imported", label: t("Imported") };
  if (venue === "global") return { id: "global", label: t("Global") };
  if (venue === "asset:crypto") return { id: venue, label: t("Crypto assets") };
  if (venue.startsWith("asset:")) return { id: venue, label: `${t("Assets")} · ${venue.slice(6)}` };
  const id = MARKETS[venue] ? venue.toLowerCase() : venue;
  return { id, label: MARKETS[venue] ?? VENUES[venue] ?? venue };
}

function capabilityLabel(capability: string): string {
  switch (capability) {
    case "funding_rate": return t("Funding");
    case "open_interest": return t("Open interest");
    case "liquidations": return t("Liquidations");
    case "long_short_account_ratio": return t("Long/short ratio");
    case "top_trader_account_ratio": return t("Top trader account ratio");
    case "top_trader_position_ratio": return t("Top trader position ratio");
    case "taker_volume": return t("Taker volume");
    case "option_metrics": return t("Option metrics");
    case "derived_value": return t("Derived series");
    case "quotes": return t("Quotes");
    case "trades": return t("Trades");
    case "order_book": return t("Order-book snapshots");
    case "financials": return t.c("download", "Financials");
    case "shares": return t("Shares");
    case "actions": return t("Corporate actions");
    case "factors": return t("Adjustment factors");
    case "classification": return t("Industry classification");
    case "members": return t("Index members");
    case "weights": return t("Index weights");
    case "st": return t("ST status history");
    case "dragon_tiger": return t("Dragon-Tiger list");
    case "margin": return t("Margin trading");
    case "earnings_dates": return t("Earnings dates");
    case "categories": return t("Categories");
    case "market_cap": return t("Market cap");
    default: return capability;
  }
}

function priceBasisLabel(basis: string): string {
  switch (basis) {
    case "last": return t("Last");
    case "mark": return t("Mark price");
    case "index": return t("Index price");
    case "premium": return t("Premium");
    default: return basis;
  }
}

export function kindLabel(capability: string, timeframe: string | null): string {
  if (capability !== "ohlcv") return capabilityLabel(capability);
  if (timeframe === "1d") return t("Daily");
  const match = /^(\d+)([smhdw])$/.exec(timeframe ?? "");
  if (!match) return timeframe ?? t("Bars");
  const count = match[1]!;
  switch (match[2]) {
    case "s": return count === "1" ? t("1 second") : t("{count} seconds", { count });
    case "m": return count === "1" ? t("1 minute") : t("{count} minutes", { count });
    case "h": return count === "1" ? t("1 hour") : t("{count} hours", { count });
    case "d": return count === "1" ? t("1 day") : t("{count} days", { count });
    default: return count === "1" ? t("1 week") : t("{count} weeks", { count });
  }
}

/** Localize a job/estimate failure's raw item kind (e.g. "financials", "bars:1d", "bars:1h:mark", "identity"). */
export function failureKindLabel(rawKind: string): string {
  const kind = String(rawKind ?? "").trim();
  if (!kind) return "";
  if (kind === "identity") return t("Symbol lookup");
  if (kind.startsWith("derived_value:")) return capabilityLabel("derived_value");
  const parts = kind.split(":");
  const base = parts[0]!;
  const tf = parts[1] || null;
  if (base === "bars" || base === "ohlcv") {
    const label = kindLabel("ohlcv", tf);
    return parts[2] ? `${label} (${priceBasisLabel(parts[2])})` : label;
  }
  return kindLabel(base, tf);
}

/* ── backend rows → panel rows ───────────────────────────────────────────── */

export interface LibraryRow {
  instrumentId: string; symbol: string; venue: string; kind: string; timeframe: string | null; priceBasis: string; rows: number; first: string; last: string;
  gaps: number; bytes: number; source: string | null; status: "current" | "behind" | "delisted"; name: string | null;
  delistedAt: string | null; importId: string | null; former: { code: string; until: string | null }[] | null;
  provider?: string | null; key?: string | null; metricLabel?: string | null;
  capability?: string | null; sessionScope?: string | null;
}
export interface ImportRecord { importId: string; name: string; createdAt: string; rows: number }
export interface EligibleSourceRow {
  sourceId: string;
  name: string;
  role: SourceRole;
  paid: boolean;
  usageBilled: boolean;
}
export interface SampleInstrumentRow {
  instrumentId: string;
  symbol: string;
  displaySymbol: string;
  timeframe?: string | null;
}
/** One dataset as Market's library counts it: one market or venue × stored kind × period, or one import. `held` is
    [source, instruments, bytes] per source; `density` the share of its instruments with rows in each slice of the
    overview's axis (axisFrom the earliest dataset's first day). */
export interface DatasetRow {
  id: string; dataset: string; kind: string; capability?: string | null; timeframe: string | null; importId: string | null; instruments: number; rows: number;
  priceBasis?: string; sampleInstrumentId?: string | null;
  sampleInstruments?: SampleInstrumentRow[];
  sampleInstrumentsTruncated?: boolean;
  bytes: number; fillableGaps: number; first: string; last: string; sources: string[]; statuses: Partial<Record<LibraryRow["status"], number>>;
  held: [string, number, number][]; density: number[];
  eligibleSources?: EligibleSourceRow[];
  provider?: string | null; key?: string | null; metricLabel?: string | null;
}
/** The panel's library: one row a dataset. A dataset's series are read when it is opened, a page at a time
    (`SeriesPage`): all series at once passed the bridge's 2 MB frame at about ten thousand. */
export interface Library { datasets: DatasetRow[]; imports: ImportRecord[]; now: string }
/** Series as columns and rows (no key repeated per row); `next` is the offset of the next page, null after the last. */
export interface SeriesPage { series: { columns: (keyof LibraryRow)[]; rows: unknown[][] }; next: number | null }

export function libraryRows(page: SeriesPage): LibraryRow[] {
  const { columns, rows } = page.series;
  return rows.map(values => Object.fromEntries(columns.map((name, index) => [name, values[index]])) as unknown as LibraryRow);
}

/** Every page of one dataset's series, or of the series matching a search across the library. */
export async function readSeries(ctx: ModuleContext, scope: { dataset: string } | { query: string }): Promise<LibraryRow[]> {
  const rows: LibraryRow[] = [];
  for (let offset: number | null = 0; offset !== null;) {
    const page: SeriesPage = await panelCall<SeriesPage>(ctx, "library", { ...scope, offset });
    rows.push(...libraryRows(page));
    offset = page.next;
  }
  return rows;
}

const day = (text: string | null | undefined) => (text ?? "").slice(0, 10);
export const dateOfNs = (ns: string | null | undefined) => ns ? new Date(Number(BigInt(ns) / 1_000_000n)).toISOString().slice(0, 10) : "";

export function seriesOf(rows: LibraryRow[], library: Library, sourceNames: Record<string, string>, updating: Set<string>): Series[] {
  const imports = new Map(library.imports.map(item => [item.importId, item]));
  return rows.map(row => {
    const capability = row.capability ?? (row.importId ? "ohlcv" : row.kind);
    const group = groupOf(row.venue, row.importId);
    const id = row.kind === "derived_value"
      ? `${row.instrumentId}:derived_value:${row.provider ?? ""}:${row.key ?? ""}:${row.timeframe ?? ""}`
      : `${row.instrumentId}:${row.kind}:${row.timeframe ?? ""}:${row.priceBasis}`;
    const status: SeriesStatus = updating.has(row.instrumentId) && row.status !== "delisted" ? "updating" : row.status;
    const derivedName = row.kind === "derived_value"
      ? (row.metricLabel || (row.provider && row.key ? `${row.provider}:${row.key}` : kindLabel(capability, row.timeframe)))
      : null;
    const kindText = derivedName
      ? (row.timeframe ? `${derivedName} · ${row.timeframe}` : derivedName)
      : kindLabel(capability, row.timeframe);
    return {
      id, group: group.id, code: row.symbol, name: row.name ?? "", kind: kindText, from: day(row.first), to: day(row.last),
      rows: row.rows, gapCount: row.gaps, gaps: [], bytes: row.bytes, status,
      source: row.importId ? imports.get(row.importId)?.name ?? row.importId : sourceNames[row.source ?? ""] ?? row.source ?? "",
      statusText: row.status === "delisted" && row.delistedAt ? t("Last traded {date}", { date: dateOfNs(row.delistedAt) }) : row.status === "behind" ? t("Newer rows are at the source") : undefined,
      identity: row.former ? row.former.map(item => ({ from: "", to: dateOfNs(item.until), code: item.code, name: "" })) : undefined,
      instrumentId: row.instrumentId, storedKind: row.kind, capability, ...(row.sessionScope ? { sessionScope: row.sessionScope } : {}), timeframe: row.timeframe, priceBasis: row.priceBasis, importId: row.importId, market: row.venue,
      ...(row.kind === "derived_value" ? { provider: row.provider, key: row.key, metricLabel: row.metricLabel } : {}),
    };
  });
}

export interface JobRow {
  jobId: string; state: string; createdAt: string; request: { targets: Json[]; targetCount: number; kinds: { kind: string; timeframe?: string }[]; start?: string | null; billing?: string | null };
  done: number; total: number; rows: number; bytes: number; failed: number; canRetry?: boolean; failures?: JobFailure[]; waitingFor: string | null; waitingUntil: string | null; interruption: string | null;
}

const targetText = (target: Json) => {
  const value = target as Record<string, unknown>;
  if (typeof value.symbol === "string") return value.symbol;
  if (value.index) return t("{index} members", { index: typeof value.index === "string" ? value.index : String((value.index as { symbol?: string }).symbol) });
  return (value.instrument as { symbol?: string } | undefined)?.symbol ?? "?";
};

/** The jobs to list: those still going, stopped, or with failed items (never vanish on refresh), plus finished ones in `finished`. */
export function tasksOf(jobs: JobRow[], finished: Set<string> = new Set(), dismissed: Set<string> = new Set()): Task[] {
  return jobs.filter(job => !dismissed.has(job.jobId) && (
    ["running", "waiting", "queued", "interrupted", "failed", "cancelled"].includes(job.state)
    || (job.state === "completed" && (finished.has(job.jobId) || job.failed > 0))
  )).map(job => {
    // The job list names the first target and counts the rest.
    const first = job.request.targets[0] === undefined ? "" : targetText(job.request.targets[0]), count = job.request.targetCount;
    const names = count > 1 ? `${first} +${count - 1}` : first;
    const kinds = job.request.kinds.map(kind => kind.kind === "bars" ? kindLabel("ohlcv", kind.timeframe ?? "1d") : kindLabel(kind.kind, kind.timeframe ?? null)).join(", ");
    const state: Task["state"] = job.state === "waiting" ? "waiting" : job.state === "interrupted" ? "interrupted" : job.state === "failed" || (job.state === "completed" && job.failed) ? "failed"
      : job.state === "completed" ? "done" : job.state === "cancelled" ? "cancelled" : "running";
    const text = state === "waiting" ? "" : state === "interrupted" ? t("Interrupted")
      : state === "failed" ? t("Failed ({n} items)", {n: job.failed}) : state === "done" ? t("Done")
      : state === "cancelled" ? t("Cancelled") : t("Fetching");
    return { id: job.jobId, title: `${names} · ${kinds}${job.request.start ? t(" · from {date}", { date: day(job.request.start) }) : ""}`, done: job.done, total: Math.max(1, job.total),
      rows: job.rows, bytes: job.bytes, failed: job.failed, canRetry: job.canRetry ?? job.failed > 0, failures: job.failures ?? [],
      billing: job.request.billing === "paid" ? "paid" : "free",
      state, text, detail: (job.failed ? t("{done} of {total} done, {failed} failed", { done: job.done, total: job.total, failed: job.failed }) : t("{done} of {total} done", { done: job.done, total: job.total })) };
  });
}

/* ── datasets: one market (or venue, or import) × one kind of data ───────── */

const KIND_ORDER = [t("Daily"), t("1 hour"), t("1 minute"), t("Funding"), t("Open interest")];

export interface Dataset {
  id: string; group: string; market: string; kind: string; instruments: number; from: string; to: string; bytes: number; rows: number; gaps: number;
  sources: string[]; count: Record<SeriesStatus, number>; density: number[];
}

export function datasetsOf(library: Library, sourceNames: Record<string, string>): Dataset[] {
  const imports = new Map(library.imports.map(item => [item.importId, item]));
  const sets = library.datasets.map((row): Dataset => {
    const group = groupOf(row.dataset, row.importId);
    const imported = row.importId ? imports.get(row.importId)?.name ?? row.importId : null;
    const derivedLabel = row.kind === "derived_value"
      ? (row.metricLabel || (row.provider && row.key ? `${row.provider}:${row.key}` : kindLabel(row.kind, row.timeframe)))
      : null;
    const kindText = imported ?? (derivedLabel ? (row.timeframe ? `${derivedLabel} · ${row.timeframe}` : derivedLabel) : kindLabel(row.kind, row.timeframe));
    return { id: row.id, group: group.id, market: group.label, kind: kindText, instruments: row.instruments,
      from: day(row.first), to: day(row.last), bytes: row.bytes, rows: row.rows, gaps: row.fillableGaps,
      sources: imported !== null ? [imported] : row.sources.map(source => sourceNames[source] ?? source),
      count: { current: 0, behind: 0, updating: 0, failed: 0, delisted: 0, ended: 0, ...row.statuses }, density: row.density };
  });
  const rank = (set: Dataset) => {
    const group = ORDER.indexOf(set.group);
    return (group < 0 ? ORDER.length : group) * 100 + Math.max(0, KIND_ORDER.indexOf(set.kind));
  };
  return sets.sort((a, b) => rank(a) - rank(b));
}

/** What each source holds locally, by dataset: the Sources page's sizes and "Local data" rows. */
export function heldBySource(library: Library): Record<string, { label: string; count: number; bytes: number }[]> {
  const held: Record<string, { label: string; count: number; bytes: number }[]> = {};
  for (const row of library.datasets) {
    const derivedLabel = row.kind === "derived_value"
      ? (row.metricLabel || (row.provider && row.key ? `${row.provider}:${row.key}` : kindLabel(row.kind, row.timeframe)))
      : kindLabel(row.kind, row.timeframe);
    for (const [source, count, bytes] of row.held) {
      (held[source] ??= []).push({ label: `${groupOf(row.dataset, null).label} · ${derivedLabel}`, count, bytes });
    }
  }
  return held;
}

/** What Market says about a dataset: stored raw, adjusted when read. */
export function datasetFacts(set: Dataset): { adjustment?: string; bias?: string } {
  if (["us", "cn", "hk", "tw"].includes(set.group) && set.kind === t("Daily")) return { adjustment: t("Unadjusted, applied on read") };
  if (set.group === "imported") return { adjustment: t("As imported") };
  return {};
}

/* ── sources ─────────────────────────────────────────────────────────────── */

export type SourceStatus = "ok" | "untested" | "cooling" | "unreachable" | "needs-key" | "key-rejected" | "app-off" | "ended";

export type SourceRole = "preferred" | "supplement" | "disabled";
export type SourceCategoryId = "equities" | "crypto" | "fx_local" | "paid" | "reference";

export interface StartupLaunchFailure {
  id: string;
  source: string;
  sourceName: string;
  code: string;
  message: string;
  openTarget: string;
}

export interface Source {
  id: string; name: string; status: SourceStatus; statusText: string; retrying?: boolean; needsAction?: boolean; key: "none" | "optional" | "required" | "local";
  keySet?: boolean; enabled: boolean; role?: SourceRole; defaultRole?: "preferred" | "supplement"; paid: boolean; usageBilled?: boolean;
  hasCompetingOverlap?: boolean; category?: SourceCategoryId | null;
  coverage: CoverageRow[]; settings: { schema: SettingSpec[]; values: Record<string, Json>; configuredSecrets?: string[] };
  lastTest: SourceTest | null;
}
export interface CoverageRow { scope: { markets?: string[]; venues?: string[]; assetClasses?: string[]; marketTypes?: string[] }; kind: string;
  periods?: { timeframe: string; depth: string }[]; priceBases?: string[]; live: string; historyRole?: string; delisted?: boolean;
  pointInTime?: boolean | null; statutoryLag?: boolean | null; completeness?: "full" | "partial" | null }
export interface SettingSpec {
  name: string; label: string; type: string; secret: boolean; required: boolean;
  choices?: string[]; multiline?: boolean; default?: string | number | boolean | null;
}

export interface SourceRow {
  source: { sourceId: string; name: string }; state: string; problem: { code: string; message: string; status?: number | null; retryAt?: string | null } | null;
  keyConfigured: boolean | null; paid: boolean; usageBilled?: boolean; enabled: boolean; role?: SourceRole; defaultRole?: "preferred" | "supplement";
  hasCompetingOverlap?: boolean; category?: SourceCategoryId | null;
  credentials: "none" | "optional" | "required"; localGateway: boolean;
  coverage: CoverageRow[]; settings: Source["settings"];
  /** The last test, as write_source answered it. */
  lastTest: { tests: SourceTest[]; changed: boolean } | null;
}
export interface SelectionRow { market: string; kind: string; timeframes?: string; source: { sourceId: string; name: string } | null; reason: string }
export interface SourcesAnswer { sources: SourceRow[]; selection: SelectionRow[]; startupLaunchFailure?: StartupLaunchFailure | null }

export function sourceOf(row: SourceRow): Source {
  const local = row.localGateway;
  const key: Source["key"] = local ? "local" : row.credentials;
  const status: SourceStatus = row.state === "working" || row.state === "off" ? "ok" : row.state === "untested" ? "untested" : row.state === "rate_limited" ? "cooling"
    : row.state === "not_configured" ? "needs-key" : row.state === "unsubscribed" ? "ended" : row.problem?.code === "unauthorized" ? "key-rejected"
    : local ? "app-off" : "unreachable";
  const statusText = status === "ok" ? t("Connected") : status === "untested" ? t("Not tested") : status === "needs-key" ? t("Needs key") : status === "ended" ? t("Plan does not cover this")
    : status === "key-rejected" ? row.problem?.message ?? t("Key rejected")
    : row.problem?.status === 403 || row.problem?.status === 451 ? t("Blocked in your region. Change your proxy.")
    : status === "cooling" ? "" : row.problem?.retryAt ? t("Unreachable, retrying at {time}", {
      time: new Date(Number(BigInt(row.problem.retryAt) / 1_000_000n)).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit", hour12:false}),
    }) : row.problem?.code === "source_unavailable" && !local ? t("Can't reach {Source}. Check your network or proxy.", {Source: t(row.source.name)})
      : row.problem?.message ?? t("Unreachable");
  return { id: row.source.sourceId, name: t(row.source.name), status, statusText, retrying: Boolean(row.problem?.retryAt && status === "unreachable"),
    needsAction: status === "key-rejected" || status === "ended" || row.problem?.status === 403 || row.problem?.status === 451, key, keySet: row.keyConfigured ?? undefined, enabled: row.enabled,
    role: row.role, defaultRole: row.defaultRole, paid: row.paid, usageBilled: row.usageBilled,
    hasCompetingOverlap: row.hasCompetingOverlap, category: row.category ?? null,
    coverage: row.coverage, settings: row.settings, lastTest: row.lastTest?.tests[0] ?? null };
}

/** What a test answers: the round trip in milliseconds, or why it did not get through. */
export interface TestResult { ms?: number; fail?: string; detail?: string; tone?: "watch" | "off" }

export interface SourceTest { source: string; latencyMs: number | null; unreachable: string | null; httpStatus: number | null; passed: number; failed: { check: string; detail: string }[] }

export function testResultOf(test: SourceTest): TestResult {
  const detail = [test.httpStatus && `HTTP ${test.httpStatus}`, ...test.failed.map(item => [item.check, item.detail].join(": "))].filter(Boolean).join("\n") || undefined;
  if (test.latencyMs !== null && !test.unreachable) {
    return test.failed.length ? { ms: test.latencyMs, fail: t("{count} checks failed", { count: test.failed.length }), detail, tone: "watch" } : { ms: test.latencyMs };
  }
  if (test.unreachable === "key_rejected") return { fail: t("Key rejected"), detail };
  if (test.unreachable === "unsubscribed") return { fail: t("Needs a paid plan"), detail };
  if (test.httpStatus === 403 || test.httpStatus === 451) return { fail: t("Blocked in your region"), detail };
  switch (test.unreachable) {
    case "key_missing": return { fail: t("Needs key"), tone: "off" };
    case "local_program_off": return { fail: t("Program not running"), tone: "off" };
    case "rate_limited": return { fail: t("Rate limited"), detail, tone: "watch" };
    case "network_unreachable": return { fail: t("No network") };
    case "http_error": return { fail: t("Refused"), detail };
    default: return { fail: t("Unreachable"), detail };
  }
}

/* ── calls ───────────────────────────────────────────────────────────────── */

/** The panel's own requests go to Market's private route, not to its public actions. */
export async function panelCall<T>(
  ctx: ModuleContext,
  op: string,
  value: Record<string, unknown> = {},
  signal?: AbortSignal,
): Promise<T> {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const payload = value.language === undefined ? { op, language: language(), ...value } : { op, ...value };
  const init: RequestInit = {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
    ...(signal ? { signal } : {}),
  };
  const fetchPromise = ctx.routes.fetch("panel", init);
  const response = signal
    ? await new Promise<Response>((resolve, reject) => {
        if (signal.aborted) { reject(new DOMException("Aborted", "AbortError")); return; }
        const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
        signal.addEventListener("abort", onAbort, { once: true });
        fetchPromise.then(
          res => { signal.removeEventListener("abort", onAbort); resolve(res); },
          err => { signal.removeEventListener("abort", onAbort); reject(err); },
        );
      })
    : await fetchPromise;
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const rawBody = typeof response.text === "function" ? await response.text() : null;
  let answer: Record<string, unknown> | null = null;
  if (rawBody !== null) {
    if (rawBody.trim()) {
      try {
        const parsed = JSON.parse(rawBody);
        if (parsed && typeof parsed === "object") answer = parsed as Record<string, unknown>;
      } catch (err) {
        if (err instanceof SyntaxError) answer = null;
        else throw err;
      }
    }
  } else {
    try {
      const parsed = await response.json();
      if (parsed && typeof parsed === "object") answer = parsed as Record<string, unknown>;
    } catch (err) {
      if (err instanceof SyntaxError) answer = null;
      else throw err;
    }
  }
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  if (!response.ok) {
    const code = typeof answer?.code === "string" ? answer.code : "handler_error";
    const msg = typeof answer?.message === "string"
      ? answer.message
      : typeof answer?.detail === "string"
        ? answer.detail
        : t("Market answered {status}", { status: response.status });
    const exec = (answer?.execution === "not_started" || answer?.execution === "failed" || answer?.execution === "unknown")
      ? answer.execution
      : "failed";
    const eff = (answer?.effects === "none" || answer?.effects === "may_have_occurred")
      ? answer.effects
      : "none";
    throw failure(code, msg, undefined, exec, eff);
  }
  if (answer === null) {
    throw failure("handler_error", t("Market returned a non-JSON response (HTTP {status})", { status: response.status }), undefined, "failed", "none");
  }
  return answer as T;
}

type TaskAction = "fetch" | "export" | "write_data" | "write_source";
export type FetchInput = ContractTypes["fetch"]["input"];
export type ExportInput = ContractTypes["export"]["input"];
export type FetchTarget = { index: string } | { symbol: string };
export type FetchKind = NonNullable<FetchInput["data"]>[number];
export type DeleteKinds = NonNullable<Extract<ContractTypes["write_data"]["input"]["operation"], { op: "delete" }>["kinds"]>;
export type MarketInstrument = ContractTypes["instruments.search"]["output"]["results"][number]["instrument"];
export type SeriesRef = NonNullable<ExportInput["series"]>[number]["series"];

/** A list as the contract bounds it (minItems, maxItems): TypeScript sees an array, the generated type a tuple, so the
 *  bounds are checked here. */
export function listOf<L extends readonly unknown[]>(items: L[number][], min: number, max: number): L {
  if (items.length < min || items.length > max) throw new Error(items.length < min ? t("Nothing is chosen") : t("At most {max} at a time", { max }));
  return items as unknown as L;
}
/** The instrument records and series ids of chosen rows, as fetch and export take them. */
export async function selectionsOf(ctx: ModuleContext, rows: Series[]): Promise<{ instrument: MarketInstrument; series: SeriesRef }[]> {
  const answer = await panelCall<{ selections: { instrument: MarketInstrument; series: SeriesRef }[] }>(ctx, "selections",
    { series: rows.map(row => ({
      instrumentId: row.instrumentId,
      kind: row.storedKind,
      capability: row.capability,
      ...(row.sessionScope ? { sessionScope: row.sessionScope } : {}),
      timeframe: row.timeframe,
      priceBasis: row.priceBasis,
      importId: row.importId,
      ...(row.provider ? { provider: row.provider } : {}),
      ...(row.key ? { key: row.key } : {}),
    })) });
  return answer.selections;
}

/** Market's public actions the panel calls run as platform tasks: the generated client answers the task's reference,
 *  and the panel waits for the task's own answer (platform.tasks.get), which is that action's output.
 *  When `signal` aborts, actively cancels the backend platform task so paid downloads stop billing immediately. */
export async function marketCall<K extends TaskAction>(ctx: ModuleContext, name: K, input: ContractTypes[K]["input"], signal?: AbortSignal): Promise<ContractTypes[K]["output"]> {
  if (signal?.aborted) throw new DOMException("Aborted", "AbortError");
  const start = createClient(ctx)[name] as (value: ContractTypes[K]["input"]) => Promise<TaskRef>;
  const reference = await start(input);
  const platform = Platform.createClient(ctx);
  let cancelSent = false;
  const cancelTask = async () => {
    if (cancelSent) return;
    cancelSent = true;
    try {
      await platform["tasks.cancel"]({ taskId: reference.taskId });
    } catch (err) {
      // Task may have already settled or backend may be unreachable while aborting.
      console.debug("tasks.cancel failed during abort:", err);
    }
  };
  for (;;) {
    if (signal?.aborted) {
      await cancelTask();
      throw new DOMException("Aborted", "AbortError");
    }
    const task = await platform["tasks.get"]({ taskId: reference.taskId });
    if (task.state === "completed") return task.result as ContractTypes[K]["output"];
    if (task.state !== "running") throw task.error ?? { code: task.state, message: t("The {name} task was {state}", { name, state: task.state }) };
    try {
      await new Promise<void>((resolve, reject) => {
        if (signal?.aborted) { reject(new DOMException("Aborted", "AbortError")); return; }
        const onAbort = () => { clearTimeout(timer); reject(new DOMException("Aborted", "AbortError")); };
        const timer = setTimeout(() => { signal?.removeEventListener("abort", onAbort); resolve(); }, 250);
        signal?.addEventListener("abort", onAbort, { once: true });
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        await cancelTask();
      }
      throw err;
    }
  }
}

export function errorText(error: unknown): string {
  if (error && typeof error === "object" && "message" in error) return String((error as { message: unknown }).message);
  return String(error);
}

/* ── formatting ──────────────────────────────────────────────────────────── */

export const today = () => new Date().toISOString().slice(0, 10);
export const spans = [{ value: "1y", label: t("1 year") }, { value: "5y", label: t("5 years") }, { value: "10y", label: t("10 years") }, { value: "max", label: t("All") }] as const;

export function formatCount(value: number): string {
  if (value >= 1e9) return `${(value / 1e9).toFixed(1)}B`;
  if (value >= 1e6) return `${(value / 1e6).toFixed(1)}M`;
  if (value >= 1e4) return `${Math.round(value / 1e3)}K`;
  return value.toLocaleString("en-US");
}

export function formatBytes(bytes: number): string {
  if (bytes >= 1e9) return t("{value} GB", { value: (bytes / 1e9).toFixed(2) });
  if (bytes >= 1e6) return t("{value} MB", { value: (bytes / 1e6).toFixed(1) });
  return t("{value} KB", { value: Math.max(1, Math.round(bytes / 1e3)) });
}
