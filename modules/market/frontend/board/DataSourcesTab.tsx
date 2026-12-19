/* Market Data panel · Sources tab: data source list, status details, per-source proxy routing, and MT5 terminal control. */
import { Fragment, useContext, useEffect, useState, type MutableRefObject } from "react";
import {
  ModuleContextProvider, TxButton, TxDialog, TxEmpty, TxIcon, TxIconButton, TxInput,
  TxSegmented, TxSelect, TxSwitch, TxTextarea, TxTooltip, type Json,
} from "@talyx/sdk";
import { createClient, type ContractTypes } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText, marketCall, panelCall, type SettingSpec } from "../panel/data";
import {
  basisLabel, datasetKindLabel, liveModeLabel, marketLabel,
  type LiveSourceRow, type Mt5CachedStatus, type Mt5TerminalInfo, type SourceNetworkConfig,
} from "./dataPanelShared";
import { num } from "./format";
import { QuoteTable, type Column } from "./QuoteTable";
import {
  isSelectedMt5Terminal, isSourceBroken, resolveSelectedSourceId, sourceErrorHint,
} from "./sourceHealth";

const TZ_OFFSETS = Array.from({ length: 27 }, (_, i) => i - 12);
const formatUtc = (h: number) => h === 0 ? "UTC" : `UTC${h > 0 ? "+" : "−"}${Math.abs(h)}`;

const REFERENCE_COVERAGE_KINDS = new Set([
  "directory",
  "listings",
  "constituents",
  "reference",
  "members",
  "classification",
  "categories",
  "code_history",
  "index_weights",
]);

export function parseMt5TimezoneRule(effectiveRule: string): { rule: string; offset: number } {
  if (effectiveRule.startsWith("fixed:")) {
    const parsed = Number(effectiveRule.slice(6));
    return { rule: "fixed", offset: Number.isFinite(parsed) ? parsed : 0 };
  }
  return { rule: effectiveRule || "ny17", offset: 3 };
}

export function canApplyMt5Timezone(
  rule: string,
  offset: number,
  effectiveRule: string,
  needsTimezoneSelection: boolean,
): boolean {
  if (!rule) return false;
  if (needsTimezoneSelection) return true;
  const nextValue = rule === "fixed" ? `fixed:${offset}` : rule;
  return nextValue !== effectiveRule;
}

export function mt5TerminalOptionLabel(
  term: Mt5TerminalInfo,
  allTerminals: ReadonlyArray<Mt5TerminalInfo>,
): string {
  const base = term.server || term.folder || term.label || term.path;
  const label = term.account ? `${base} (${term.account})` : base;
  const dupCount = allTerminals.filter(other => {
    const otherBase = other.server || other.folder || other.label || other.path;
    const otherLabel = other.account ? `${otherBase} (${other.account})` : otherBase;
    return otherLabel === label;
  }).length;
  return dupCount > 1 && base !== term.path ? `${label} — ${term.path}` : label;
}

