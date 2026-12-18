/* Market Data panel · Sources tab: data source list, status details, per-source proxy routing, and MT5 terminal control. */
import { Fragment, useContext, useEffect, useState, type MutableRefObject } from "react";
import {
  ModuleContextProvider, TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton, TxInput,
  TxSegmented, TxSelect, TxSwitch, TxTooltip,
} from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, marketCall, panelCall } from "../panel/data";
import {
  basisLabel, datasetKindLabel, liveModeLabel, marketLabel,
  type LiveCoverageRow, type LiveSourceRow, type Mt5CachedStatus, type SourceNetworkConfig,
} from "./dataPanelShared";
import { num } from "./format";
import { QuoteTable, type Column } from "./QuoteTable";
import {
  isSelectedMt5Terminal, isSourceBroken, resolveSelectedSourceId, sourceErrorHint,
} from "./sourceHealth";

const TZ_OFFSETS = Array.from({ length: 27 }, (_, i) => i - 12);
const formatUtc = (h: number) => h === 0 ? "UTC" : `UTC${h > 0 ? "+" : "−"}${Math.abs(h)}`;

function LiveMt5Detail({
  mt5, onConfigure, onLaunch, busy, launching,
}: {
  mt5: Mt5CachedStatus;
  onConfigure: (settings: Record<string, string | number | boolean | null>) => Promise<void>;
  onLaunch: () => void;
  busy: boolean;
  launching: boolean;
}) {
  const terminals = mt5.terminals ?? [];
  const effectiveRule = mt5.effectiveTimezoneRule || (mt5.timezoneRule && mt5.timezoneRule !== "auto" ? mt5.timezoneRule : "");
  const [editingTz, setEditingTz] = useState(Boolean(mt5.needsTimezoneSelection));
  const [rule, setRule] = useState<string>(effectiveRule.startsWith("fixed:") ? "fixed" : (effectiveRule || "ny17"));
  const [offset, setOffset] = useState<number>(() => {
    if (effectiveRule.startsWith("fixed:")) return Number(effectiveRule.slice(6)) || 0;
    return 3;
  });

  useEffect(() => {
    if (mt5.needsTimezoneSelection) setEditingTz(true);
  }, [mt5.needsTimezoneSelection]);

  const tzOptions = [
    { id: "ny17", label: t("UTC+2, +3 in summer — New York close") },
    { id: "eu", label: t("UTC+2, +3 in summer — European dates") },
    { id: "utc", label: t("UTC") },
    { id: "fixed", label: t("Fixed offset…") },
  ];

  const applyClock = () => {
    const value = rule === "fixed" ? `fixed:${offset}` : rule;
    void onConfigure({ timezoneRule: value }).then(() => setEditingTz(false)).catch(() => undefined);
  };

  return <>
    {!mt5.running && <div className="mkb-f-sec">
      <h3>
        {t("Status")}
        <span>{launching ? t("Connecting") : t("Not running")}</span>
      </h3>
      <div className="mkb-dp-acts">
        <TxButton size="sm" variant="primary" loading={launching} disabled={busy || launching} onClick={onLaunch}>
          <TxIcon name="play" /><span>{t("Start MT5")}</span>
        </TxButton>
      </div>
    </div>}
    {terminals.length > 0 && <div className="mkb-f-sec">
      <h3>{t("Terminal")}</h3>
      <div className="mkb-dp-terms" role="listbox" aria-label={t("Terminal")}>
        {terminals.map(term => {
          const selected = isSelectedMt5Terminal(term.path, mt5.selectedPath, mt5.path);
          return <div
            key={term.path}
            className="mkb-dp-pick mkb-dp-term-item"
            role="option"
            aria-selected={selected}
            data-on={selected ? "" : undefined}
            title={term.path}
            onClick={() => void onConfigure({ terminalPath: term.path })}
          >
            <div className="mkb-dp-term-main">
              <span className="mkb-dp-term-name">{term.server || term.folder || term.label || term.path}</span>
              <span className="mkb-dp-term-path mkb-num" title={term.path}>{term.path}</span>
            </div>
            {term.account && <span className="mkb-num">{term.account}</span>}
          </div>;
        })}
      </div>
    </div>}
    <div className="mkb-f-sec">
      <h3>
        {t("Server time")}
        <span>{mt5.timezoneInferred ? t("inferred from its bars") : (effectiveRule ? t("chosen") : t("not set"))}</span>
      </h3>
      {!editingTz && effectiveRule ? <>
        <div className="mkb-dp-clock">
          <span>{t("Time zone")}</span><span>{mt5.timezoneLabel || effectiveRule}</span>
          {mt5.server && <><span>{t("Server")}</span><span>{mt5.server}</span></>}
          {mt5.maxbars != null && <><span>{t("Max bars")}</span><span className="mkb-num">{mt5.maxbars > 0 ? num(mt5.maxbars, 0) : t("Unlimited")}</span></>}
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" variant="quiet" onClick={() => setEditingTz(true)}><span>{t("Change")}</span></TxButton>
        </div>
      </> : <>
        <p className="mkb-dp-say">{t("Its bars do not show which clock this server keeps. Pick the one it uses:")}</p>
        <div className="mkb-dp-rules" role="radiogroup" aria-label={t("Server time")}>
          {tzOptions.map(opt => <div key={opt.id} className="mkb-dp-pick" role="radio" aria-checked={rule === opt.id}
            data-on={rule === opt.id ? "" : undefined} onClick={() => setRule(opt.id)}>
            <span>{opt.label}</span>
            {opt.id === "fixed" && rule === "fixed" && <TxSelect aria-label={t("Offset")} value={String(offset)}
              onChange={e => setOffset(Number(e.target.value))} onClick={e => e.stopPropagation()}>
              {TZ_OFFSETS.map(h => <option key={h} value={h}>{formatUtc(h)}</option>)}
            </TxSelect>}
          </div>)}
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" variant="primary" disabled={!rule || busy} onClick={applyClock}><span>{t("Use this clock")}</span></TxButton>
        </div>
      </>}
    </div>
  </>;
}

