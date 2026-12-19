import { t } from "../i18n";
import { Fragment, useEffect, useMemo, useState } from "react";
import { TxButton, TxDialog, TxField, TxIcon, TxIconButton, TxInput, TxInspector, TxSection, TxSelect, TxSplit, TxStatus, TxSwitch, TxTable, TxTag, TxTd, TxTextarea, TxTh, TxToolbar } from "@talyx/sdk";
import {
  errorText, formatBytes, groupOf, heldBySource, kindLabel, listOf, marketCall, panelCall, testResultOf,
  type CoverageRow, type Library, type SelectionRow, type Source, type SourceTest, type TestResult,
} from "./data";
import { usePanelContext } from "./context";


/** A failed test is orange only when it needs handling; a rate limit waits, and what is not set up is just off. */
const failTone = (result: TestResult) => result.tone === "watch" ? "review" : result.tone === "off" ? "off" : "failed";

/** One status a row: while testing, the test; once tested, the round trip or why it did not get through (detail on hover);
    never tested, the connection state. */
export function StatusCell({ source, result, testing }: { source: Source; result?: TestResult; testing: boolean }) {
  if (testing) return <span className="tx-muted market-retry-status">{t("Testing")}</span>;
  if (!result) return <span className={source.retrying ? "market-retry-status tx-muted" : source.needsAction ? "market-source-error" : "tx-secondary"}>
    {source.enabled ? source.statusText : t("Off")}
  </span>;
  if (result.ms !== undefined && !result.fail) return <span className="market-latency" title={t("{ms} ms", {ms:result.ms})}>{t("Passed")}</span>;
  return <span className={result.tone === "off" ? "tx-secondary" : "market-source-error"} title={result.detail}>{result.fail ?? "—"}</span>;
}

interface Held { label: string; count: number; bytes: number }

const keyText = { none: "—", optional: t("Optional"), required: t("Required"), local: t("Local app") } as const;

type Band = "attention" | "used" | "setup" | "ended" | "off";
export const bands: { id: Band; label: string }[] = [
  { id: "attention", label: t("Needs attention") },
  { id: "used", label: t("In use") },
  { id: "setup", label: t("Not set up") },
  { id: "ended", label: t("Subscription ended") },
  { id: "off", label: t("Off") },
];

export function bandOf(source: Source): Band {
  if (!source.enabled) return "off";
  if (source.status === "ended") return "ended";
  if (source.status === "unreachable" || source.status === "key-rejected") return "attention";
  if (source.status === "needs-key" || source.status === "app-off") return "setup";
  return "used";
}

/** The sources by band, in the bands' order, empty bands left out: the panel's list and the settings page alike. */
export function groupsOf(sources: Source[]): { id: Band; label: string; sources: Source[] }[] {
  return bands.map(band => ({ ...band, sources: sources.filter(source => bandOf(source) === band.id) })).filter(band => band.sources.length > 0);
}

function marketName(code: string): string {
  if (code === "COIN" || code.toLowerCase() === "coin") return t.c("market", "Crypto");
  if (code === "FX") return t("FX and metals");
  if (code.toLowerCase() === "mt5:*") return t("MetaTrader 5");
  if (code.toLowerCase().startsWith("mt5:")) return `MT5 · ${code.slice(4)}`;
  return groupOf(code, null).label;
}

const marketText = (row: CoverageRow) => [...(row.scope.markets ?? []), ...(row.scope.venues ?? []).slice(0, 4)].map(marketName).join(", ")
  + ((row.scope.venues?.length ?? 0) > 4 ? ` +${row.scope.venues!.length - 4}` : "");
