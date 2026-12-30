import { ReviewRunButton } from "./ReviewRunButton";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxDialog, TxIcon, TxIconButton, TxMenu, TxPopover, TxSegmented, type ModuleContext, type TxMenuItem, type TxToastOptions } from "@talyx/sdk";
import { t } from "../i18n";
import { TxCompare, TxRunPicker } from "../ui";
import { type DataSettings, type ObjectRef, type ResearchListSummary, normalizeDataSettings, symbolEntryId, universeText } from "../objects";
import { at, route } from "../types";
import type { ShellState } from "../QuantShell";
import { when } from "./format";
import "./workbench.css";

type View = "work" | "results";
type Switch = { open: boolean; toggle(): void };

function PaneControl({pane, label, tooltip, icon}: {
  pane: Switch; label: string; tooltip: string; icon: "sidebar" | "history" | "chart" | "code";
}) {
  return <TxButton variant="quiet" size="sm" aria-label={tooltip} title={tooltip} aria-pressed={pane.open} onClick={pane.toggle}>
    <TxIcon name={icon} /><span className="qw-control-label">{label}</span>
  </TxButton>;
}

/** Only the three editable research pages use this header. Mode and data belong to Work. */
export function WorkbenchHead({title, view, onView, menu, actions, runs, run, progress, publish,
  setup, chart, code, mode, children}: {
  title: ReactNode; view: View; onView(view: View): void; menu: TxMenuItem[]; actions: string;
  runs: Switch; run: ReactNode; progress: ReactNode; publish?: () => void;
  setup: Switch; chart?: Switch; code?: Switch; mode?: ReactNode; children: ReactNode;
}) {
  const work = view === "work";
  return <>
    <header className="qw-header">
      <div className="qw-name">{title}</div>
      <div className="qw-tabs">
        <TxSegmented<View> variant="pill" value={view} onChange={onView} label={t("Work or Results")}
          options={[{value: "work", label: t("Work")}, {value: "results", label: t("Results")}]} />
      </div>
      <div className="qw-actions">
        <PaneControl pane={runs} icon="history" label={t("Runs")} tooltip={runs.open ? t("Hide runs") : t("Show runs")} />
        {((!work && !progress && Boolean(publish)) || Boolean(progress) || (work && Boolean(run))) && (
          <div className="qw-primary-actions">
            {!work && !progress && publish && <TxButton variant="quiet" size="sm" title={t("Publish")} aria-label={t("Publish")} onClick={publish}>
              <TxIcon name="bookmark" /><span className="qw-control-label">{t("Publish")}</span>
            </TxButton>}
            {progress || (work && run)}
          </div>
        )}
        <TxMenu label={actions} align="end" items={(work || progress) && publish ? [
            {id: "publish", label: t("Publish snapshot"), icon: "bookmark", onSelect: publish}, ...menu,
          ] : menu}
          trigger={<TxIconButton size="sm" label={actions} icon="more" />} />
      </div>
    </header>
    {work && <div className="qw-tools" role="group" aria-label={t("Workspace panes")}>
      <PaneControl pane={setup} icon="sidebar" label={t("Parameters")} tooltip={setup.open ? t("Hide parameters") : t("Show parameters")} />
      {mode}
      <div className="qw-data">{children}</div>
      {chart && <PaneControl pane={chart} icon="chart" label={t("Chart")} tooltip={chart.open ? t("Hide chart") : t("Show chart")} />}
      {code && <PaneControl pane={code} icon="code" label={t("Code")} tooltip={code.open ? t("Hide code") : t("Show code")} />}
    </div>}
  </>;
}

export function ModePicker<T extends string>({label, value, options, onChange}: {
  label: string; value: T; options: {value: T; label: string}[]; onChange(value: T): void;
}) {
  return <>
    <div className="qw-modes"><TxSegmented label={label} size="sm" value={value} options={options} onChange={onChange} /></div>
    <div className="qw-mode-menu">
      <TxMenu label={label} items={options.map(option => ({id: option.value, label: option.label,
        checked: option.value === value, onSelect: () => onChange(option.value)}))}
        trigger={<TxButton variant="quiet" size="sm" title={label}>
          <span className="qw-mode-label">{options.find(item => item.value === value)?.label}</span><TxIcon name="chevron-down" />
        </TxButton>} />
    </div>
  </>;
}

