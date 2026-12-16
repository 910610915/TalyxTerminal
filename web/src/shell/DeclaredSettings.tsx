import { useProduct } from "../productExtensions";
/* Settings a module (or the platform) declares, drawn by the platform from the declaration: one row per setting, in
   the global layer or one workspace's. A workspace shows each setting as following global or as its own value with
   "Reset to global"; global-only settings follow global there and cannot be changed. */
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import {
  normalizeHexColor, tokenValue, translator, TxButton, TxColorInput, TxInput, TxRow, TxSegmented, TxSelect, TxSlider,
  TxSettingsGroup, TxSettingsNote, TxStatus, TxSwitch, TxTooltip, useThemeVersion, type Json, type Platform, type Translate,
} from "@talyx/sdk";
import { applyTheme, DEFAULT_THEME, type ThemePolarity } from "../design/theme";
import { applyLayoutScale, clampLayoutScale, DEFAULT_LAYOUT_SCALE, MAX_LAYOUT_SCALE, MIN_LAYOUT_SCALE } from "../design/layoutScale";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";

export type SettingDeclaration = { title: string; description: string; globalOnly: boolean; group: string; schema: Record<string, Json>; default: Json; options?: Record<string, string> };
type Value = { value: Json; source: "default" | "global" | "workspace"; globalOnly: boolean };

/** The settings a module declares in its contract, in declaration order. */
export function declaredSettings(moduleId: string): [string, SettingDeclaration][] {
  return Object.entries(platformRuntime().kernel.definitions.get(moduleId)?.contract.settings ?? {}) as [string, SettingDeclaration][];
}

const label = (value: string) => { const words = value.replace(/[-_]+/g, " "); return words.charAt(0).toUpperCase() + words.slice(1); };

function Control({ name, spec, words, value, disabled, onChange, preferSelect }: {
  preferSelect?: boolean;
  name: string; spec: SettingDeclaration; words: Translate; value: Json; disabled: boolean; onChange: (value: Json) => void;
}) {
  const schema = spec.schema;
  const [draft, setDraft] = useState(String(value ?? ""));
  useEffect(() => setDraft(String(value ?? "")), [value]);
  const options = Array.isArray(schema.enum) ? schema.enum as Json[] : null;
  // What a value reads as: the declaration's words for it, else the value in words; in the declaring module's language.
  const optionLabel = (option: Json) => {
    const key = String(option);
    return words(spec.options?.[key] ?? label(key));
  };
  const decodeOption = (raw: string): Json => options?.find(option => String(option) === raw) ?? raw;
  if (schema.type === "boolean") return <TxSwitch hideLabel label={name} checked={value === true} disabled={disabled} onCheckedChange={onChange} />;
  if (options && options.length <= 4 && !preferSelect) {
    return <TxSegmented label={name} value={String(value)} onChange={next => { if (!disabled) onChange(decodeOption(next)); }}
      options={options.map(option => ({ value: String(option), label: optionLabel(option), disabled: disabled && String(option) !== String(value) }))} />;
  }
  if (options) {
    return <TxSelect aria-label={name} value={String(value)} disabled={disabled} onChange={event => onChange(decodeOption(event.target.value))}>
      {options.map(option => <option key={String(option)} value={String(option)}>{optionLabel(option)}</option>)}
    </TxSelect>;
  }
  const numeric = schema.type === "integer" || schema.type === "number";
  const commit = () => {
    if (draft === String(value ?? "")) return;
    if (numeric) {
      const trimmed = draft.trim();
      const parsed = Number(trimmed);
      if (!trimmed || !Number.isFinite(parsed) || (schema.type === "integer" && !Number.isInteger(parsed))) {
        setDraft(String(value ?? ""));
        return;
      }
      onChange(parsed);
      return;
    }
    onChange(draft);
  };
  return <TxInput aria-label={name} type={numeric ? "number" : "text"} value={draft} disabled={disabled}
    onChange={event => setDraft(event.target.value)} onBlur={commit} onKeyDown={event => { if (event.key === "Enter") commit(); }} />;
}