/** A declared depth: a start date, or an ISO duration back from now (P90D, PT5000M) in days or hours. */
export const depthText = (depth: string | undefined) => {
  if (!depth) return "";
  if (!depth.startsWith("P")) return t("From {year}", { year: depth.slice(0, 4) });
  const [, years, days, hours, minutes] = /^P(?:(\d+)Y)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$/.exec(depth) ?? [];
  const total = Number(years ?? 0) * 525_600 + Number(days ?? 0) * 1440 + Number(hours ?? 0) * 60 + Number(minutes ?? 0);
  return total >= 2880 ? t("{days} days back", { days: Math.round(total / 1440) }) : t("{hours} hours back", { hours: Math.round(total / 60) });
};
const coverageLabels: Record<string, string> = {
  "bars": t("bars"),
  "code_history": t("Ticker history"),
  "quotes": t("Quotes"),
  "trades": t("Trades"),
  "order_book": t("Order-book snapshots"),
  "funding_rate": t("Funding"),
  "open_interest": t("Open interest"),
  "actions": t("Corporate actions"),
  "classification": t("Industry classification"),
  "shares": t("Share capital"),
  "financials": t("Financials"),
  "members": t("Index members"),
  "listings": t("Symbol directory"),
  "dragon_tiger": t("Dragon-Tiger list"),
  "margin": t("Margin trading"),
  "st": t("ST status history"),
  "market_cap": t("Market cap"),
  "categories": t("Categories"),
  "earnings_dates": t("Earnings dates"),
  "daily": t("Daily"),
  "intraday": t("Intraday"),
  "realtime": t("Realtime"),
  "delayed": t("Delayed"),
  "none": t("Historical only"),
  "option_chain": t("Option chain"),
  "index_weights": t("Index weights"),
  "long_short_account_ratio": t("Long/short ratio"),
  "top_trader_account_ratio": t("Top trader accounts"),
  "top_trader_position_ratio": t("Top trader positions"),
  "taker_volume": t("Taker volume"),
  "option_metrics": t("Option metrics"),
};
const kindText = (row: CoverageRow) => row.kind === "bars"
  ? (row.periods ?? []).map(period => kindLabel("ohlcv", period.timeframe)).join(", ") || t("Bars") : coverageLabels[row.kind] ?? row.kind.replaceAll("_", " ");
const usedFor = (items: SelectionRow[]) => items.map(item => `${marketName(item.market)} ${coverageLabels[item.timeframes ?? item.kind] ?? item.timeframes ?? item.kind}`).join(" · ");

function settingChoiceLabel(name: string, choice: string): string {
  if (name === "timezoneRule") {
    if (choice === "auto") return t("Auto");
    if (choice === "ny17") return t("UTC+2, +3 in summer — New York close");
    if (choice === "eu") return t("UTC+2, +3 in summer — European dates");
    if (choice === "utc" || choice === "fixed:0") return "UTC";
    if (choice.startsWith("fixed:")) {
      const h = Number(choice.slice(6));
      if (Number.isFinite(h)) return h === 0 ? "UTC" : `UTC${h > 0 ? "+" : "−"}${Math.abs(h)}`;
    }
  }
  return choice;
}