export interface DiffEntry {
  label: string;
  before?: string;
  after?: string;
  detail?: string;
}

const normAdjustment = (adj: DataSettings["adjustment"]) => adj ?? "split_dividend";

const ADJUSTMENT_LABELS: Record<"split_dividend" | "split" | "raw", string> = {
  split_dividend: t("Split & dividend"),
  split: t("Split only"),
  raw: t("Raw"),
};

const normDerivedSeries = (list: DataSettings["derivedSeries"]) =>
  (list ?? [])
    .map(item => ({
      provider: item.provider ?? "",
      key: item.key ?? "",
      ...(item.timeframe ? {timeframe: item.timeframe} : {}),
      ...(item.scope && item.scope !== "instrument" ? {scope: item.scope} : {}),
      ...(item.alias ? {alias: item.alias} : {}),
    }))
    .sort((x, y) => `${x.provider}.${x.key}.${x.alias ?? ""}`.localeCompare(`${y.provider}.${y.key}.${y.alias ?? ""}`));

const normExtras = (list: DataSettings["extras"]) =>
  [...new Set((list ?? []).filter((item): item is string => Boolean(item)))].sort();

const extraSeriesLabel = (id: string): string =>
  id === "open_interest" ? t("Open interest")
    : id === "long_short_account_ratio" ? t("Long/short accounts")
    : id === "top_trader_account_ratio" ? t("Top trader accounts")
    : id === "top_trader_position_ratio" ? t("Top trader positions")
    : id === "taker_volume" ? t("Taker volume")
    : id === "liquidations" ? t("Liquidations")
    : id === "funding" || id === "funding_rate" ? t("Funding rate")
    : id === "mark" ? t("Mark price")
    : id === "index" ? t("Index price")
    : id === "premium" ? t("Premium index")
    : id === "financials" ? t("Financials")
    : id;

/** Compare input identities, independent of cached names, legacy start/end aliases, default adjustment, and object key order. */
export function dataChanged(current: DataSettings, source?: DataSettings): boolean {
  if (!source) return false;
  const members = (data: NonNullable<DataSettings["candidates"]>) => [
    data.list ?? (data as {listId?: string}).listId, data.index?.instrument.instrumentId, data.index?.asOf, data.symbols?.map(symbolEntryId),
  ];
  const key = (raw: DataSettings) => {
    const data = normalizeDataSettings(raw);
    return JSON.stringify([
      data.timeframe, data.since, data.until, normAdjustment(data.adjustment), data.universe, data.list ?? data.listId,
      data.index?.instrument.instrumentId, data.index?.asOf, data.symbols?.map(symbolEntryId),
      data.candidates && members(data.candidates),
      data.filingDateMode ?? "strict",
      data.rawFinancials ?? [],
      normExtras(data.extras),
      normDerivedSeries(data.derivedSeries),
    ]);
  };
  return key(current) !== key(source);
}