/** One module's declared settings as they apply in `workspaceId` ("global" for the global layer), under the
    headings their declarations name. */
export function DeclaredSettings({ moduleId, workspaceId, excludeGroups }: {
  moduleId: string;
  workspaceId: string;
  excludeGroups?: readonly string[];
}) {
  useThemeVersion();
  const { projectDefaultsOwner } = useProduct();
  const runtime = platformRuntime();
  const excluded = excludeGroups?.length ? new Set(excludeGroups) : null;
  const declared = declaredSettings(moduleId).filter(([, spec]) => !excluded?.has(spec.group));
  const words = translator(moduleId);   // the declaration is the module's English, translated with its dictionary
  const [values, setValues] = useState<Record<string, Value> | null>(null);
  const [loadedKey, setLoadedKey] = useState<string>("");
  const scopeKey = `${moduleId}:${workspaceId}`;
  const [error, setError] = useState<string | null>(null);
  const reqIdRef = useRef(0);
  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);
  const reason = (failure: unknown) => failure instanceof Error ? failure.message : String(failure);

  const read = useCallback(async () => {
    const reqId = ++reqIdRef.current;
    const key = `${moduleId}:${workspaceId}`;
    try {
      const result = await runtime.bridge.call("platform.settings.read", { module: moduleId, workspaceId }) as { values: Record<string, Value> };
      if (!mountedRef.current || reqId !== reqIdRef.current) return;
      setValues(result.values); setLoadedKey(key); setError(null);
    } catch (failure) {
      if (!mountedRef.current || reqId !== reqIdRef.current) return;
      setError(reason(failure));
    }
  }, [runtime, moduleId, workspaceId]);

  useEffect(() => {
    reqIdRef.current += 1;
    setValues(null);
    setError(null);
    void read();
    let closed = false, close: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const change = item as { module: string; workspaceId: string };
      if (change.module === moduleId && (change.workspaceId === "global" || change.workspaceId === workspaceId)) void read();
    }).then(subscription => { if (closed) void subscription.close(); else close = subscription.close; }, () => undefined);
    return () => { closed = true; void close?.(); };
  }, [runtime, moduleId, workspaceId, read]);

  const write = async (key: string, value: Json): Promise<boolean> => {
    setValues(current => current && { ...current, [key]: { ...current[key], value, source: workspaceId === "global" ? "global" : "workspace" } });
    let ok = true;
    try { await runtime.bridge.call("platform.settings.write", { module: moduleId, workspaceId, values: { [key]: value } }); setError(null); }
    catch (failure) { ok = false; setError(reason(failure)); }
    await read();
    return ok;
  };
  const writeMany = async (patch: Record<string, Json>) => {
    setValues(current => {
      if (!current) return current;
      const next = { ...current };
      for (const [key, value] of Object.entries(patch)) {
        if (next[key]) next[key] = { ...next[key], value, source: workspaceId === "global" ? "global" : "workspace" };
      }
      return next;
    });
    try { await runtime.bridge.call("platform.settings.write", { module: moduleId, workspaceId, values: patch }); setError(null); }
    catch (failure) { setError(reason(failure)); }
    await read();
  };
  const reset = async (key: string) => {
    try { await runtime.bridge.call("platform.settings.reset", { module: moduleId, workspaceId, keys: [key] }); setError(null); }
    catch (failure) { setError(reason(failure)); }
    await read();
  };
  const resetMany = async (keys: string[]) => {
    try { await runtime.bridge.call("platform.settings.reset", { module: moduleId, workspaceId, keys }); setError(null); }
    catch (failure) { setError(reason(failure)); }
    await read();
  };

  if (!declared.length) return null;
  const inWorkspace = workspaceId !== "global";
  const groups = new Map<string, [string, SettingDeclaration][]>();
  for (const entry of declared) groups.set(entry[1].group, [...groups.get(entry[1].group) ?? [], entry]);
  const tipTitle = (spec: SettingDeclaration) => {
    const title = words(spec.title);
    return spec.description
      ? <TxTooltip label={words(spec.description)}><span className="talyx-tip-target" tabIndex={0}>{title}</span></TxTooltip> : title;
  };
  const row = ([key, spec]: [string, SettingDeclaration]) => {
    const current = values?.[key];
    if (!current) return null;
    if (moduleId === "platform" && key === "themePreset") {
      const own = inWorkspace && current.source === "workspace";
      const preset = current.value === "light" ? "light" : "dark";
      const hasBg = typeof values?.themeBackground?.value === "string" && Boolean(values.themeBackground.value);
      return <TxRow key={key} title={tipTitle(spec)} detail={inWorkspace ? (own ? undefined : t("Following global")) : undefined}>
        <div className="tx-row tx-nowrap talyx-setting-control" data-setting={key} data-source={current.source}>
          {own && <TxButton size="sm" variant="quiet" onClick={() => void reset(key)}>{t("Reset to global")}</TxButton>}
          <TxSegmented label={words(spec.title)} value={preset} onChange={next => {
            const nextPreset = next === "light" ? "light" : "dark";
            void writeMany(hasBg ? { themePreset: nextPreset, themeBackground: null } : { themePreset: nextPreset });
          }} options={[
            { value: "dark", label: words(spec.options?.dark ?? "Dark") },
            { value: "light", label: words(spec.options?.light ?? "Light") },
          ]} />
        </div>
      </TxRow>;
    }
    if (moduleId === "platform" && key === "themeContrast") {
      const own = inWorkspace && current.source === "workspace";
      const preset: ThemePolarity = values?.themePreset?.value === "light" ? "light" : "dark";
      const bg = typeof values?.themeBackground?.value === "string" ? values.themeBackground.value : null;
      const accent = typeof values?.themeAccent?.value === "string" ? values.themeAccent.value : null;
      const contrast = typeof current.value === "number" ? current.value : DEFAULT_THEME.contrast;
      return <ContrastRow key={key} title={tipTitle(spec)} label={words(spec.title)} value={contrast}
        inWorkspace={inWorkspace} own={own} source={current.source}
        preset={preset} background={bg} accent={accent}
        onCommit={next => void write(key, next)} onReset={() => void reset(key)} />;
    }
    if (moduleId === "platform" && key === "themeBackground") {
      const bgVal = values?.themeBackground;
      const accVal = values?.themeAccent;
      const contrastVal = values?.themeContrast;
      if (!bgVal || !accVal) return null;
      const own = inWorkspace && (bgVal.source === "workspace" || accVal.source === "workspace");
      const bgHex = typeof bgVal.value === "string" ? bgVal.value : null;
      const accHex = typeof accVal.value === "string" ? accVal.value : null;
      const contrastNum = typeof contrastVal?.value === "number" ? contrastVal.value : DEFAULT_THEME.contrast;
      const isDefault = contrastNum === DEFAULT_THEME.contrast && !bgHex && !accHex;
      const effectiveBg = bgHex ?? tokenValue("--tx-bg");
      const effectiveAccent = accHex ?? tokenValue("--tx-ember");
      const customLabel = <TxTooltip label={words(spec.description)}><span className="talyx-tip-target" tabIndex={0}>{t("Custom colors")}</span></TxTooltip>;
      return <TxRow key="themeCustomColors" title={customLabel} detail={inWorkspace ? (own ? undefined : t("Following global")) : undefined}>
        <div className="tx-row tx-nowrap talyx-setting-control talyx-theme-custom" data-setting="themeCustomColors" data-source={own ? "workspace" : bgVal.source}>
          {own && <TxButton size="sm" variant="quiet" onClick={() => void resetMany(["themeBackground", "themeAccent"])}>{t("Reset to global")}</TxButton>}
          <span className="talyx-theme-slot">
            <span className="talyx-theme-slot-label">{t("Background")}</span>
            <TxColorInput aria-label={t("Custom background")} value={effectiveBg}
              onValueChange={hex => { const clean = normalizeHexColor(hex); if (clean) void write("themeBackground", clean); }} />
          </span>
          <span className="talyx-theme-slot">
            <span className="talyx-theme-slot-label">{t("Accent")}</span>
            <TxColorInput aria-label={t("Custom accent")} value={effectiveAccent}
              onValueChange={hex => { const clean = normalizeHexColor(hex); if (clean) void write("themeAccent", clean); }} />
          </span>
          <TxButton size="sm" variant="quiet" disabled={isDefault} onClick={() => void writeMany({
            themeContrast: DEFAULT_THEME.contrast, themeBackground: null, themeAccent: null,
          })}>{t("Restore defaults")}</TxButton>
        </div>
      </TxRow>;
    }
    if (moduleId === "platform" && key === "layoutScale") {
      const scale = typeof current.value === "number" ? clampLayoutScale(current.value) : DEFAULT_LAYOUT_SCALE;
      return <LayoutScaleRow key={key} title={tipTitle(spec)} label={words(spec.title)} value={scale}
        inWorkspace={inWorkspace} source={current.source}
        onCommit={next => write(key, next)} />;
    }
    if (moduleId === "platform" && key === "themeAccent") return null;
    const own = inWorkspace && current.source === "workspace";
    const title = words(spec.title);
    const name = tipTitle(spec);
    return <TxRow key={key} title={name} detail={inWorkspace ? (own ? undefined : spec.globalOnly ? t("Global only") : t("Following global")) : undefined}>
      <div className="tx-row tx-nowrap talyx-setting-control" data-setting={key} data-source={current.source}>
        {own && <TxButton size="sm" variant="quiet" onClick={() => void reset(key)}>{t("Reset to global")}</TxButton>}
        <Control name={title} spec={spec} words={words} value={current.value} disabled={inWorkspace && spec.globalOnly}
          preferSelect={moduleId === projectDefaultsOwner && key.startsWith("default")}
          onChange={value => void write(key, value)} />
      </div>
    </TxRow>;
  };
  if (!values || loadedKey !== scopeKey) return <TxSettingsGroup>{error ? <TxSettingsNote tone="error">{error}</TxSettingsNote> : <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}</TxSettingsGroup>;
  return <>
    {error && <TxSettingsNote tone="error">{error}</TxSettingsNote>}
    {[...groups].map(([group, entries]) =>
      moduleId === "platform" && group === "Network"
        ? <NetworkProxyGroup key={group} title={words(group)} inWorkspace={inWorkspace} words={words} />
        : <TxSettingsGroup key={group} title={group ? words(group) : undefined}>
            {entries.map(row)}
            {!inWorkspace && moduleId === projectDefaultsOwner && entries.every(([, spec]) => spec.globalOnly) &&
              <TxRow title={t("Saved automatically for new projects only")}>
                <TxButton size="sm" variant="quiet" disabled={entries.every(([key, spec]) => values[key]?.value === spec.default)}
                  onClick={() => void writeMany(Object.fromEntries(entries.map(([key, spec]) => [key, spec.default])))}>
                  {t("Restore defaults")}
                </TxButton>
              </TxRow>}
          </TxSettingsGroup>
    )}
  </>;
}