function LiveSourceNetworkSection({
  sourceId, network, busy, onSaved,
}: {
  sourceId: string;
  network: SourceNetworkConfig;
  busy: boolean;
  onSaved: () => void;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [mode, setMode] = useState<"global" | "direct" | "custom">(network.mode);
  const [protocol, setProtocol] = useState<"http" | "socks5">(network.protocol);
  const [host, setHost] = useState(network.host || "127.0.0.1");
  const [port, setPort] = useState(String(network.port || 7890));
  const [username, setUsername] = useState(network.username || "");
  const [password, setPassword] = useState("");
  const [clearPassword, setClearPassword] = useState(false);
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    setMode(network.mode);
    setProtocol(network.protocol);
    setHost(network.host || "127.0.0.1");
    setPort(String(network.port || 7890));
    setUsername(network.username || "");
    setPassword("");
    setClearPassword(false);
    setErr(null);
  }, [sourceId, network.mode, network.protocol, network.host, network.port, network.username, network.passwordConfigured]);

  const parsedPort = (): number | null => {
    const n = Number(port.trim());
    return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : null;
  };

  const dirty = mode !== network.mode || (mode === "custom" && (
    protocol !== network.protocol
    || host.trim() !== network.host
    || parsedPort() !== network.port
    || username.trim() !== network.username
    || password.length > 0
    || clearPassword
  ));

  const save = async (nextMode: "global" | "direct" | "custom", rollbackMode?: "global" | "direct" | "custom") => {
    setErr(null);
    if (nextMode === "custom") {
      const p = parsedPort();
      if (!host.trim()) { setErr(t("Enter a proxy host address, such as 127.0.0.1.")); return; }
      if (p === null) { setErr(t("Port must be an integer between 1 and 65535.")); return; }
      setSaving(true);
      try {
        await panelCall(ctx, "configure_network", {
          source: sourceId,
          mode: "custom",
          protocol,
          host: host.trim(),
          port: p,
          username: username.trim(),
          clearPassword,
          ...(password ? { password } : {}),
        });
        setPassword("");
        setClearPassword(false);
        onSaved();
      } catch (e) {
        setErr(errorText(e));
      } finally {
        setSaving(false);
      }
      return;
    }
    setSaving(true);
    try {
      await panelCall(ctx, "configure_network", { source: sourceId, mode: nextMode });
      onSaved();
    } catch (e) {
      if (rollbackMode) setMode(rollbackMode);
      setErr(errorText(e));
    } finally {
      setSaving(false);
    }
  };

  const tunHint = t("Bypasses system and app proxy settings only. If your proxy app enables TUN virtual adapter mode, configure split routing in the proxy app.");

  return <div className="mkb-f-sec">
    <h3>
      {t("Network route")}
      {mode === "direct" && (
        <TxTooltip label={tunHint}>
          <span className="mkb-dp-route-tip" tabIndex={0}>{t("TUN note")}</span>
        </TxTooltip>
      )}
    </h3>
    <div className="mkb-dp-route">
      <TxSegmented
        size="sm"
        label={t("Network route")}
        value={mode}
        onChange={next => {
          const prevMode = mode;
          const m = next as "global" | "direct" | "custom";
          setMode(m);
          setErr(null);
          if (m !== "custom") void save(m, prevMode);
        }}
        options={[
          { value: "global", label: t("Follow global") },
          { value: "direct", label: t("Direct") },
          { value: "custom", label: t("Custom proxy") },
        ]}
      />
      {mode === "custom" && <div className="mkb-dp-route-form">
        <div className="mkb-dp-route-row">
          <TxSegmented
            size="sm"
            label={t("Protocol")}
            value={protocol}
            onChange={next => setProtocol(next as "http" | "socks5")}
            options={[
              { value: "http", label: "HTTP" },
              { value: "socks5", label: "SOCKS5" },
            ]}
          />
          <TxInput
            aria-label={t("Host")}
            placeholder="127.0.0.1"
            value={host}
            onChange={e => setHost(e.target.value)}
          />
          <TxInput
            aria-label={t("Port")}
            className="mkb-dp-route-port"
            type="number"
            placeholder="7890"
            value={port}
            onChange={e => setPort(e.target.value)}
          />
        </div>
        <div className="mkb-dp-route-row">
          <TxInput
            aria-label={t("Username")}
            placeholder={t("Username (optional)")}
            autoComplete="off"
            value={username}
            onChange={e => setUsername(e.target.value)}
          />
          <TxInput
            aria-label={t("Password")}
            type="password"
            autoComplete="new-password"
            placeholder={network.passwordConfigured && !clearPassword ? t("•••••••• (set)") : t("Password (optional)")}
            value={password}
            onChange={e => { setPassword(e.target.value); setClearPassword(false); }}
          />
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" variant="primary" loading={saving} disabled={busy || (!dirty && network.mode === "custom")} onClick={() => void save("custom")}>
            <span>{t("Save route")}</span>
          </TxButton>
          {network.passwordConfigured && !clearPassword && (
            <TxButton size="sm" variant="quiet" disabled={busy || saving} onClick={() => { setPassword(""); setClearPassword(true); }}>
              <span>{t("Clear password")}</span>
            </TxButton>
          )}
        </div>
      </div>}
      {err && <span className="mkb-fixing">{err}</span>}
    </div>
  </div>;
}