/** Human-readable per-field data diffs between current draft settings and a run's settings. */
export function dataDiffEntries(current: DataSettings, source?: DataSettings, lists?: ResearchListSummary[] | null): DiffEntry[] {
  if (!source) return [];
  const a = normalizeDataSettings(current);
  const b = normalizeDataSettings(source);
  const out: DiffEntry[] = [];
  const membersKey = (d: NonNullable<DataSettings["candidates"]>) =>
    JSON.stringify([d.list ?? (d as {listId?: string}).listId, d.index?.instrument.instrumentId, d.index?.asOf, d.symbols?.map(symbolEntryId)]);
  const universeKey = (d: DataSettings) =>
    JSON.stringify([d.universe, d.list ?? d.listId, d.index?.instrument.instrumentId, d.index?.asOf, d.symbols?.map(symbolEntryId), d.candidates && membersKey(d.candidates)]);
  if (universeKey(a) !== universeKey(b)) {
    const before = universeText(b, lists ?? null) ?? "—";
    const after = universeText(a, lists ?? null) ?? "—";
    if (before !== after) out.push({label: t("Universe"), before, after});
    else out.push({label: t("Universe"), detail: t("Universe selection changed")});
  }
  if (a.timeframe !== b.timeframe) {
    out.push({label: t("Interval"), before: b.timeframe ?? "—", after: a.timeframe ?? "—"});
  }
  const periodStr = (d: DataSettings) =>
    d.since && d.until ? `${d.since} – ${d.until === "latest" ? t("latest") : d.until}` : d.since || d.until || "—";
  if (a.since !== b.since || a.until !== b.until) {
    out.push({label: t("Period"), before: periodStr(b), after: periodStr(a)});
  }
  const adjA = normAdjustment(a.adjustment);
  const adjB = normAdjustment(b.adjustment);
  if (adjA !== adjB) {
    out.push({label: t("Adjustment"), before: ADJUSTMENT_LABELS[adjB], after: ADJUSTMENT_LABELS[adjA]});
  }
  const filingA = a.filingDateMode ?? "strict";
  const filingB = b.filingDateMode ?? "strict";
  if (filingA !== filingB) {
    const labelOf = (m: string) => (m === "statutory_lag" ? t("Statutory deadline when unavailable") : t("Actual filing date only"));
    out.push({label: t("Filing dates"), before: labelOf(filingB), after: labelOf(filingA)});
  }
  const rawA = a.rawFinancials ?? [];
  const rawB = b.rawFinancials ?? [];
  if (JSON.stringify(rawA) !== JSON.stringify(rawB)) {
    const countLabel = (list: unknown[]) => (list.length === 0 ? t("None") : t("{count} items", {count: list.length}));
    out.push({label: t("Raw financial fields"), before: countLabel(rawB), after: countLabel(rawA)});
  }
  const exA = normExtras(a.extras);
  const exB = normExtras(b.extras);
  if (JSON.stringify(exA) !== JSON.stringify(exB)) {
    const fmt = (list: string[]) => (list.length === 0 ? t("None") : list.map(extraSeriesLabel).join(", "));
    out.push({label: t("Extra series"), before: fmt(exB), after: fmt(exA)});
  }
  const derA = normDerivedSeries(a.derivedSeries);
  const derB = normDerivedSeries(b.derivedSeries);
  if (JSON.stringify(derA) !== JSON.stringify(derB)) {
    const fmt = (list: ReturnType<typeof normDerivedSeries>) =>
      list.length === 0 ? t("None") : list.map(item => `${item.provider}.${item.key}`).join(", ");
    out.push({label: t("Derived series"), before: fmt(derB), after: fmt(derA)});
  }
  return out;
}

/** Serialize a string->string map identically to Python `json.dumps(mapping, sort_keys=True)`. */
export function pythonJsonDumpsSorted(mapping: Record<string, string>): string {
  const escape = (str: string) => {
    let out = '"';
    for (let i = 0; i < str.length; i += 1) {
      const code = str.charCodeAt(i);
      if (code === 0x22) out += '\\"';
      else if (code === 0x5c) out += "\\\\";
      else if (code === 0x08) out += "\\b";
      else if (code === 0x0c) out += "\\f";
      else if (code === 0x0a) out += "\\n";
      else if (code === 0x0d) out += "\\r";
      else if (code === 0x09) out += "\\t";
      else if (code < 0x20 || code >= 0x7f) out += "\\u" + code.toString(16).padStart(4, "0");
      else out += str[i];
    }
    return out + '"';
  };
  const compareCodePoints = (a: string, b: string) => {
    let i = 0;
    let j = 0;
    while (i < a.length && j < b.length) {
      const ca = a.codePointAt(i)!;
      const cb = b.codePointAt(j)!;
      if (ca !== cb) return ca - cb;
      i += ca > 0xffff ? 2 : 1;
      j += cb > 0xffff ? 2 : 1;
    }
    return a.length - b.length;
  };
  const keys = Object.keys(mapping).sort(compareCodePoints);
  return "{" + keys.map(k => `${escape(k)}: ${escape(mapping[k])}`).join(", ") + "}";
}

/** Compute the exact SHA-256 projectDigest matching backend `edit_files.project_digest`. */
export async function sourceIdentityDigest(identity: Record<string, string>): Promise<string | null> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) return null;
  const bytes = new TextEncoder().encode(pythonJsonDumpsSorted(identity));
  const buf = await subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(buf), b => b.toString(16).padStart(2, "0")).join("");
}

export interface RunIdentity {
  runId: string;
  projectDigest: string | null;
  bindings: [string, string][] | null;
}