export function Sources({ sources, selection, library, onChanged }: { sources: Source[]; selection: SelectionRow[]; library: Library | null; onChanged: () => Promise<void> }) {
  const ctx = usePanelContext();
  const [local, held] = useMemo(() => {
    const sets: Record<string, Held[]> = library ? heldBySource(library) : {};
    return [Object.fromEntries(Object.entries(sets).map(([source, items]) => [source, items.reduce((sum, item) => sum + item.bytes, 0)])), sets];
  }, [library]);
  const [open, setOpen] = useState<string>(() => {
    if (typeof window !== "undefined" && window.innerWidth <= 960) return "";
    return sources.find(source => bandOf(source) === "attention")?.id ?? "";
  });
  const [width, setWidth] = useState(452);
  const [results, setResults] = useState<Record<string, TestResult>>({});
  const [testing, setTesting] = useState<Set<string>>(new Set());
  const [testedAt, setTestedAt] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const current = sources.find(source => source.id === open);
  const uses = (id: string) => selection.filter(item => item.source?.sourceId === id);

  const finish = (ids: string[], tests: SourceTest[]) => {
    setResults(previous => ({ ...previous, ...Object.fromEntries(tests.map(test => [test.source, testResultOf(test)])) }));
    setTesting(previous => { const next = new Set(previous); ids.forEach(id => next.delete(id)); return next; });
  };
  const test = (ids: string[]): Promise<void> => {
    const all = ids.length > 1;
    setTesting(previous => new Set([...previous, ...ids]));
    setProblem(null);
    return marketCall(ctx, "write_source", { operation: all ? { op: "test_all" } : { op: "test", sources: listOf<[string, ...string[]]>(ids, 1, Infinity) } })
      .then(result => { finish(ids, result.tests); if (all) setTestedAt(new Date().toTimeString().slice(0, 5)); })
      .catch(error => { finish(ids, []); setProblem(errorText(error)); })
      .finally(() => void onChanged());
  };
  const use = (id: string, on: boolean) => {
    setProblem(null);
    void marketCall(ctx, "write_source", { operation: { op: on ? "enable" : "disable", source: id } })
      .catch(error => setProblem(errorText(error))).finally(() => void onChanged());
  };
  const configure = async (id: string, settings: Record<string, unknown>) => {
    setProblem(null);
    const clearing = Object.values(settings).length > 0 && Object.values(settings).every(value => value === null);
    if (!clearing) setTesting(previous => new Set([...previous, id]));
    try {
      const answer = (await panelCall(ctx, "configure", { source: id, settings })) as { changed: boolean; test?: SourceTest };
      if (clearing) {
        setResults(previous => { const next = { ...previous }; delete next[id]; return next; });
      } else if (answer.test) {
        finish([id], [answer.test]);
      } else {
        await test([id]);
      }
    } catch (error) {
      finish([id], []);
      setProblem(errorText(error));
    }
    await onChanged();
  };
  const reconnect = (id: string) => void marketCall(ctx, "write_source", { operation: { op: "reconnect", source: id } })
    .catch(error => setProblem(errorText(error))).finally(() => void onChanged());
  const remove = (id: string) => void marketCall(ctx, "write_data", { operation: { op: "delete", sourceId: id } })
    .catch(error => setProblem(errorText(error))).finally(() => void onChanged());
  const answered = sources.filter(source => results[source.id]?.ms !== undefined).length;

  return <div className="market-sources-view">
    <TxSplit sidePosition="end" sideLabel="Source" width={width} onWidth={setWidth} min={280} max={720} mainMin={320} sideHidden={!current}
      side={current && <SourceDetail key={current.id} source={current} bytes={local[current.id] ?? 0} held={held[current.id] ?? []} uses={uses(current.id)}
        result={results[current.id]} testing={testing.has(current.id)} onTest={() => test([current.id])} onUse={on => use(current.id, on)}
        onConfigure={settings => configure(current.id, settings)} onReconnect={() => reconnect(current.id)} onDelete={() => remove(current.id)} onClose={() => setOpen("")} />}>
      <TxToolbar label={t("Sources")} density="compact">
        <TxButton variant="tool" loading={testing.size > 1} onClick={() => test(sources.map(source => source.id))}><TxIcon name="refresh" />{t("Test all")}</TxButton>
        {testedAt && testing.size === 0 && <span className="tx-toolbar-text tx-num">{t("{answered} of {sourcesCount} answered · {testedAt}", { answered, sourcesCount: sources.length, testedAt })}</span>}
        {problem && <TxStatus tone="failed" label={problem} />}
      </TxToolbar>
      <div className="market-list">
        <TxTable className="market-sources" stickyHead density="compact">
          <colgroup><col className="market-col-use" /><col className="market-col-name" /><col className="market-col-state" /><col /><col className="market-col-local" /><col className="market-col-key" /></colgroup>
          <thead><tr><TxTh>{t("Use")}</TxTh><TxTh>{t("Source")}</TxTh><TxTh>{t("Status")}</TxTh><TxTh>{t("Used for")}</TxTh><TxTh numeric>{t("Local data")}</TxTh><TxTh>{t("Key")}</TxTh></tr></thead>
          <tbody>{groupsOf(sources).map(({ sources: rows, ...band }) => {
            return <Fragment key={band.id}>
              <tr className="market-group"><TxTd colSpan={6}>{band.label}<span className="tx-muted tx-num market-group-count">{rows.length}</span></TxTd></tr>
              {rows.map(source => {
                const bytes = local[source.id] ?? 0;
                return <tr key={source.id} className="market-source-row" data-off={!source.enabled} data-selected={open === source.id} onClick={() => setOpen(source.id)}>
                  <TxTd onClick={event => event.stopPropagation()}><TxSwitch hideLabel label={t("Use {name}", { name: source.name })} checked={source.enabled} onCheckedChange={on => use(source.id, on)} /></TxTd>
                  <TxTd><span className="market-source-name"><span className="tx-cell-name market-clip">{source.name}</span>{source.paid && <TxTag tone="muted">{t("Paid")}</TxTag>}</span></TxTd>
                  <TxTd><StatusCell source={source} result={results[source.id]} testing={testing.has(source.id)} /></TxTd>
                  <TxTd className="market-clip tx-secondary" title={usedFor(uses(source.id))}>{!source.enabled || source.status === "ended" ? "" : usedFor(uses(source.id))}</TxTd>
                  <TxTd numeric className="tx-secondary">{bytes ? formatBytes(bytes) : <span className="tx-muted">—</span>}</TxTd>
                  <TxTd className="tx-secondary">{source.keySet ? t("Set") : keyText[source.key]}</TxTd>
                </tr>;
              })}
            </Fragment>;
          })}</tbody>
        </TxTable>
      </div>
    </TxSplit>
  </div>;
}