export function buildSourceGivesRows(
  source: Pick<LiveSourceRow, "source" | "coverage">,
): Array<{ left: string; right: string }> {
  const ownNames = new Set(
    [source.source.name, t(source.source.name)]
      .map(name => name.trim().toLowerCase())
      .filter(Boolean),
  );
  const seen = new Set<string>();
  const rows: Array<{ left: string; right: string }> = [];
  for (const c of source.coverage) {
    const rawNames = [...new Set([...(c.scope.markets ?? []), ...(c.scope.venues ?? [])].map(marketLabel))];
    let scopePrefix = "";
    if (rawNames.length === 0) {
      scopePrefix = t("All markets");
    } else {
      const kept = rawNames.filter(name => !ownNames.has(name.trim().toLowerCase()));
      if (kept.length > 0) {
        scopePrefix = kept.length > 4 ? `${kept.slice(0, 4).join(", ")} +${kept.length - 4}` : kept.join(", ");
      }
    }
    const tfs = c.periods && c.periods.length ? ` · ${c.periods.map(p => p.timeframe).join(", ")}` : "";
    const bases = c.priceBases && c.priceBases.length > 1
      ? ` (${c.priceBases.map(b => basisLabel(b) || b).join(", ")})` : "";
    const kindText = `${datasetKindLabel(c.kind, null)}${tfs}${bases}`;
    const left = scopePrefix ? `${scopePrefix} · ${kindText}` : kindText;
    const isRef = REFERENCE_COVERAGE_KINDS.has(c.kind);
    const right = isRef && (!c.live || c.live === "none") ? "—" : liveModeLabel(c.live);
    const key = `${left}\0${right}`;
    if (seen.has(key)) continue;
    seen.add(key);
    rows.push({ left, right });
  }
  return rows;
}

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
  const initialTz = parseMt5TimezoneRule(effectiveRule);
  const [editingTz, setEditingTz] = useState(Boolean(mt5.needsTimezoneSelection));
  const [rule, setRule] = useState<string>(initialTz.rule);
  const [offset, setOffset] = useState<number>(initialTz.offset);

  useEffect(() => {
    if (mt5.needsTimezoneSelection) setEditingTz(true);
  }, [mt5.needsTimezoneSelection]);

  useEffect(() => {
    const parsed = parseMt5TimezoneRule(effectiveRule);
    setRule(parsed.rule);
    if (effectiveRule.startsWith("fixed:")) setOffset(parsed.offset);
  }, [effectiveRule]);

  const tzOptions = [
    { id: "ny17", label: t("UTC+2, +3 in summer — New York close") },
    { id: "eu", label: t("UTC+2, +3 in summer — European dates") },
    { id: "utc", label: t("UTC") },
    { id: "fixed", label: t("Fixed offset…") },
  ];

  const openTzEditor = () => {
    const parsed = parseMt5TimezoneRule(effectiveRule);
    setRule(parsed.rule);
    if (effectiveRule.startsWith("fixed:")) setOffset(parsed.offset);
    setEditingTz(true);
  };

  const applyClock = () => {
    const value = rule === "fixed" ? `fixed:${offset}` : rule;
    void onConfigure({ timezoneRule: value }).then(() => setEditingTz(false)).catch(() => undefined);
  };

  const canApplyTz = canApplyMt5Timezone(rule, offset, effectiveRule, Boolean(mt5.needsTimezoneSelection));
  const selectedTerm = terminals.length > 0
    ? (terminals.find(term => isSelectedMt5Terminal(term.path, mt5.selectedPath, mt5.path)) ?? terminals[0]!)
    : null;

  return <>
    {!mt5.running && <div className="mkb-f-sec mkb-dp-mt5-status">
      <div className="mkb-dp-mt5-status-copy">
        <span className="mkb-dp-mt5-status-label">{t("Status")}</span>
        <span className="mkb-dp-mt5-status-val">{launching ? t("Connecting") : t("Not running")}</span>
      </div>
      <TxButton size="sm" variant="primary" loading={launching} disabled={busy || launching} onClick={onLaunch}>
        <TxIcon name="play" /><span>{t("Start MT5")}</span>
      </TxButton>
    </div>}
    {terminals.length === 1 && selectedTerm && <div className="mkb-f-sec">
      <h3>{t("Terminal")}</h3>
      <div className="mkb-dp-term-info" title={selectedTerm.path}>
        <div className="mkb-dp-term-top">
          <span className="mkb-dp-term-name">{selectedTerm.server || selectedTerm.folder || selectedTerm.label || selectedTerm.path}</span>
          {selectedTerm.account && <span className="mkb-dp-term-acct mkb-num">{selectedTerm.account}</span>}
        </div>
        <span className="mkb-dp-term-path mkb-num" title={selectedTerm.path}>{selectedTerm.path}</span>
      </div>
    </div>}
    {terminals.length > 1 && selectedTerm && <div className="mkb-f-sec">
      <h3>{t("Terminal")}</h3>
      <div className="mkb-dp-term-select">
        <TxSelect
          aria-label={t("Terminal")}
          value={selectedTerm.path}
          disabled={busy}
          onChange={e => void onConfigure({ terminalPath: e.target.value })}
        >
          {terminals.map(term => (
            <option key={term.path} value={term.path}>
              {mt5TerminalOptionLabel(term, terminals)}
            </option>
          ))}
        </TxSelect>
        <span className="mkb-dp-term-path mkb-num" title={selectedTerm.path}>{selectedTerm.path}</span>
      </div>
    </div>}
    <div className="mkb-f-sec">
      <h3 className="mkb-dp-tz-head">
        {t("Server time")}
        <TxTooltip label={t("Its bars do not show which clock this server keeps. Pick the one it uses:")}>
          <span className="mkb-dp-info-tip" tabIndex={0} aria-label={t("Server time")}>
            <TxIcon name="info" />
          </span>
        </TxTooltip>
        <span className="mkb-dp-tz-state">{mt5.timezoneInferred ? t("inferred from its bars") : (effectiveRule ? t("chosen") : t("not set"))}</span>
      </h3>
      {!editingTz && effectiveRule ? <>
        <div className="mkb-dp-clock">
          <span>{t("Time zone")}</span><span>{mt5.timezoneLabel || effectiveRule}</span>
          {mt5.server && <><span>{t("Server")}</span><span>{mt5.server}</span></>}
          {mt5.maxbars != null && <><span>{t("Max bars")}</span><span className="mkb-num">{mt5.maxbars > 0 ? num(mt5.maxbars, 0) : t("Unlimited")}</span></>}
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" onClick={openTzEditor}><span>{t("Change")}</span></TxButton>
        </div>
      </> : (
        <div className="mkb-dp-tz-form">
          <div className="mkb-dp-tz-row">
            <TxSelect
              aria-label={t("Server time")}
              className="mkb-dp-tz-select"
              value={rule}
              disabled={busy}
              onChange={e => setRule(e.target.value)}
            >
              {tzOptions.map(opt => <option key={opt.id} value={opt.id}>{opt.label}</option>)}
            </TxSelect>
            {rule === "fixed" && (
              <TxSelect
                aria-label={t("Offset")}
                className="mkb-dp-tz-offset"
                value={String(offset)}
                disabled={busy}
                onChange={e => setOffset(Number(e.target.value))}
              >
                {TZ_OFFSETS.map(h => <option key={h} value={h}>{formatUtc(h)}</option>)}
              </TxSelect>
            )}
          </div>
          <div className="mkb-dp-acts mkb-dp-tz-acts">
            <TxButton
              size="sm"
              variant={mt5.running ? "primary" : "default"}
              disabled={!canApplyTz || busy}
              onClick={applyClock}
            >
              <span>{t("Use this clock")}</span>
            </TxButton>
            {editingTz && effectiveRule && !mt5.needsTimezoneSelection && (
              <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => setEditingTz(false)}>
                <span>{t("Cancel")}</span>
              </TxButton>
            )}
          </div>
        </div>
      )}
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