/** Load frozen sourceIdentity digest and snapshot bindings from GET /runs/{id}?part=materials for accurate draft-vs-run diffs. */
export function useRunIdentity(ctx: ModuleContext, runId: string | null | undefined, summaryDigest?: string | null): RunIdentity | null {
  const [identity, setIdentity] = useState<RunIdentity | null>(null);
  useEffect(() => {
    if (!runId) {
      setIdentity(null);
      return;
    }
    let alive = true;
    void route<{data?: {sourceIdentity?: Record<string, string>; bindings?: unknown[]}}>(ctx, "GET", at`/runs/${runId}`, {part: "materials"})
      .then(async res => {
        if (!alive) return;
        const data = res.data;
        const rawBindings = Array.isArray(data?.bindings)
          ? data.bindings
              .filter((row): row is [string, string] => Array.isArray(row) && row.length >= 2 && typeof row[0] === "string" && typeof row[1] === "string")
          : null;
        let digest: string | null = summaryDigest ?? null;
        if (!digest && data?.sourceIdentity && typeof data.sourceIdentity === "object") {
          digest = await sourceIdentityDigest(data.sourceIdentity);
        }
        if (alive) setIdentity({runId, projectDigest: digest, bindings: rawBindings});
      })
      .catch(() => {
        if (alive) setIdentity({runId, projectDigest: summaryDigest ?? null, bindings: null});
      });
    return () => { alive = false; };
  }, [ctx, runId, summaryDigest]);
  return identity?.runId === runId ? identity : null;
}

/** Compare current upstream library snapshot bindings/inputs against a run's recorded bindings or libraryInputs. */
export function refDiffEntries(
  refs: ObjectRef[] | undefined,
  currentInputs: Record<string, string | null> | undefined,
  runBindings: [string, string][] | null | undefined,
  runInputs?: Record<string, string | null> | null,
): DiffEntry[] {
  const out: DiffEntry[] = [];
  if (runInputs && currentInputs) {
    const keys = new Set([...Object.keys(currentInputs), ...Object.keys(runInputs)]);
    for (const key of keys) {
      const a = currentInputs[key] ?? null;
      const b = runInputs[key] ?? null;
      if (a !== b) {
        const matchedRef = refs?.find(r => r.param === key || r.name === key || r.versionId === a);
        const label = matchedRef?.itemName || key;
        out.push({label, detail: t("Snapshot version changed")});
      }
    }
    if (out.length) return out;
  }
  if (runBindings && refs) {
    const currentSet = new Set(refs.map(r => r.versionId).filter(Boolean));
    const runSet = new Set(runBindings.map(([versionId]) => versionId).filter(Boolean));
    const differs = currentSet.size !== runSet.size || [...currentSet].some(id => !runSet.has(id));
    if (differs) {
      out.push({label: t("Library snapshots"), detail: t("Upstream snapshot versions changed")});
    }
  }
  return out;
}

/** Expandable indicator showing "Changed vs #N" with concise per-field draft differences. */
export function DraftDiffBadge({runNumber, diffs, fallbackText}: {
  runNumber: number; diffs: DiffEntry[]; fallbackText?: string;
}) {
  const [open, setOpen] = useState(false);
  const caption = t("Changed vs #{number}", {number: runNumber});
  if (!diffs.length) {
    return <span className="qw-modified">{fallbackText ?? caption}</span>;
  }
  return <TxPopover
    open={open}
    onOpenChange={setOpen}
    align="start"
    label={caption}
    className="qw-diff-pop"
    trigger={
      <TxButton variant="quiet" size="sm" className="qw-diff-trigger" title={caption}>
        <span className="qw-modified">{caption}</span>
        <TxIcon name="chevron-down" />
      </TxButton>
    }
  >
    <div className="qw-diff-head">{t("Draft changes since #{number}", {number: runNumber})}</div>
    <dl className="qw-diff-list">
      {diffs.map((item, idx) => (
        <div key={`${item.label}-${idx}`} className="qw-diff-row">
          <dt>{item.label}</dt>
          <dd>{item.detail ?? `${item.before ?? "—"} → ${item.after ?? "—"}`}</dd>
        </div>
      ))}
    </dl>
  </TxPopover>;
}