const PROXY_KEYS = new Set(["proxyMode", "proxyProtocol", "proxyHost", "proxyPort", "proxyUsername"]);
type ProxyMode = Platform.ProxySettingsView["mode"];
type ProxyProtocol = Platform.ProxySettingsView["protocol"];

/** Platform global outbound network proxy settings (System / Local proxy / Direct) + live connectivity test. */
function NetworkProxyGroup({ title, inWorkspace, words }: { title: string; inWorkspace: boolean; words: Translate }) {
  const runtime = platformRuntime();
  const [saved, setSaved] = useState<Platform.ProxySettingsView | null>(null);
  const [mode, setMode] = useState<ProxyMode>("system");
  const [protocol, setProtocol] = useState<ProxyProtocol>("http");
  const [host, setHost] = useState("127.0.0.1");
  const [port, setPort] = useState("7890");
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [clearPassword, setClearPassword] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testResult, setTestResult] = useState<Platform.ProxyTestResult | null>(null);
  const mountedRef = useRef(true);
  const loadSeqRef = useRef(0);
  const saveSeqRef = useRef(0);
  const savingRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  const syncFrom = useCallback((cfg: Platform.ProxySettingsView) => {
    setSaved(cfg);
    setMode(cfg.mode);
    setProtocol(cfg.protocol);
    setHost(cfg.host);
    setPort(String(cfg.port));
    setUsername(cfg.username);
    setPassword("");
    setClearPassword(false);
  }, []);

  const load = useCallback(async () => {
    const seq = ++loadSeqRef.current;
    try {
      const cfg = await runtime.platform["network.proxy_read"]({});
      if (!mountedRef.current || seq !== loadSeqRef.current || savingRef.current) return;
      syncFrom(cfg);
      setError(null);
    } catch (failure) {
      if (!mountedRef.current || seq !== loadSeqRef.current) return;
      setError(failure instanceof Error ? failure.message : String(failure));
    }
  }, [runtime, syncFrom]);

  useEffect(() => {
    void load();
    let closed = false, close: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const change = item as { module: string; workspaceId: string; keys?: string[] };
      if (change.module === "platform" && change.workspaceId === "global" && (change.keys ?? []).some(k => PROXY_KEYS.has(k))) {
        void load();
      }
    }).then(sub => { if (closed) void sub.close(); else close = sub.close; }, () => undefined);
    return () => { closed = true; void close?.(); };
  }, [runtime, load]);

  const parsedPort = (): number | null => {
    const n = Number(port.trim());
    return Number.isInteger(n) && n >= 1 && n <= 65535 ? n : null;
  };

  const loading = saved === null;
  const controlsLocked = inWorkspace || loading || saving;

  const dirty = saved !== null && (
    mode !== saved.mode
    || (mode === "custom" && (
      protocol !== saved.protocol
      || host.trim() !== saved.host
      || parsedPort() !== saved.port
      || username.trim() !== saved.username
      || password.length > 0
      || clearPassword
    ))
  );

  const saveConfig = async (nextMode: ProxyMode) => {
    if (saved === null || savingRef.current) return;
    setError(null);
    setTestResult(null);
    let payload: Platform.ProxyConfigureInput;
    if (nextMode === "custom") {
      const p = parsedPort();
      if (!host.trim()) { setError(t("Enter a proxy host address, such as 127.0.0.1.")); return; }
      if (p === null) { setError(t("Port must be an integer between 1 and 65535.")); return; }
      payload = {
        mode: "custom",
        protocol,
        host: host.trim(),
        port: p,
        username: username.trim(),
        clearPassword,
        ...(password ? { password } : {}),
      };
    } else {
      payload = { mode: nextMode };
    }
    const seq = ++saveSeqRef.current;
    loadSeqRef.current += 1;
    savingRef.current = true;
    setSaving(true);
    try {
      const updated = await runtime.platform["network.proxy_configure"](payload);
      if (!mountedRef.current || seq !== saveSeqRef.current) return;
      syncFrom(updated);
    } catch (failure) {
      if (!mountedRef.current || seq !== saveSeqRef.current) return;
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (seq === saveSeqRef.current) {
        savingRef.current = false;
        if (mountedRef.current) setSaving(false);
      }
    }
  };

  const runTest = async () => {
    if (saved === null || savingRef.current) return;
    setError(null);
    setTestResult(null);
    const input: Platform.ProxyTestInput = { mode };
    if (mode === "custom") {
      const p = parsedPort();
      if (!host.trim()) { setError(t("Enter a proxy host address, such as 127.0.0.1.")); return; }
      if (p === null) { setError(t("Port must be an integer between 1 and 65535.")); return; }
      input.protocol = protocol;
      input.host = host.trim();
      input.port = p;
      input.username = username.trim();
      input.clearPassword = clearPassword;
      if (password) input.password = password;
    }
    setTesting(true);
    try {
      const res = await runtime.platform["network.test_proxy"](input);
      if (!mountedRef.current) return;
      setTestResult(res);
    } catch (failure) {
      if (!mountedRef.current) return;
      setError(failure instanceof Error ? failure.message : String(failure));
    } finally {
      if (mountedRef.current) setTesting(false);
    }
  };

  const modeTip = <TxTooltip label={words("Outbound network route for modules, notifications, and updates.")}>
    <span className="talyx-tip-target" tabIndex={0}>{words("Proxy mode")}</span>
  </TxTooltip>;

  return <TxSettingsGroup title={title}>
    {error && <TxSettingsNote tone="error">{error}</TxSettingsNote>}
    <TxRow title={modeTip} detail={inWorkspace ? t("Global only") : undefined}>
      <div className="tx-row tx-nowrap talyx-setting-control" data-setting="proxyMode">
        <TxSegmented
          label={words("Proxy mode")}
          value={mode}
          onChange={next => {
            if (controlsLocked) return;
            const nextMode = next as ProxyMode;
            setMode(nextMode);
            setTestResult(null);
            setError(null);
            if (nextMode !== "custom") void saveConfig(nextMode);
          }}
          options={[
            { value: "system", label: words("Follow system proxy"), disabled: controlsLocked && (loading || saving || mode !== "system") },
            { value: "custom", label: words("Local proxy"), disabled: controlsLocked && (loading || saving || mode !== "custom") },
            { value: "direct", label: words("Direct"), disabled: controlsLocked && (loading || saving || mode !== "direct") },
          ]}
        />
      </div>
    </TxRow>
    {!inWorkspace && mode === "custom" && <>
      <TxRow title={words("Protocol")}>
        <div className="tx-row tx-nowrap talyx-setting-control" data-setting="proxyProtocol">
          <TxSegmented
            label={words("Protocol")}
            value={protocol}
            onChange={next => { if (!controlsLocked) setProtocol(next as ProxyProtocol); }}
            options={[
              { value: "http", label: "HTTP", disabled: controlsLocked },
              { value: "socks5", label: "SOCKS5", disabled: controlsLocked },
            ]}
          />
        </div>
      </TxRow>
      <TxRow title={t("Address")}>
        <div className="tx-row tx-nowrap talyx-setting-control talyx-proxy-address">
          <TxInput
            aria-label={words("Host")}
            className="talyx-proxy-host"
            placeholder="127.0.0.1"
            disabled={controlsLocked}
            value={host}
            onChange={event => setHost(event.target.value)}
          />
          <TxInput
            aria-label={words("Port")}
            className="talyx-proxy-port"
            type="number"
            placeholder="7890"
            disabled={controlsLocked}
            value={port}
            onChange={event => setPort(event.target.value)}
          />
        </div>
      </TxRow>
      <TxRow title={t("Authentication (optional)")}>
        <div className="tx-row tx-nowrap talyx-setting-control talyx-proxy-auth">
          <TxInput
            aria-label={words("Username")}
            placeholder={t("Username")}
            autoComplete="off"
            disabled={controlsLocked}
            value={username}
            onChange={event => setUsername(event.target.value)}
          />
          <TxInput
            aria-label={t("Password")}
            type="password"
            autoComplete="new-password"
            disabled={controlsLocked}
            placeholder={saved?.passwordConfigured && !clearPassword ? t("•••••••• (set)") : t("Password")}
            value={password}
            onChange={event => { setPassword(event.target.value); setClearPassword(false); }}
          />
          {saved?.passwordConfigured && !clearPassword && (
            <TxButton size="sm" variant="quiet" disabled={controlsLocked} onClick={() => { setPassword(""); setClearPassword(true); }}>
              {t("Clear")}
            </TxButton>
          )}
        </div>
      </TxRow>
    </>}
    {!inWorkspace && (
      <TxRow title={t("Connectivity")}>
        <div className="tx-row tx-nowrap talyx-setting-control talyx-proxy-actions">
          {testResult && (
            <TxStatus
              tone={testResult.ok ? "done" : "failed"}
              label={testResult.message}
            />
          )}
          {mode === "custom" && (
            <TxButton size="sm" variant="primary" loading={saving} disabled={loading || saving || (!dirty && saved?.mode === "custom")} onClick={() => void saveConfig("custom")}>
              {t("Save")}
            </TxButton>
          )}
          <TxButton size="sm" variant="default" loading={testing} disabled={loading || saving} onClick={() => void runTest()}>
            {t("Test connection")}
          </TxButton>
        </div>
      </TxRow>
    )}
  </TxSettingsGroup>;
}