export function isSecretFieldConfigured(
  itemName: string,
  configuredSecrets: string[] | undefined,
  keyConfigured: boolean | null | undefined,
  secretCount: number,
): boolean {
  if (Array.isArray(configuredSecrets)) return configuredSecrets.includes(itemName);
  return Boolean(keyConfigured) && secretCount === 1;
}

export function visibleSourceSettings(sourceId: string, schema: SettingSpec[]): SettingSpec[] {
  if (sourceId === "mt5") {
    return schema.filter(item => item.name !== "terminalPath" && item.name !== "timezoneRule");
  }
  return schema;
}

export function buildSourceConfigurePayload(
  schema: SettingSpec[],
  initialValues: Record<string, Json>,
  draft: Record<string, string | boolean>,
  options?: { includeRequiredDefaults?: boolean },
): { values: Record<string, string | number | boolean | null>; error: string | null } {
  const values: Record<string, string | number | boolean | null> = {};
  for (const item of schema) {
    if (item.secret) {
      // IRON RULE: never submit untouched or empty secret fields (prevents clearing stored secrets).
      const raw = draft[item.name];
      if (typeof raw === "string" && raw.trim().length > 0) {
        values[item.name] = raw.trim();
      }
      continue;
    }

    const baseVal = initialValues[item.name] ?? item.default ?? null;
    const hasDraft = Object.prototype.hasOwnProperty.call(draft, item.name);
    if (item.type === "boolean") {
      const nextBool = hasDraft ? Boolean(draft[item.name]) : Boolean(baseVal);
      if (hasDraft && nextBool !== Boolean(baseVal)) {
        values[item.name] = nextBool;
      } else if (!hasDraft && options?.includeRequiredDefaults && item.required && baseVal !== null) {
        values[item.name] = Boolean(baseVal);
      }
      continue;
    }

    const rawText = hasDraft
      ? String(draft[item.name] ?? "")
      : (baseVal !== null && baseVal !== undefined ? String(baseVal) : "");
    const baseText = baseVal !== null && baseVal !== undefined ? String(baseVal) : "";

    if (item.type === "integer") {
      const trimmed = rawText.trim();
      if (!hasDraft) {
        if (options?.includeRequiredDefaults && item.required && trimmed !== "") {
          const parsed = Number(trimmed);
          if (Number.isInteger(parsed)) values[item.name] = parsed;
        }
        continue;
      }
      if (trimmed === "") {
        if (item.required) {
          return { values: {}, error: t("{label} must be an integer.", { label: t(item.label) }) };
        }
        if (baseText !== "") values[item.name] = null;
        continue;
      }
      const parsed = Number(trimmed);
      if (!Number.isInteger(parsed)) {
        return { values: {}, error: t("{label} must be an integer.", { label: t(item.label) }) };
      }
      if (item.name === "requestsPerMinute" && parsed < 1) {
        return { values: {}, error: t("Requests per minute must be a positive integer") };
      }
      const changed = baseVal === null || baseVal === undefined || parsed !== Number(baseVal);
      if (changed || (options?.includeRequiredDefaults && item.required)) {
        values[item.name] = parsed;
      }
      continue;
    }

    const trimmed = item.type === "choice" ? rawText : rawText.trim();
    if (!hasDraft) {
      if (options?.includeRequiredDefaults && item.required && trimmed !== "") {
        values[item.name] = trimmed;
      }
      continue;
    }
    if (trimmed !== baseText || (options?.includeRequiredDefaults && item.required && trimmed !== "")) {
      values[item.name] = trimmed || null;
    }
  }
  return { values, error: null };
}