/** Non-intrusive background run completion helper: opens the run if user stayed on Work viewing the launch run, otherwise toasts "View #N". */
export function useRunCompletion(
  view: View,
  activeRunId: string | undefined,
  update: (patch: Partial<ShellState>) => void,
  toast: (options: TxToastOptions) => void,
) {
  const viewRef = useRef(view);
  const runIdRef = useRef(activeRunId);
  const updateRef = useRef(update);
  viewRef.current = view;
  runIdRef.current = activeRunId;
  updateRef.current = update;

  return useCallback((finishedRunId: string, runNumber: number | undefined, launchedFromRunId: string | undefined) => {
    const stayedInPlace = viewRef.current === "work" && (!runIdRef.current || runIdRef.current === launchedFromRunId || runIdRef.current === finishedRunId);
    if (stayedInPlace) {
      updateRef.current({runId: finishedRunId, runCell: undefined});
      return;
    }
    toast({
      id: `quant-run-done-${finishedRunId}`,
      title: runNumber != null ? t("Run #{number} finished", {number: runNumber}) : t("Run finished"),
      tone: "done",
      action: {
        label: runNumber != null ? t("View #{number}", {number: runNumber}) : t("View run"),
        onClick: () => updateRef.current({runId: finishedRunId, view: "work", runCell: undefined}),
      },
    });
  }, [toast]);
}

type Row = { id: string; number: number; createdAt: number; state: string };
export function RunContext<R extends Row>({run, runs, data, until, changed, diffs, comparison, onSelect, onCompare,
  comparable, extra}: {
  run: R; runs: R[]; data?: DataSettings; until?: string | null; changed: boolean; diffs?: DiffEntry[];
  comparison: R | null; onSelect(id: string): void; onCompare(id?: string): void;
  comparable(row: R): boolean; extra?: string;
}) {
  const choices = runs.map(row => ({id: row.id, label: "#" + row.number, detail: when(row.createdAt),
    checked: run.id === row.id, onSelect: () => onSelect(row.id)}));
  const others = runs.filter(row => run.id !== row.id && comparable(row));
  const normalized = data ? normalizeDataSettings(data) : undefined;
  const interval = normalized?.since && (until || normalized.until)
    ? normalized.since + " – " + (until || (normalized.until === "latest" ? t("latest") : normalized.until)) : "";
  const label = [extra, normalized && universeText(normalized, null), interval || when(run.createdAt)].filter(Boolean).join(" · ");
  const hasDiff = changed || Boolean(diffs && diffs.length > 0);
  return <div className="qw-run-context">
    <TxRunPicker run={"#" + run.number} items={choices} />
        <ReviewRunButton runId={run.id} state={run.state} />
    <span className="qw-run-label" title={label}>{label}</span>
    {hasDiff && <DraftDiffBadge runNumber={run.number} diffs={diffs ?? []} />}
    {others.length > 0 && comparable(run) && <TxCompare run={comparison ? "#" + comparison.number : null} items={[
      {id: "none", label: t("No comparison"), checked: !comparison, onSelect: () => onCompare()},
      ...others.map(row => ({id: row.id, label: "#" + row.number, detail: when(row.createdAt),
        checked: row.id === comparison?.id, onSelect: () => onCompare(row.id === comparison?.id ? undefined : row.id)})),
    ]} />}
  </div>;
}

/** Applying a run restores project text as well as settings. Keep this separate from applying a single axis. */
export function useRunRestore() {
  const [request, setRequest] = useState<{title: string; apply(): void} | null>(null);
  const confirmRestore = (title: string, apply: () => void) => setRequest({title, apply});
  const restoreDialog = <TxDialog open={!!request} title={t("Restore settings and project code?")}
    onOpenChange={open => {if (!open) setRequest(null);}}
    footer={<><TxButton onClick={() => setRequest(null)}>{t("Cancel")}</TxButton>
      <TxButton variant="primary" onClick={() => {setRequest(null); request?.apply();}}>{t("Apply run")}</TxButton></>}>
    <strong>{request?.title}</strong>
    <p>{t("This replaces the current settings, snapshot bindings and matching text files with the versions from this run.")}</p>
    <p className="fx-t2">{t("Shared code, extra files and non-text files stay as they are. No run will start.")}</p>
  </TxDialog>;
  return {confirmRestore, restoreDialog};
}

export function reviewName(name: string, number: number, combination?: string | null) {
  const short = (value: string, size: number) => Array.from(value).length <= size ? value : Array.from(value).slice(0, size - 1).join("") + "…";
  const suffix = " #" + number + (combination ? " · " + short(combination, 48) : "");
  return short(name, 120 - Array.from(suffix).length) + suffix;
}