/** The detail's test answer: works with the round trip, or the reason and its detail. */
function TestLine({ result, testing }: { result?: TestResult; testing: boolean }) {
  if (testing || !result) return <div className="market-test"><TxStatus tone="busy" label={t("Testing")} /></div>;
  if (result.ms === undefined || result.fail) return <div className="market-test" title={result.detail}><TxStatus tone={failTone(result)} label={result.fail ?? "—"} /></div>;
  return <div className="market-test">
    <span className="market-fact-status"><TxStatus tone="done" label={t("Passed")} /><span className="tx-num market-latency">{t("{ms} ms", { ms: result.ms })}</span></span>
  </div>;
}

/** A source's declared settings, its key first (typed only, never shown back), saved together and then tested. */
export function SourceFields({ source, result, testing, onSave }: {
  source: Source; result?: TestResult; testing: boolean; onSave: (settings: Record<string, unknown>) => Promise<void>;
}) {
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const fields = source.settings.schema;
  const secrets = fields.filter(item => item.secret), plain = fields.filter(item => !item.secret);
  const configuredSet = new Set(source.settings.configuredSecrets ?? (source.keySet && secrets.length === 1 ? [secrets[0]!.name] : []));
  const keyed = source.key === "optional" || source.key === "required";
  const resetKey = JSON.stringify([
    source.id,
    Object.entries(source.settings.values ?? {}).sort(([a], [b]) => a.localeCompare(b)),
    [...configuredSet].sort(),
  ]);
  useEffect(() => {
    setDraft({});
  }, [resetKey]);
  const save = () => {
    const values: Record<string, unknown> = {};
    for (const item of fields) {
      const raw = draft[item.name];
      if (raw === undefined) continue;
      if (item.secret) {
        if (typeof raw === "string" && raw.trim().length > 0) values[item.name] = raw.trim();
        continue;
      }
      const baseVal = source.settings.values[item.name] ?? item.default ?? null;
      const baseText = baseVal !== null && baseVal !== undefined ? String(baseVal) : "";
      if (item.type === "boolean") {
        values[item.name] = Boolean(raw);
      } else if (item.type === "integer") {
        const text = String(raw).trim();
        if (!text) {
          if (!item.required && baseText !== "") values[item.name] = null;
          continue;
        }
        const parsed = Number(text);
        if (!Number.isInteger(parsed) || (item.name === "requestsPerMinute" && parsed < 1)) continue;
        if (baseVal === null || baseVal === undefined || parsed !== Number(baseVal)) {
          values[item.name] = parsed;
        }
      } else {
        const text = item.choices ? String(raw) : String(raw).trim();
        if (text === "") {
          if (!item.required && baseText !== "") values[item.name] = null;
          continue;
        }
        if (text !== baseText) values[item.name] = text;
      }
    }
    if (!Object.keys(values).length) return;
    void onSave(values).then(() => setDraft({}));
  };
  const clearKey = (fieldName?: string) => {
    const cleared = fieldName
      ? { [fieldName]: null }
      : Object.fromEntries(secrets.map(item => [item.name, null]));
    void onSave(cleared).then(() => setDraft({}));
  };
  const showResult = Boolean(testing || (result && !(source.status === "needs-key" && result.tone === "off")));
  return <>
    {secrets.map(item => {
      const isSet = configuredSet.has(item.name);
      return <div key={item.name} className="market-key-row">
        {item.multiline
          ? <TxTextarea aria-label={t(item.label)} rows={4} value={String(draft[item.name] ?? "")}
              placeholder={isSet ? t("Stored — paste to replace") : t("Paste PEM private key")}
              onChange={event => setDraft({ ...draft, [item.name]: event.target.value })} />
          : <TxInput type="password" aria-label={t(item.label)} value={String(draft[item.name] ?? "")}
              placeholder={isSet ? t("•••••••••••••••• (set)") : t("Paste {label}", { label: t(item.label) })}
              autoComplete="new-password" onChange={event => setDraft({ ...draft, [item.name]: event.target.value })} />}
        {isSet && secrets.length > 1 && <TxButton size="sm" variant="quiet" disabled={testing} onClick={() => clearKey(item.name)}>{t("Clear {label}", { label: t(item.label) })}</TxButton>}
      </div>;
    })}
    {plain.map(item => <TxField key={item.name} label={t(item.label)}>{item.type === "boolean"
      ? <TxSwitch hideLabel label={t(item.label)} checked={Boolean(draft[item.name] ?? source.settings.values[item.name] ?? item.default ?? false)}
          onCheckedChange={next => setDraft({ ...draft, [item.name]: next })} />
      : item.choices
        ? <TxSelect value={String(draft[item.name] ?? source.settings.values[item.name] ?? item.default ?? "")} onChange={event => setDraft({ ...draft, [item.name]: event.target.value })}>
          {item.choices.map(choice => <option key={choice} value={choice}>{settingChoiceLabel(item.name, choice)}</option>)}</TxSelect>
        : <TxInput numeric={item.type === "integer"} value={String(draft[item.name] ?? source.settings.values[item.name] ?? item.default ?? "")}
          onChange={event => setDraft({ ...draft, [item.name]: event.target.value })} />}</TxField>)}
    <div className="market-key-actions">
      <TxButton size="sm" variant={source.keySet || !keyed ? "default" : "primary"} loading={testing} onClick={save}>{t("Save and test")}</TxButton>
      {configuredSet.size > 0 && secrets.length === 1 && <TxButton size="sm" variant="quiet" disabled={testing} onClick={() => clearKey()}>{t("Clear key")}</TxButton>}
    </div>
    {showResult && <TestLine result={result} testing={testing} />}
  </>;
}