export function sourceSettingsResetKey(
  source: Pick<LiveSourceRow, "source" | "settings">,
): string {
  const entries = Object.entries(source.settings.values ?? {}).sort(([a], [b]) => a.localeCompare(b));
  const secrets = [...(source.settings.configuredSecrets ?? [])].sort();
  return JSON.stringify([source.source.sourceId, entries, secrets]);
}

function LiveSourceSettingsForm({
  source,
  busy,
  onSave,
  onClearSecret,
}: {
  source: LiveSourceRow;
  busy: boolean;
  onSave: (settings: Record<string, string | number | boolean | null>) => Promise<void>;
  onClearSecret: (fieldName: string) => Promise<void>;
}) {
  const fields = visibleSourceSettings(source.source.sourceId, source.settings.schema);
  const secrets = fields.filter(item => item.secret);
  const plain = fields.filter(item => !item.secret);
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const [validationErr, setValidationErr] = useState<string | null>(null);
  const resetKey = sourceSettingsResetKey(source);

  useEffect(() => {
    setDraft({});
    setValidationErr(null);
  }, [resetKey]);

  if (fields.length === 0) return null;

  const includeRequiredDefaults = source.state === "not_configured" && plain.some(item => item.required);
  const preview = buildSourceConfigurePayload(fields, source.settings.values, draft, { includeRequiredDefaults });
  const canSave = !preview.error && Object.keys(preview.values).length > 0;

  const submit = () => {
    const built = buildSourceConfigurePayload(fields, source.settings.values, draft, { includeRequiredDefaults });
    if (built.error) {
      setValidationErr(built.error);
      return;
    }
    if (Object.keys(built.values).length === 0) return;
    setValidationErr(null);
    void onSave(built.values).then(() => setDraft({}));
  };

  const title = secrets.length > 0 && plain.length === 0
    ? t("Key")
    : secrets.length === 0
      ? t("Settings")
      : t("Configuration");

  const headerMeta = source.credentials !== "none"
    ? (source.keyConfigured ? t("Set") : t("Not set"))
    : null;

  return <div className="mkb-f-sec">
    <h3>
      {title}
      {headerMeta && <span>{headerMeta}</span>}
    </h3>
    <div className="mkb-dp-cfg">
      {secrets.map(item => {
        const configured = isSecretFieldConfigured(
          item.name,
          source.settings.configuredSecrets,
          source.keyConfigured,
          secrets.length,
        );
        const val = typeof draft[item.name] === "string" ? String(draft[item.name]) : "";
        return <div key={item.name} className="mkb-dp-cfg-field">
          <div className="mkb-dp-cfg-head">
            <label className="mkb-dp-cfg-label" htmlFor={`src-${source.source.sourceId}-${item.name}`}>
              {t(item.label)}
            </label>
            {configured && <span className="mkb-dp-cfg-meta">
              <span>{t("Set")}</span>
              <TxButton
                size="sm"
                variant="quiet"
                disabled={busy}
                aria-label={t("Clear {label}", { label: t(item.label) })}
                onClick={() => void onClearSecret(item.name)}
              >
                <span>{t("Clear")}</span>
              </TxButton>
            </span>}
          </div>
          {item.multiline ? (
            <TxTextarea
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              className="mkb-dp-secret-area"
              rows={4}
              value={val}
              placeholder={configured ? t("Stored — paste to replace") : t("Paste PEM private key")}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          ) : (
            <TxInput
              id={`src-${source.source.sourceId}-${item.name}`}
              type="password"
              autoComplete="new-password"
              aria-label={t(item.label)}
              value={val}
              placeholder={configured ? "••••••••••••••••" : t("Paste {label}", { label: t(item.label) })}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          )}
        </div>;
      })}

      {plain.map(item => {
        const baseVal = source.settings.values[item.name] ?? item.default ?? "";
        if (item.type === "boolean") {
          const checked = Object.prototype.hasOwnProperty.call(draft, item.name)
            ? Boolean(draft[item.name])
            : Boolean(baseVal);
          return <div key={item.name} className="mkb-dp-cfg-row">
            <span className="mkb-dp-cfg-label">{t(item.label)}</span>
            <TxSwitch
              hideLabel
              label={t(item.label)}
              checked={checked}
              disabled={busy}
              onCheckedChange={next => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: next })); }}
            />
          </div>;
        }
        const curVal = Object.prototype.hasOwnProperty.call(draft, item.name)
          ? String(draft[item.name] ?? "")
          : (baseVal !== null && baseVal !== undefined ? String(baseVal) : "");
        return <div key={item.name} className="mkb-dp-cfg-field">
          <div className="mkb-dp-cfg-head">
            <label className="mkb-dp-cfg-label" htmlFor={`src-${source.source.sourceId}-${item.name}`}>
              {t(item.label)}
            </label>
          </div>
          {item.type === "choice" && item.choices ? (
            <TxSelect
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              value={curVal || (item.choices[0] ?? "")}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            >
              {item.choices.map(choice => <option key={choice} value={choice}>{choice}</option>)}
            </TxSelect>
          ) : (
            <TxInput
              id={`src-${source.source.sourceId}-${item.name}`}
              aria-label={t(item.label)}
              type={item.type === "integer" ? "number" : "text"}
              numeric={item.type === "integer"}
              value={curVal}
              placeholder={item.name === "contactEmail" ? "name@example.com" : undefined /* i18n-ignore */}
              onChange={e => { setValidationErr(null); setDraft(prev => ({ ...prev, [item.name]: e.target.value })); }}
            />
          )}
        </div>;
      })}

      {validationErr && <span className="mkb-fixing">{validationErr}</span>}
      <div className="mkb-dp-acts">
        <TxButton size="sm" variant="primary" disabled={busy || !canSave} onClick={submit}>
          <span>{t("Save")}</span>
        </TxButton>
      </div>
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

  useEffect(() => { setProblem(null); }, [s?.source.sourceId]);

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

  const configureSource = async (settings: Record<string, string | number | boolean | null>) => {
    if (!s || Object.keys(settings).length === 0) return;
    setChosenId(s.source.sourceId);
    setBusy(true); setProblem(null);
    try {
      await panelCall(ctx, "configure", { source: s.source.sourceId, settings });
      onRefresh();
    } catch (err) {
      setProblem(errorText(err));
    } finally {
      setBusy(false);
    }
  };

  const clearSecretField = async (fieldName: string) => {
    if (!s) return;
    await configureSource({ [fieldName]: null });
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
      cls: x => x.credentials === "none" ? "txt q3t" : "txt", thCls: "txt",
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
          <LiveSourceSettingsForm
            source={s}
            busy={busy}
            onSave={configureSource}
            onClearSecret={clearSecretField}
          />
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
              {buildSourceGivesRows(s).map((row, idx) => <Fragment key={idx}>
                <span>{row.left}</span>
                <span>{row.right}</span>
              </Fragment>)}
            </div>
          </div>
          <div className="mkb-f-sec">
            <h3>{t("Series using it now")}<span className="mkb-num">{num(s.held ?? 0, 0)}</span></h3>
            <div className="mkb-dp-acts">
              <TxButton size="sm" disabled={busy || !s.held} onClick={() => setConfirmDeleteSource(s)}>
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