/** Continuous contrast slider (0..100): previews live on drag and commits cleanly on release/settle. */
function ContrastRow({ title, label, value, inWorkspace, own, source, preset, background, accent, onCommit, onReset }: {
  title: ReactNode; label: string; value: number; inWorkspace: boolean; own: boolean; source: string;
  preset: ThemePolarity; background: string | null; accent: string | null;
  onCommit: (next: number) => void; onReset: () => void;
}) {
  const [draft, setDraft] = useState(value);
  const dragging = useRef(false);
  useEffect(() => { if (!dragging.current) setDraft(value); }, [value]);
  const commit = (next: number) => {
    dragging.current = false;
    const clamped = Math.min(100, Math.max(0, Math.round(next)));
    if (clamped !== value) onCommit(clamped);
  };
  return <TxRow title={title} detail={inWorkspace ? (own ? undefined : t("Following global")) : undefined}>
    <div className="tx-row tx-nowrap talyx-setting-control talyx-contrast-control" data-setting="themeContrast" data-source={source}>
      {own && <TxButton size="sm" variant="quiet" onClick={onReset}>{t("Reset to global")}</TxButton>}
      <TxSlider
        aria-label={label}
        min={0}
        max={100}
        step={1}
        value={draft}
        onValueChange={next => {
          dragging.current = true;
          setDraft(next);
          applyTheme({ preset, contrast: next, background, accent });
        }}
        onValueCommit={commit}
      />
    </div>
  </TxRow>;
}