export function DataSourcesTab({
  sources, loaded, loadError, initialSourceId, narrow, onRefresh, onEscapeRef,
}: {
  sources: LiveSourceRow[];
  loaded: boolean;
  loadError: string | null;
  initialSourceId?: string | null;
  narrow: boolean;
  onRefresh: () => void;
  onEscapeRef: MutableRefObject<(() => boolean) | null>;
}) {
  const ctx = useContext(ModuleContextProvider)!;
  const [chosenId, setChosenId] = useState<string | null>(initialSourceId ?? null);
  const [drawerOpen, setDrawerOpen] = useState<boolean>(Boolean(initialSourceId));
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [secretDraft, setSecretDraft] = useState("");
  const [launching, setLaunching] = useState(false);
  const [confirmDeleteSource, setConfirmDeleteSource] = useState<LiveSourceRow | null>(null);

  useEffect(() => {
    if (initialSourceId) {
      setChosenId(initialSourceId);
      setDrawerOpen(true);
    }
  }, [initialSourceId]);

  // Pin an explicit chosenId once sources load in wide mode so subsequent status re-sorting never jumps back to index 0.
  useEffect(() => {
    if (sources.length === 0) return;
    setChosenId(prev => resolveSelectedSourceId(sources, prev, initialSourceId, !narrow));
  }, [sources, initialSourceId, narrow]);

  // Collapse drawer automatically when resizing into narrow mode so the table is never occluded by default.
  useEffect(() => {
    if (narrow && !initialSourceId) setDrawerOpen(false);
  }, [narrow, initialSourceId]);

  useEffect(() => {
    onEscapeRef.current = () => {
      if (narrow && drawerOpen) {
        setDrawerOpen(false);
        return true;
      }
      return false;
    };
    return () => { onEscapeRef.current = null; };
  }, [narrow, drawerOpen, onEscapeRef]);

  const effectiveId = resolveSelectedSourceId(sources, chosenId, null, !narrow);
  const s = effectiveId ? sources.find(x => x.source.sourceId === effectiveId) ?? null : null;
  const showSide = !narrow || (drawerOpen && Boolean(s));

  useEffect(() => { setSecretDraft(""); setProblem(null); }, [s?.source.sourceId]);

  const writeSource = async (operation: ContractTypes["write_source"]["input"]["operation"]) => {
    if (s) setChosenId(s.source.sourceId);
    setBusy(true); setProblem(null);
    try {
      await marketCall(ctx, "write_source", { operation });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const launchSource = async (sourceId: string) => {
    setChosenId(sourceId);
    setLaunching(true); setProblem(null);
    try {
      await createClient(ctx).launch_source({ source: sourceId });
      window.setTimeout(onRefresh, 1500);
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setLaunching(false);
    }
  };

  const saveSecret = async () => {
    if (!s || !secretDraft.trim()) return;
    setChosenId(s.source.sourceId);
    const secretField = s.settings.schema.find(item => item.secret)?.name || "api_key";
    setBusy(true); setProblem(null);
    try {
      await panelCall(ctx, "configure", { source: s.source.sourceId, settings: { [secretField]: secretDraft.trim() } });
      setSecretDraft("");
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const deleteSourceData = async (sourceId: string) => {
    setChosenId(sourceId);
    setBusy(true); setProblem(null);
    try {
      await panelCall(ctx, "delete_source_data", { source: sourceId });
      setConfirmDeleteSource(null);
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const coverageScopeLabel = (c: LiveCoverageRow) => {
    const names = [...new Set([...(c.scope.markets ?? []), ...(c.scope.venues ?? [])].map(marketLabel))];
    if (!names.length) return t("All markets");
    return names.length > 4 ? `${names.slice(0, 4).join(", ")} +${names.length - 4}` : names.join(", ");
  };

  const givesSummary = (x: LiveSourceRow) => {
    const markets = [...new Set(x.coverage.flatMap(c => [...(c.scope.markets ?? []), ...(c.scope.venues ?? [])]).map(marketLabel))];
    if (!markets.length) return "—";
    return markets.length > 3 ? `${markets.slice(0, 3).join(", ")} +${markets.length - 3}` : markets.join(", ");
  };

  const stateCell = (x: LiveSourceRow) => {
    if (x.source.sourceId === "mt5") {
      if (launching) return <span className="q3t">{t("Connecting")}</span>;
      if (!x.mt5?.running) return <span className="q3t">{t("Not running")}</span>;
      if (x.mt5.earliest1mMonth) {
        return <TxTooltip label={t("The terminal gives at most {max} bars a chart (Tools › Options › Charts › Max bars in chart), so 1-minute bars reach back to {month}. Set it to Unlimited to get earlier ones.", { max: num(x.mt5.maxbars ?? 100000, 0), month: x.mt5.earliest1mMonth })}>
          <span className="q3t mkb-dp-limit">{t("Bars from {month}", { month: x.mt5.earliest1mMonth })}</span>
        </TxTooltip>;
      }
      return <span className="q3t">{x.mt5.server || t("Connected")}</span>;
    }
    if (!x.enabled) return null;
    if (isSourceBroken(x)) return <span className="mkb-fixing">{t("Failed")}</span>;
    if (x.lastTest?.tests?.length) return <span className="q3t">{t("OK")}</span>;
    return <span className="q3t">{t("Not tested")}</span>;
  };

  const columns: Column<LiveSourceRow>[] = [
    { key: "name", label: t("Source"), w: narrow ? 176 : 228, cell: x => t(x.source.name), cls: "k" },
    { key: "gives", label: t("Gives"), w: 0, cell: givesSummary, cls: "txt", thCls: "txt" },
    {
      key: "key", label: t("Key"), w: narrow ? 116 : 132,
      cell: x => x.credentials === "none" ? t("None needed") : x.keyConfigured ? t("Set") : t("Not set"),
      cls: x => x.credentials !== "none" && !x.keyConfigured ? "txt q3t" : "txt", thCls: "txt",
    },
    ...(narrow ? [] : [{ key: "series", label: t("In use by"), w: 84, numeric: true, cell: (x: LiveSourceRow) => x.held ? num(x.held, 0) : "–", cls: "q" }]),
    { key: "state", label: "", w: narrow ? 140 : 180, cell: stateCell, cls: "txt", thCls: "txt" },
  ];

  const failMessage = s && isSourceBroken(s) ? sourceErrorHint(s) : null;
  const remedy = s?.problem?.remedy ?? null;

  return <div className="mkb-dp">
    <div className="mkb-dp-main">
      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      {!loaded && sources.length === 0 ? (
        <div className="mkb-dp-loading"><TxEmpty title={t("Loading…")} /></div>
      ) : loadError && sources.length === 0 ? (
        <div className="mkb-dp-loading">
          <TxEmpty title={t("Couldn't load")} text={loadError}
            action={<TxButton size="sm" onClick={onRefresh}><span>{t("Retry")}</span></TxButton>} />
        </div>
      ) : (
        <div className="mkb-scroll">
          <QuoteTable className="mkb-dp-src" columns={columns} rows={sources} rowKey={x => x.source.sourceId} width={null}
            selected={showSide ? (s?.source.sourceId ?? null) : null}
            onPick={x => { setChosenId(x.source.sourceId); if (narrow) setDrawerOpen(true); }}
            sort={null} onSort={() => undefined} off={x => !x.enabled} />
        </div>
      )}
    </div>
    {narrow && showSide && <div className="mkb-dp-backdrop" onClick={() => setDrawerOpen(false)} />}
    {showSide && <aside className="mkb-dp-side" data-drawer={narrow ? "true" : undefined} data-empty={!s ? "" : undefined}>
      {s ? <>
        <div className="mkb-f-head">
          <h2>{t(s.source.name)}</h2><span className="where" />
          <TxSwitch label={t("Use")} checked={s.enabled} disabled={busy}
            onCheckedChange={on => void writeSource({ op: on ? "enable" : "disable", source: s.source.sourceId })} />
          <span className="mkb-vsep" />
          <TxButton size="sm" disabled={busy} onClick={() => void writeSource({ op: "test", sources: [s.source.sourceId] })}>
            <span>{t("Test")}</span>
          </TxButton>
          {narrow && <TxIconButton size="sm" icon="close" label={t("Close source")} onClick={() => setDrawerOpen(false)} />}
        </div>
        <div className="mkb-f-body">
          {failMessage && <div className="mkb-dp-fail">
            <span className="mkb-fixing">{t("Failed")}</span>
            <p>{failMessage}</p>
            {remedy?.action === "market.launch_source" && !(s.source.sourceId === "mt5" && s.mt5 && !s.mt5.running) && <div className="mkb-dp-acts">
              <TxButton size="sm" variant="primary" onClick={() => void launchSource(String(remedy.input?.source ?? s.source.sourceId))}>
                <span>{remedy.label}</span>
              </TxButton>
            </div>}
          </div>}
          {s.source.sourceId === "mt5" && s.mt5 && <LiveMt5Detail mt5={s.mt5} busy={busy} launching={launching}
            onLaunch={() => void launchSource("mt5")}
            onConfigure={settings => writeSource({ op: "configure", source: "mt5", settings })} />}
          {s.credentials !== "none" && <div className="mkb-f-sec">
            <h3>{t("Key")}<span>{s.keyConfigured ? t("Set") : t("Not set")}</span></h3>
            <div className="mkb-dp-key">
              <TxInput type="password" value={secretDraft} onChange={e => setSecretDraft(e.target.value)}
                placeholder={s.keyConfigured ? "••••••••••••••••" : t("Paste key")} aria-label={t("Key")} />
              <TxButton size="sm" variant="primary" disabled={busy || !secretDraft.trim()} onClick={() => void saveSecret()}>
                <span>{s.keyConfigured ? t("Replace key") : t("Save key")}</span>
              </TxButton>
            </div>
          </div>}
          {!s.localGateway && s.network && (
            <LiveSourceNetworkSection
              sourceId={s.source.sourceId}
              network={s.network}
              busy={busy}
              onSaved={onRefresh}
            />
          )}
          <div className="mkb-f-sec">
            <h3>{t("Gives")}</h3>
            <div className="mkb-dp-gives-grid">
              {(() => {
                const seen = new Set<string>();
                const rows: { left: string; right: string }[] = [];
                for (const c of s.coverage) {
                  const tfs = c.periods && c.periods.length ? ` · ${c.periods.map(p => p.timeframe).join("/")}` : "";
                  const bases = c.priceBases && c.priceBases.length > 1
                    ? ` (${c.priceBases.map(b => basisLabel(b) || b).join(", ")})` : "";
                  const left = `${coverageScopeLabel(c)} · ${datasetKindLabel(c.kind, null)}${tfs}${bases}`;
                  const right = liveModeLabel(c.live);
                  const key = `${left}\0${right}`;
                  if (seen.has(key)) continue;
                  seen.add(key);
                  rows.push({ left, right });
                }
                return rows.map((row, idx) => <Fragment key={idx}>
                  <span>{row.left}</span>
                  <span>{row.right}</span>
                </Fragment>);
              })()}
            </div>
          </div>
          <div className="mkb-f-sec">
            <h3>{t("Series using it now")}<span className="mkb-num">{num(s.held ?? 0, 0)}</span></h3>
            <div className="mkb-dp-acts">
              <TxButton size="sm" variant="quiet" disabled={busy || !s.held} onClick={() => setConfirmDeleteSource(s)}>
                <span>{t("Delete this source's local data")}</span>
              </TxButton>
            </div>
          </div>
        </div>
      </> : <div className="mkb-f-body"><TxEmpty title={t("Select a source")} /></div>}
    </aside>}
    <TxDialog
      open={Boolean(confirmDeleteSource)}
      onOpenChange={next => { if (!next && !busy) setConfirmDeleteSource(null); }}
      title={t("Delete source data")}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => setConfirmDeleteSource(null)}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={busy} disabled={busy} onClick={() => {
          if (confirmDeleteSource) void deleteSourceData(confirmDeleteSource.source.sourceId);
        }}><span>{t("Delete")}</span></TxButton>
      </>}
    >
      {confirmDeleteSource && (
        <p className="mkb-w-confirm">
          {t("Delete all local data cached from {source} ({count} series)? This removes stored files from disk and cannot be undone.", {
            source: t(confirmDeleteSource.source.name),
            count: num(confirmDeleteSource.held ?? 0, 0),
          })}
        </p>
      )}
    </TxDialog>
  </div>;
}
