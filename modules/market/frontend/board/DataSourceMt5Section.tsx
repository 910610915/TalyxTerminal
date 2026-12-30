/* Market Data panel · Sources tab · MT5 local terminal status, terminal selector,
   startup auto-launch toggle, and server clock timezone editor. */
import { useEffect, useState } from "react";
import { TxButton, TxIcon, TxInput, TxSelect, TxSwitch, TxTooltip } from "@talyx/sdk";
import { t } from "../i18n";
import type { Mt5CachedStatus } from "./dataPanelShared";
import {
  canApplyMt5TerminalPath,
  canApplyMt5Timezone,
  MT5_MANUAL_PATH_OPTION,
  mt5TerminalOptionLabel,
  parseMt5TimezoneRule,
} from "./dataSourcesModel";
import { num } from "./format";
import { isSelectedMt5Terminal } from "./sourceHealth";

const TZ_OFFSETS = Array.from({ length: 27 }, (_, i) => i - 12);
const formatUtc = (h: number) => h === 0 ? "UTC" : `UTC${h > 0 ? "+" : "−"}${Math.abs(h)}`;

export interface DataSourceMt5SectionProps {
  mt5: Mt5CachedStatus;
  sourceName: string;
  hasAutoLaunchSetting: boolean;
  autoLaunchOnStartup: boolean;
  onConfigure: (settings: Record<string, string | number | boolean | null>) => Promise<boolean>;
  onLaunch: () => void;
  onInstallBridge?: () => void;
  onRecheckBridge?: () => void;
  busy: boolean;
  launching: boolean;
  installingBridge?: boolean;
}

