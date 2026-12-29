/* Market Screener left editor column: screen picker, scope, mode switcher, Conditions/Formula/Script editors,
   Run/Cancel, Save/Save As with saved feedback, missing-history progress, and Save dialog. */
import { Fragment, type RefObject } from "react";
import {
  TxButton, TxDialog, TxField, TxIcon, TxIconButton, TxInput, TxProgress,
  TxSearch, TxSegmented, TxSelect, TxTextarea,
} from "@talyx/sdk";
import { t } from "../i18n";
import { formatBytes, type SourceRow } from "../panel/data";
import { num } from "./format";
import type { ScreenMode } from "./nav";
import {
  COND_OPS, parseCondScalar,
  type CondFieldOption, type CondGroupKey, type CondRow, type MissingHistory,
  type ScopeOption, type ScreenOutput,
} from "./screenerModel";
import { sourceErrorHint } from "./sourceHealth";

export interface MenuSectionItem {
  id: string;
  label: string;
  onPick: () => void;
}

export function ScreenerEditor({
  sideRef, title, activeId, mode, marketScope, dynamicScopes,
  conditions, formula, script, scriptPath,
  result, running, saving, savedFeedback, filling, fillProgress,
  problem, notice, menu, menuQuery, menuSections,
  allowedCondFields, groupedCondFields, failedCryptoSources, retryingSources,
  saveDialog,
  onToggleMenu, onMenuQueryChange, onNewScreen, onScopeChange, onModeChange,
  onFormulaChange, onScriptChange, onUpdateCondition, onRemoveCondition, onAppendCondition,
  onRun, onCancelRun, onSave, onSaveAs, onStartMissingFetch,
  onRetryFailedCrypto, onOpenNetworkSettings, onOpenCommunityScreeners,
  onSaveDialogNameChange, onSaveDialogClose, onSaveDialogConfirm,
}: {
  sideRef: RefObject<HTMLDivElement>;
  title: string;
  activeId: string;
  mode: ScreenMode;
  marketScope: string;
  dynamicScopes: ScopeOption[];
  conditions: CondRow[];
  formula: string;
  script: string;
  scriptPath: string | null;
  result: ScreenOutput | null;
  running: boolean;
  saving: boolean;
  savedFeedback: string | null;
  filling: boolean;
  fillProgress: number;
  problem: string | null;
  notice: string | null;
  menu: boolean;
  menuQuery: string;
  menuSections: [string, MenuSectionItem[]][];
  allowedCondFields: CondFieldOption[];
  groupedCondFields: { key: CondGroupKey; label: () => string; fields: CondFieldOption[] }[];
  failedCryptoSources: SourceRow[];
  retryingSources: boolean;
  saveDialog: { open: boolean; title: string; name: string };
  onToggleMenu: () => void;
  onMenuQueryChange: (q: string) => void;
  onNewScreen: () => void;
  onScopeChange: (scopeKey: string) => void;
  onModeChange: (next: ScreenMode) => void;
  onFormulaChange: (val: string) => void;
  onScriptChange: (val: string) => void;
  onUpdateCondition: (index: number, patch: Partial<CondRow>) => void;
  onRemoveCondition: (index: number) => void;
  onAppendCondition: () => void;
  onRun: () => void;
  onCancelRun: () => void;
  onSave: () => void;
  onSaveAs: () => void;
  onStartMissingFetch: (mh: MissingHistory) => void;
  onRetryFailedCrypto: () => void;
  onOpenNetworkSettings: () => void;
  onOpenCommunityScreeners: () => void;
  onSaveDialogNameChange: (name: string) => void;
  onSaveDialogClose: () => void;
  onSaveDialogConfirm: () => void;
}) {
  const mh = result?.missingHistory ?? null;
  const modes = [
    { value: "conditions" as const, label: t("Conditions") },
    { value: "formula" as const, label: t("Formula") },
    { value: "script" as const, label: t("Script") },
  ];

  const equityScopes = dynamicScopes.filter(s => s.group === "equity");
  const cryptoAllScopes = dynamicScopes.filter(s => s.group === "crypto_all");
  const spotScopes = dynamicScopes.filter(s => s.group === "spot");
  const perpScopes = dynamicScopes.filter(s => s.group === "perp");
  const futureScopes = dynamicScopes.filter(s => s.group === "future");
  const watchlistScopes = dynamicScopes.filter(s => s.group === "watchlist");
  const hasScopeMatch = dynamicScopes.some(s => s.value === marketScope);
  const customScopeLabel = marketScope.startsWith("watchlist:")
    ? t("Watchlist")
    : marketScope === "custom:instruments"
      ? t("Selected symbols")
      : marketScope;

  return <>
    <div className="mkb-sc-side" data-code={mode !== "conditions" ? "" : undefined} ref={sideRef}>
      <div className="mkb-pg-bar">
        <TxButton variant="row" className="mkb-w-title" aria-expanded={menu} onClick={onToggleMenu}>
          <span className="mkb-w-name">{title}</span><TxIcon name="chevron-down" />
        </TxButton>
        {savedFeedback && (
          <span className="mkb-sc-saved" role="status">
            <TxIcon name="check" /><span>{savedFeedback}</span>
          </span>
        )}
        <span className="tx-spacer" />
        <TxButton size="sm" variant="quiet" className="mkb-sc-community" onClick={onOpenCommunityScreeners}>
          <span>{t("Community")}</span>
          <TxIcon name="arrow-up-right" />
        </TxButton>
      </div>

      <div className="mkb-sc-scope">
        <span>{t("In")}</span>
        <TxSelect
          value={marketScope}
          onChange={e => onScopeChange(e.target.value)}
          aria-label={t("Scope")}
        >
          {!hasScopeMatch && (
            <option value={marketScope}>{customScopeLabel}</option>
          )}
          <optgroup label={t("Equity markets")}>
            {equityScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
          </optgroup>
          {watchlistScopes.length > 0 && (
            <optgroup label={t("My watchlists")}>
              {watchlistScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
            </optgroup>
          )}
          <optgroup label={t("Crypto · All")}>
            {cryptoAllScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
          </optgroup>
          {spotScopes.length > 0 && (
            <optgroup label={t("Crypto · Spot")}>
              {spotScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
            </optgroup>
          )}
          {perpScopes.length > 0 && (
            <optgroup label={t("Crypto · Perpetual")}>
              {perpScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
            </optgroup>
          )}
          {futureScopes.length > 0 && (
            <optgroup label={t("Crypto · Futures")}>
              {futureScopes.map(s => <option key={s.value} value={s.value}>{s.label}</option>)}
            </optgroup>
          )}
        </TxSelect>
        <span className="mkb-num">{result ? num(result.scanned, 0) : "—"}</span>
      </div>

      {failedCryptoSources.length > 0 && (
        <div
          className="mkb-sc-warn"
          role="status"
          title={failedCryptoSources.map(s => `${t(s.source.name)}: ${sourceErrorHint(s) ?? t("Unreachable")}`).join("\n")}
        >
          <TxIcon name="alert" />
          <span className="mkb-sc-warn-text">
            {t("{venues} unreachable", { venues: failedCryptoSources.map(s => t(s.source.name)).join(", ") })}
          </span>
          <div className="mkb-sc-warn-acts">
            <TxButton size="sm" variant="quiet" loading={retryingSources} onClick={onRetryFailedCrypto}>
              <span>{t("Retry")}</span>
            </TxButton>
            <TxButton size="sm" variant="quiet" onClick={onOpenNetworkSettings}>
              <span>{t("Network settings")}</span>
            </TxButton>
          </div>
        </div>
      )}

      <div className="mkb-sc-modes">
        <TxSegmented size="sm" value={mode} onChange={onModeChange} options={modes} />
      </div>

      {mode === "formula" && <>
        <TxTextarea className="mkb-sc-edit" value={formula} onChange={e => onFormulaChange(e.target.value)} rows={7} aria-label={t("Formula")} />
        <div className="mkb-sc-add">
          {running ? (
            <TxButton size="sm" variant="quiet" onClick={onCancelRun}><TxIcon name="stop" /><span>{t("Cancel")}</span></TxButton>
          ) : (
            <TxButton size="sm" variant="primary" onClick={onRun}><TxIcon name="play" /><span>{t("Run")}</span></TxButton>
          )}
          <TxButton size="sm" variant="quiet" loading={saving} disabled={saving} onClick={onSave}><span>{t("Save")}</span></TxButton>
          <TxButton size="sm" variant="quiet" disabled={saving} onClick={onSaveAs}><span>{t("Save as")}</span></TxButton>
        </div>
      </>}

      {mode === "script" && <>
        {scriptPath && <div className="mkb-sc-file"><span className="mkb-num">{scriptPath}</span></div>}
        <TxTextarea className="mkb-sc-edit" value={script} onChange={e => onScriptChange(e.target.value)} rows={12} aria-label={t("Script")} />
        <div className="mkb-sc-run">
          {result && <span>{t("ran in")} <b className="mkb-num">{(result.elapsedMs / 1000).toFixed(2)} s</b></span>}
          {running ? (
            <TxButton size="sm" variant="quiet" onClick={onCancelRun}><TxIcon name="stop" /><span>{t("Cancel")}</span></TxButton>
          ) : (
            <TxButton size="sm" variant="primary" onClick={onRun}><TxIcon name="play" /><span>{t("Run")}</span></TxButton>
          )}
          <TxButton size="sm" variant="quiet" loading={saving} disabled={saving} onClick={onSave}><span>{t("Save")}</span></TxButton>
          <TxButton size="sm" variant="quiet" disabled={saving} onClick={onSaveAs}><span>{t("Save as")}</span></TxButton>
        </div>
      </>}

      {mode === "conditions" && <>
        <div className="mkb-sc-conds-scroll">
          {conditions.map((c, i) => {
            const countVal = result?.conditionCounts?.[i];
            const isCustomField = c.op !== "expr" && !allowedCondFields.some(f => f.value === c.field);
            const isCustomOp = c.op !== "expr" && !COND_OPS.some(op => op.value === c.op);
            return (
              <div key={i} className="mkb-sc-cond-card">
                {c.op === "expr" ? (
                  <div className="mkb-sc-cond-top">
                    <TxInput
                      aria-label={t("Expression")}
                      value={c.field}
                      onChange={e => onUpdateCondition(i, { field: e.target.value })}
                    />
                    {countVal != null && <span className="mkb-num mkb-sc-cond-cnt">{num(countVal, 0)}</span>}
                    <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => onRemoveCondition(i)} />
                  </div>
                ) : (
                  <>
                    <div className="mkb-sc-cond-top">
                      <TxSelect
                        aria-label={t("Field")}
                        value={c.field}
                        onChange={e => {
                          const nextField = e.target.value;
                          const fDef = allowedCondFields.find(f => f.value === nextField);
                          onUpdateCondition(i, {
                            field: nextField,
                            ...(fDef ? (c.op === "between" ? { lo: parseCondScalar(fDef.defaultRhs) } : { rhs: parseCondScalar(fDef.defaultRhs) }) : {}),
                          });
                        }}
                      >
                        {isCustomField && <option value={c.field}>{c.label || c.field}</option>}
                        {groupedCondFields.map(g => (
                          <optgroup key={g.key} label={g.label()}>
                            {g.fields.map(f => <option key={f.value} value={f.value}>{f.label()}</option>)}
                          </optgroup>
                        ))}
                      </TxSelect>
                      {countVal != null && <span className="mkb-num mkb-sc-cond-cnt">{num(countVal, 0)}</span>}
                      <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => onRemoveCondition(i)} />
                    </div>
                    <div className="mkb-sc-cond-bot">
                      <TxSelect
                        className="mkb-sc-cond-op"
                        aria-label={t("Operator")}
                        value={c.op}
                        onChange={e => {
                          const nextOp = e.target.value;
                          if (nextOp === "between") {
                            const loVal = c.lo ?? c.rhs ?? 0;
                            const numLo = Number(loVal);
                            const hiVal = c.hi ?? (!Number.isNaN(numLo) ? numLo + 10 : 10);
                            onUpdateCondition(i, { op: "between", lo: loVal, hi: hiVal, rhs: undefined });
                          } else {
                            onUpdateCondition(i, { op: nextOp, rhs: c.rhs ?? c.lo ?? 0, lo: undefined, hi: undefined });
                          }
                        }}
                      >
                        {isCustomOp && <option value={c.op}>{c.op}</option>}
                        {COND_OPS.map(op => <option key={op.value} value={op.value}>{op.label}</option>)}
                      </TxSelect>
                      {c.op === "between" ? (
                        <>
                          <TxInput
                            aria-label={t("Min")}
                            placeholder={t("Min")}
                            value={c.lo == null ? "" : String(c.lo)}
                            onChange={e => onUpdateCondition(i, { lo: e.target.value })}
                          />
                          <span className="mkb-sc-cond-dash">–</span>
                          <TxInput
                            aria-label={t("Max")}
                            placeholder={t("Max")}
                            value={c.hi == null ? "" : String(c.hi)}
                            onChange={e => onUpdateCondition(i, { hi: e.target.value })}
                          />
                        </>
                      ) : (
                        <TxInput
                          aria-label={t("Value")}
                          placeholder={t("Value")}
                          value={c.rhs == null ? "" : String(c.rhs)}
                          onChange={e => onUpdateCondition(i, { rhs: e.target.value })}
                        />
                      )}
                    </div>
                  </>
                )}
              </div>
            );
          })}
        </div>
        <div className="mkb-sc-add">
          <TxButton size="sm" onClick={onAppendCondition}><TxIcon name="plus" /><span>{t("Add condition")}</span></TxButton>
          <TxButton size="sm" variant="quiet" loading={saving} disabled={saving} onClick={onSave}><span>{t("Save")}</span></TxButton>
          <TxButton size="sm" variant="quiet" disabled={saving} onClick={onSaveAs}><span>{t("Save as")}</span></TxButton>
        </div>
      </>}

      {mh && !filling && <div className="mkb-sc-hist">
        <p>{t("{need} instruments need history, {have} are here · about {size}, about {time} min", {
          need: num(mh.needed, 0), have: num(mh.have, 0), size: formatBytes(mh.estimatedBytes),
          time: Math.max(1, Math.round(mh.estimatedSeconds / 60)),
        })}</p>
        <TxButton size="sm" onClick={() => onStartMissingFetch(mh)}><span>{t("Start")}</span></TxButton>
      </div>}
      {filling && <div className="mkb-sc-hist" data-filling="">
        <p>{t("Getting daily bars…")}</p>
        <TxProgress value={fillProgress} />
      </div>}

      {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
      {notice && <div className="mkb-fail"><span className="mkb-asof">{notice}</span></div>}

      {menu && <div className="tx-menu tx-glass mkb-sc-menu" role="menu" aria-label={t("Find a screen")}>
        <TxSearch value={menuQuery} onValueChange={onMenuQueryChange} placeholder={t("Find a screen")} />
        {menuSections.map(([section, items]) => <Fragment key={section}>
          <div className="tx-menu-label">{section}</div>
          {items.map(it => <div key={it.id} className="tx-menu-item" role="menuitem" onClick={it.onPick}>
            <span className="tx-menu-text">{it.label}</span>
            {it.id === activeId && <TxIcon className="tx-menu-check" name="check" />}
          </div>)}
        </Fragment>)}
        <div className="tx-menu-sep" />
        <div className="tx-menu-item" role="menuitem" onClick={onNewScreen}>
          <TxIcon name="plus" /><span className="tx-menu-text">{t("New screen")}</span>
        </div>
        <div className="tx-menu-item" role="menuitem" onClick={onOpenCommunityScreeners}>
          <TxIcon name="arrow-up-right" /><span className="tx-menu-text">{t("Discover screeners")}</span>
        </div>
      </div>}
    </div>

    <TxDialog
      open={saveDialog.open}
      onOpenChange={open => { if (!open) onSaveDialogClose(); }}
      title={saveDialog.title}
      size="compact"
      footer={<>
        <TxButton size="sm" variant="quiet" onClick={onSaveDialogClose}><span>{t("Cancel")}</span></TxButton>
        <TxButton size="sm" variant="primary" loading={saving} disabled={!saveDialog.name.trim() || saving} onClick={onSaveDialogConfirm}>
          <span>{t("Save")}</span>
        </TxButton>
      </>}
    >
      <TxField label={t("Name")}>
        <TxInput
          value={saveDialog.name}
          onChange={e => onSaveDialogNameChange(e.target.value)}
          onKeyDown={e => { if (e.key === "Enter" && saveDialog.name.trim() && !saving) onSaveDialogConfirm(); }}
          placeholder={t("Screen name")}
          autoFocus
        />
      </TxField>
    </TxDialog>
  </>;
}