function SourceDetail({ source, bytes, held, uses, result, testing, onTest, onUse, onConfigure, onReconnect, onDelete, onClose }: {
  source: Source; bytes: number; held: Held[]; uses: SelectionRow[]; result?: TestResult; testing: boolean; onTest: () => void; onUse: (on: boolean) => void;
  onConfigure: (settings: Record<string, unknown>) => Promise<void>; onReconnect: () => void; onDelete: () => void; onClose: () => void;
}) {
  const fields = source.settings.schema;
  const keyed = source.key === "optional" || source.key === "required";
  const live = source.coverage.some(row => row.live !== "none");
  const lastResult = result ?? (source.lastTest ? testResultOf(source.lastTest) : undefined);
  const [deleting, setDeleting] = useState(false);
  return <TxInspector header={<>
    <span className="tx-cell-name">{source.name}</span>{source.paid && <TxTag tone="muted">{t("Paid")}</TxTag>}
    <span className="tx-spacer" />
    <TxSwitch label={t("Use")} checked={source.enabled} onCheckedChange={onUse} />
    <TxIconButton size="sm" icon="close" label={t("Close source")} onClick={onClose} />
  </>}>
    <TxSection>
      <span className="market-source-status"><StatusCell source={source} testing={false} />
        <span className="tx-spacer" />
        {source.status === "unreachable" && <TxButton size="sm" variant="quiet" onClick={onReconnect}><TxIcon name="refresh" />{t("Reconnect")}</TxButton>}
        {!fields.length && <TxButton size="sm" loading={testing} onClick={onTest}>{t("Test")}</TxButton>}</span>
      {!fields.length && (lastResult || testing) && <TestLine result={lastResult} testing={testing} />}
    </TxSection>
    {fields.length > 0 && <TxSection title={source.key === "local" ? t("Connection") : keyed ? t("Key") : t("Settings")}>
      <SourceFields source={source} result={lastResult} testing={testing} onSave={onConfigure} />
    </TxSection>}
    {uses.length > 0 && source.enabled && <TxSection title={t("Market uses it for")}>
      <TxTable density="compact">
        <tbody>{uses.map(item => <tr key={item.market + item.kind + (item.timeframes ?? "")}>
          <TxTd className="tx-cell-name">{marketName(item.market)} · {coverageLabels[item.timeframes ?? item.kind] ?? item.timeframes ?? item.kind}</TxTd><TxTd className="tx-secondary tx-cell-wrap">{item.reason}</TxTd>
        </tr>)}</tbody>
      </TxTable>
    </TxSection>}
    <TxSection title={t("Gives")}>
      {source.coverage.length ? <TxTable density="compact">
        <thead><tr><TxTh>{t.c("venue", "Market")}</TxTh><TxTh>{t("Data")}</TxTh><TxTh>{t("History")}</TxTh>{live && <TxTh>{t("Live")}</TxTh>}</tr></thead>
        <tbody>{source.coverage.map((row, index) => <tr key={index}>
          <TxTd className="tx-cell-wrap">{marketText(row)}</TxTd><TxTd className="tx-cell-wrap">{kindText(row)}</TxTd>
          <TxTd className="tx-secondary">{row.historyRole === "recent_only" ? t("Recent only") : depthText(row.periods?.[0]?.depth)}</TxTd>
          {live && <TxTd className="tx-secondary">{row.live === "none" ? t("Historical only") : coverageLabels[row.live] ?? row.live}</TxTd>}
        </tr>)}</tbody>
      </TxTable> : <span className="tx-secondary">{source.status === "needs-key" ? t("Set the key to see what it gives") : t("Nothing declared")}</span>}
    </TxSection>
    {bytes > 0 && <TxSection title={t("Local data")} actions={<TxButton size="sm" variant={source.status === "ended" ? "default" : "quiet"} onClick={() => setDeleting(true)}><TxIcon name="trash" />{t("Delete {bytes}", { bytes: formatBytes(bytes) })}</TxButton>}>
      {held.length > 0 && <TxTable density="compact">
        <tbody>{held.map(item => <tr key={item.label}>
          <TxTd className="tx-cell-name">{item.label}</TxTd><TxTd numeric className="tx-secondary">{item.count.toLocaleString("en-US")}</TxTd><TxTd numeric className="tx-secondary">{formatBytes(item.bytes)}</TxTd>
        </tr>)}</tbody>
      </TxTable>}
    </TxSection>}
    <TxDialog open={deleting} onOpenChange={setDeleting} title={t("Delete {name}'s local data?", { name: source.name })} footer={<>
      <TxButton size="sm" variant="quiet" onClick={() => setDeleting(false)}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" onClick={() => { setDeleting(false); onDelete(); }}>{t("Delete {bytes}", { bytes: formatBytes(bytes) })}</TxButton>
    </>}>
      {held.slice(0, 6).map(item => <div key={item.label}>{item.label} · {item.count.toLocaleString("en-US")}</div>)}
      {held.length > 6 && <div className="tx-muted">{t("and {count} more", { count: held.length - 6 })}</div>}
      <div className="tx-secondary">{t("The instruments stay; downloaded rows are fetched again when needed.")}</div>
    </TxDialog>
  </TxInspector>;
}