/** Layout scale (80..150%): the whole interface is drawn at this size. The slider previews its number while it moves and
    the window takes the new size when the interaction settles, so the rail under the pointer never moves mid-drag. */
function LayoutScaleRow({ title, label, value, inWorkspace, source, onCommit }: {
  title: ReactNode; label: string; value: number; inWorkspace: boolean; source: string; onCommit: (next: number) => Promise<boolean>;
}) {
  const [draft, setDraft] = useState(value);
  const dragging = useRef(false);
  useEffect(() => {
    if (inWorkspace) dragging.current = false;
    if (!dragging.current) setDraft(value);
  }, [value, inWorkspace]);
  const commit = (next: number) => {
    dragging.current = false;
    const scale = clampLayoutScale(next);
    // A top-level window takes the size at once; a workspace frame inherits it from its window.
    applyLayoutScale(scale);
    if (scale !== value) {
      void onCommit(scale).then(ok => {
        if (!ok) applyLayoutScale(value);
      });
    }
  };
  return <TxRow title={title} detail={inWorkspace ? t("Global only") : undefined}>
    <div className="tx-row tx-nowrap talyx-setting-control talyx-scale-control" data-setting="layoutScale" data-source={source}>
      {!inWorkspace && draft !== DEFAULT_LAYOUT_SCALE && (
        <TxButton size="sm" variant="quiet" onClick={() => { setDraft(DEFAULT_LAYOUT_SCALE); commit(DEFAULT_LAYOUT_SCALE); }}>
          {t("Reset")}
        </TxButton>
      )}
      <TxSlider
        aria-label={label}
        value={draft}
        min={MIN_LAYOUT_SCALE}
        max={MAX_LAYOUT_SCALE}
        step={1}
        suffix="%"
        disabled={inWorkspace}
        onValueChange={next => { dragging.current = true; setDraft(next); }}
        onValueCommit={commit}
      />
    </div>
  </TxRow>;
}