export function DataSourceMt5Section({
  mt5,
  sourceName,
  hasAutoLaunchSetting,
  autoLaunchOnStartup,
  onConfigure,
  onLaunch,
  onInstallBridge,
  onRecheckBridge,
  busy,
  launching,
  installingBridge = false,
}: DataSourceMt5SectionProps) {
  const terminals = mt5.terminals ?? [];
  const currentPath = (mt5.selectedPath || mt5.path || "").trim();
  const effectiveRule = mt5.effectiveTimezoneRule || (mt5.timezoneRule && mt5.timezoneRule !== "auto" ? mt5.timezoneRule : "");
  const initialTz = parseMt5TimezoneRule(effectiveRule);
  const [editingTz, setEditingTz] = useState(Boolean(mt5.needsTimezoneSelection));
  const [rule, setRule] = useState<string>(initialTz.rule);
  const [offset, setOffset] = useState<number>(initialTz.offset);
  const [editingPath, setEditingPath] = useState(false);
  const [manualPath, setManualPath] = useState<string>(currentPath);

  useEffect(() => {
    if (mt5.needsTimezoneSelection) setEditingTz(true);
  }, [mt5.needsTimezoneSelection]);

  useEffect(() => {
    const parsed = parseMt5TimezoneRule(effectiveRule);
    setRule(parsed.rule);
    if (effectiveRule.startsWith("fixed:")) setOffset(parsed.offset);
  }, [effectiveRule]);

  useEffect(() => {
    if (!editingPath) setManualPath(currentPath);
  }, [currentPath, editingPath]);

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
    void onConfigure({ timezoneRule: value }).then(ok => {
      if (ok) setEditingTz(false);
    }).catch(() => undefined);
  };

  const openPathEditor = () => {
    setManualPath(currentPath);
    setEditingPath(true);
  };

  const canApplyPath = canApplyMt5TerminalPath(manualPath, currentPath, terminals.length > 0);

  const applyPath = () => {
    const trimmed = manualPath.trim();
    if (!trimmed) return;
    void onConfigure({ terminalPath: trimmed }).then(ok => {
      if (ok) setEditingPath(false);
      else setEditingPath(true);
    }).catch(() => undefined);
  };

  const clearPath = () => {
    void onConfigure({ terminalPath: null }).then(ok => {
      if (ok) {
        setManualPath("");
        setEditingPath(false);
      }
    }).catch(() => undefined);
  };

  const canApplyTz = canApplyMt5Timezone(rule, offset, effectiveRule, Boolean(mt5.needsTimezoneSelection));
  const selectedTerm = terminals.length > 0
    ? (terminals.find(term => isSelectedMt5Terminal(term.path, mt5.selectedPath, mt5.path)) ?? terminals[0]!)
    : null;
  const bridge = mt5.bridge?.mode === "service" ? mt5.bridge : null;
  const bridgeStatusText = bridge
    ? bridge.needsUpdate
      ? t("Update available")
      : !bridge.installed
        ? t("Not installed")
        : bridge.running
          ? t("Running")
          : t("Not running")
    : null;
  const bridgeNeedsAttention = Boolean(
    bridge && (bridge.needsUpdate || !bridge.installed || (mt5.running && !bridge.running)),
  );

  return <>
    {!mt5.running && <div className="mkb-f-sec mkb-dp-mt5-status">
      <div className="mkb-dp-mt5-status-copy">
        <span className="mkb-dp-mt5-status-label">{t("Status")}</span>
        <span className="mkb-dp-mt5-status-val">{launching ? t("Connecting") : t("Not running")}</span>
      </div>
      <TxButton size="sm" variant="primary" loading={launching} disabled={busy || launching} onClick={onLaunch}>
        <TxIcon name="play" /><span>{t("Start {source}", { source: sourceName })}</span>
      </TxButton>
    </div>}
    {bridge && <div className="mkb-f-sec mkb-dp-bridge">
      <h3 className="mkb-dp-bridge-head">
        {t("Connection plugin")}
        <span className={bridgeNeedsAttention ? "mkb-fixing" : undefined}>{bridgeStatusText}</span>
      </h3>
      {(!bridge.installed || bridge.needsUpdate) ? <>
        {!bridge.installed ? (
          <ol className="mkb-dp-bridge-steps">
            <li>{t("Install the connection plugin to copy TALYXBridge.ex5 into MetaTrader 5.")}</li>
            <li>{t("In MetaTrader 5 Navigator › Services, right-click TALYXBridge and click Start (auto-starts thereafter).")}</li>
          </ol>
        ) : (
          <p className="mkb-dp-bridge-note">
            {t("A newer connection plugin (v{expected}) is ready. Update the plugin, then restart TALYXBridge in MetaTrader 5.", {
              expected: bridge.expectedProtocolVersion,
            })}
          </p>
        )}
        <div className="mkb-dp-acts">
          <TxButton
            size="sm"
            variant="primary"
            loading={installingBridge}
            disabled={busy || installingBridge || !onInstallBridge}
            onClick={onInstallBridge}
          >
            <span>{bridge.needsUpdate ? t("Update connection plugin") : t("Install connection plugin")}</span>
          </TxButton>
          {mt5.running && onRecheckBridge && (
            <TxButton size="sm" variant="quiet" disabled={busy || installingBridge} onClick={onRecheckBridge}>
              <span>{t("Re-check")}</span>
            </TxButton>
          )}
        </div>
      </> : !bridge.running ? <>
        <p className="mkb-dp-bridge-note">
          {t("In MetaTrader 5 Navigator › Services, right-click TALYXBridge and click Start (auto-starts thereafter).")}
        </p>
        {onRecheckBridge && (
          <div className="mkb-dp-acts">
            <TxButton
              size="sm"
              variant={mt5.running ? "primary" : "default"}
              disabled={busy || installingBridge}
              onClick={onRecheckBridge}
            >
              <span>{t("Re-check")}</span>
            </TxButton>
          </div>
        )}
      </> : (
        <p className="mkb-dp-bridge-note mkb-num" title={bridge.servicePath ?? undefined}>
          {t("Protocol v{version}", { version: bridge.protocolVersion ?? bridge.expectedProtocolVersion })}
        </p>
      )}
    </div>}
    <div className="mkb-f-sec">
      <h3>{t("Terminal")}</h3>
      {terminals.length === 0 || editingPath ? (
        <div className="mkb-dp-term-manual">
          <TxInput
            aria-label={t("Terminal path")}
            value={manualPath}
            disabled={busy}
            placeholder={t("/Applications/MetaTrader 5.app or C:\\Program Files\\MetaTrader 5")}
            onChange={e => setManualPath(e.target.value)}
            onKeyDown={e => {
              if (e.key === "Enter" && canApplyPath && !busy) applyPath();
            }}
          />
          <div className="mkb-dp-acts mkb-dp-term-acts">
            <TxButton size="sm" variant="primary" disabled={busy || !canApplyPath} onClick={applyPath}>
              <span>{t("Save")}</span>
            </TxButton>
            {(currentPath || manualPath.trim()) && (
              <TxButton size="sm" variant="quiet" disabled={busy} onClick={clearPath}>
                <span>{t("Reset to auto")}</span>
              </TxButton>
            )}
            {terminals.length > 0 && editingPath && (
              <TxButton
                size="sm"
                variant="quiet"
                disabled={busy}
                onClick={() => { setEditingPath(false); setManualPath(currentPath); }}
              >
                <span>{t("Cancel")}</span>
              </TxButton>
            )}
          </div>
        </div>
      ) : terminals.length === 1 && selectedTerm ? <>
        <div className="mkb-dp-term-info" title={selectedTerm.path}>
          <div className="mkb-dp-term-top">
            <span className="mkb-dp-term-name">{selectedTerm.server || selectedTerm.folder || selectedTerm.label || selectedTerm.path}</span>
            {selectedTerm.account && <span className="mkb-dp-term-acct mkb-num">{selectedTerm.account}</span>}
          </div>
          <span className="mkb-dp-term-path mkb-num" title={selectedTerm.path}>{selectedTerm.path}</span>
        </div>
        <div className="mkb-dp-acts">
          <TxButton size="sm" variant="quiet" disabled={busy} onClick={openPathEditor}>
            <span>{t("Specify path…")}</span>
          </TxButton>
        </div>
      </> : selectedTerm && (
        <div className="mkb-dp-term-select">
          <TxSelect
            aria-label={t("Terminal")}
            value={selectedTerm.path}
            disabled={busy}
            onChange={e => {
              if (e.target.value === MT5_MANUAL_PATH_OPTION) {
                openPathEditor();
                return;
              }
              void onConfigure({ terminalPath: e.target.value });
            }}
          >
            {terminals.map(term => (
              <option key={term.path} value={term.path}>
                {mt5TerminalOptionLabel(term, terminals)}
              </option>
            ))}
            <option value={MT5_MANUAL_PATH_OPTION}>{t("Specify path…")}</option>
          </TxSelect>
          <span className="mkb-dp-term-path mkb-num" title={selectedTerm.path}>{selectedTerm.path}</span>
        </div>
      )}
    </div>
    {hasAutoLaunchSetting && <div className="mkb-f-sec">
      <h3>{t("Startup")}</h3>
      <div className="mkb-dp-cfg-row">
        <span className="mkb-dp-cfg-label">{t("Launch MetaTrader 5 when TALYX starts")}</span>
        <TxSwitch
          hideLabel
          label={t("Launch MetaTrader 5 when TALYX starts")}
          checked={autoLaunchOnStartup}
          disabled={busy}
          onCheckedChange={next => { void onConfigure({ autoLaunchOnStartup: next }); }}
        />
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
