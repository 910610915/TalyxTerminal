/* Settings a module (or the platform) declares, drawn by the platform from the declaration: one row per setting, in
   the global layer or one workspace's. A workspace shows each setting as following global or as its own value with
   "Reset to global"; global-only settings follow global there and cannot be changed. */
import { useCallback, useEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import {
  normalizeHexColor, tokenValue, translator, TxButton, TxColorInput, TxInput, TxRow, TxSegmented, TxSelect,
  TxSettingsGroup, TxSettingsNote, TxSwitch, TxTooltip, useThemeVersion, type Json, type Translate,
} from "@talyx/sdk";
import { applyTheme, DEFAULT_THEME, type ThemePolarity } from "../design/theme";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";

export type SettingDeclaration = { title: string; description: string; globalOnly: boolean; group: string; schema: Record<string, Json>; default: Json; options?: Record<string, string> };
type Value = { value: Json; source: "default" | "global" | "workspace"; globalOnly: boolean };

/** The settings a module declares in its contract, in declaration order. */
export function declaredSettings(moduleId: string): [string, SettingDeclaration][] {
  return Object.entries(platformRuntime().kernel.definitions.get(moduleId)?.contract.settings ?? {}) as [string, SettingDeclaration][];
}

const label = (value: string) => { const words = value.replace(/[-_]+/g, " "); return words.charAt(0).toUpperCase() + words.slice(1); };

function Control({ name, spec, words, value, disabled, onChange }: {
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
  if (options && options.length <= 4) {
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
export function DeclaredSettings({ moduleId, workspaceId }: { moduleId: string; workspaceId: string }) {
  useThemeVersion();
  const runtime = platformRuntime();
  const declared = declaredSettings(moduleId);
  const words = translator(moduleId);   // the declaration is the module's English, translated with its dictionary
  const [values, setValues] = useState<Record<string, Value> | null>(null);
  const [loadedKey, setLoadedKey] = useState<string>("");
  const scopeKey = `${moduleId}:${workspaceId}`;
  const [error, setError] = useState<string | null>(null);
  const reason = (failure: unknown) => failure instanceof Error ? failure.message : String(failure);

  const read = useCallback(async () => {
    try {
      const result = await runtime.bridge.call("platform.settings.read", { module: moduleId, workspaceId }) as { values: Record<string, Value> };
      setValues(result.values); setLoadedKey(`${moduleId}:${workspaceId}`); setError(null);
    } catch (failure) { setError(reason(failure)); }
  }, [runtime, moduleId, workspaceId]);

  useEffect(() => {
    setValues(null);
    void read();
    let closed = false, close: (() => Promise<void>) | null = null;
    void runtime.bridge.subscribe("platform.settings.changes", {}, item => {
      const change = item as { module: string; workspaceId: string };
      if (change.module === moduleId && (change.workspaceId === "global" || change.workspaceId === workspaceId)) void read();
    }).then(subscription => { if (closed) void subscription.close(); else close = subscription.close; }, () => undefined);
    return () => { closed = true; void close?.(); };
  }, [runtime, moduleId, workspaceId, read]);

  const write = async (key: string, value: Json) => {
    setValues(current => current && { ...current, [key]: { ...current[key], value, source: workspaceId === "global" ? "global" : "workspace" } });
    try { await runtime.bridge.call("platform.settings.write", { module: moduleId, workspaceId, values: { [key]: value } }); setError(null); }
    catch (failure) { setError(reason(failure)); }
    await read();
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
    if (moduleId === "platform" && key === "themeAccent") return null;
    const own = inWorkspace && current.source === "workspace";
    const title = words(spec.title);
    const name = tipTitle(spec);
    return <TxRow key={key} title={name} detail={inWorkspace ? (own ? undefined : spec.globalOnly ? t("Global only") : t("Following global")) : undefined}>
      <div className="tx-row tx-nowrap talyx-setting-control" data-setting={key} data-source={current.source}>
        {own && <TxButton size="sm" variant="quiet" onClick={() => void reset(key)}>{t("Reset to global")}</TxButton>}
        <Control name={title} spec={spec} words={words} value={current.value} disabled={inWorkspace && spec.globalOnly}
          onChange={value => void write(key, value)} />
      </div>
    </TxRow>;
  };
  if (!values || loadedKey !== scopeKey) return <TxSettingsGroup>{error ? <TxSettingsNote tone="error">{error}</TxSettingsNote> : <TxSettingsNote>{t("Loading…")}</TxSettingsNote>}</TxSettingsGroup>;
  return <>
    {error && <TxSettingsNote tone="error">{error}</TxSettingsNote>}
    {[...groups].map(([group, entries]) => <TxSettingsGroup key={group} title={group ? words(group) : undefined}>{entries.map(row)}</TxSettingsGroup>)}
  </>;
}

/** Continuous contrast slider (0..100): previews live on drag and commits cleanly on release/change. */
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
      <input
        type="range"
        min={0}
        max={100}
        step={1}
        value={draft}
        aria-label={label}
        className="talyx-range"
        style={{ "--talyx-range-pct": `${draft}%` } as CSSProperties}
        onPointerDown={() => { dragging.current = true; }}
        onChange={event => {
          const next = Number(event.target.value);
          setDraft(next);
          applyTheme({ preset, contrast: next, background, accent });
          if (!dragging.current) commit(next);
        }}
        onPointerUp={event => commit(Number((event.target as HTMLInputElement).value))}
        onBlur={event => commit(Number(event.target.value))}
      />
      <span className="tx-num talyx-contrast-value">{draft}</span>
    </div>
  </TxRow>;
}
