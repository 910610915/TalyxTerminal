/* Market Data panel · Sources tab · Right-hand source detail pane: enable switch, overlap-only
   usage priority, health banner, MT5 terminal control, settings form, network route, coverage, and delete trigger. */
import { Fragment } from "react";
import { TxButton, TxEmpty, TxIconButton, TxSegmented, TxSwitch } from "@talyx/sdk";
import { t } from "../i18n";
import { effectiveSourceRole, type LiveSourceRow } from "./dataPanelShared";
import { DataSourceMt5Section } from "./DataSourceMt5Section";
import { DataSourceNetworkSection } from "./DataSourceNetworkSection";
import { DataSourceSettingsForm } from "./DataSourceSettingsForm";
import { buildSourceGivesRows, shouldShowUsagePriority, sourceDetailNote, terminalStatusOf } from "./dataSourcesModel";
import { num } from "./format";
import { isSourceBroken, sourceErrorHint } from "./sourceHealth";

export interface DataSourceDetailPaneProps {
  source: LiveSourceRow | null;
  problem?: string | null;
  inplaceDetail: boolean;
  busy: boolean;
  launchingSourceId: string | null;
  installingMt5Bridge?: boolean;
  onCloseInplace: () => void;
  onTest: (sourceId: string) => void;
  onToggleEnabled: (sourceId: string, next: boolean) => void;
  onChangeRole: (sourceId: string, role: "preferred" | "supplement") => void;
  onLaunch: (sourceId: string) => void;
  onInstallMt5Bridge?: (terminalPath?: string | null) => void;
  onConfigureMt5: (sourceId: string, settings: Record<string, string | number | boolean | null>) => Promise<boolean>;
  onSaveSettings: (settings: Record<string, string | number | boolean | null>) => Promise<boolean>;
  onClearSecret: (fieldName: string) => Promise<void>;
  onRefresh: () => void;
  onRequestDeleteData: (source: LiveSourceRow) => void;
}

export function DataSourceDetailPane({
  source,
  problem = null,
  inplaceDetail,
  busy,
  launchingSourceId,
  installingMt5Bridge = false,
  onCloseInplace,
  onTest,
  onToggleEnabled,
  onChangeRole,
  onLaunch,
  onInstallMt5Bridge,
  onConfigureMt5,
  onSaveSettings,
  onClearSecret,
  onRefresh,
  onRequestDeleteData,
}: DataSourceDetailPaneProps) {
  const failMessage = source && isSourceBroken(source) ? sourceErrorHint(source) : null;
  const remedy = source?.problem?.remedy ?? null;
  const terminalDetail = source ? terminalStatusOf(source) : null;
  const currentPriority: "preferred" | "supplement" = source && effectiveSourceRole(source) === "supplement" ? "supplement" : "preferred";
  const showPriority = Boolean(source && shouldShowUsagePriority(source));
  const hasAutoLaunchSetting = Boolean(source?.settings.schema.some(item => item.name === "autoLaunchOnStartup"));
  const autoLaunchOnStartup = Boolean(source?.settings.values.autoLaunchOnStartup);

  return (
    <aside className="mkb-dp-side" data-inplace={inplaceDetail ? "true" : undefined} data-empty={!source ? "" : undefined}>
      {source ? <>
        <div className="mkb-f-head">
          {inplaceDetail && <TxIconButton size="sm" icon="arrow-left" label={t("Close source")} onClick={onCloseInplace} />}
          <h2>{t(source.source.name)}</h2><span className="where" />
          <TxButton size="sm" disabled={busy} onClick={() => onTest(source.source.sourceId)}>
            <span>{t("Test")}</span>
          </TxButton>
        </div>
        {problem && <div className="mkb-fail"><span className="mkb-fixing">{problem}</span></div>}
        <div className="mkb-f-body">
          <div className="mkb-f-sec">
            <div className="mkb-dp-cfg-row">
              <span className="mkb-dp-cfg-label">{t("Enabled")}</span>
              <TxSwitch
                hideLabel
                label={t("Enable {source}", { source: t(source.source.name) })}
                checked={source.enabled}
                disabled={busy}
                onCheckedChange={next => {
                  if (busy) return;
                  onToggleEnabled(source.source.sourceId, next);
                }}
              />
            </div>
            {source.usageBilled && (
              <span className="mkb-dp-role-note">
                {t("Usage-billed source · confirms live cost before each fetch")}
              </span>
            )}
            {(() => {
              const note = sourceDetailNote(source);
              return note ? <span className="mkb-dp-role-note">{note}</span> : null;
            })()}
          </div>
          {showPriority && (
            <div className="mkb-f-sec">
              <h3>{t("Usage priority")}</h3>
              <div className="mkb-dp-role-ctrl">
                <TxSegmented
                  size="sm"
                  label={t("Usage priority")}
                  value={currentPriority}
                  onChange={next => {
                    if (busy) return;
                    const role = next as "preferred" | "supplement";
                    if (role !== currentPriority) {
                      onChangeRole(source.source.sourceId, role);
                    }
                  }}
                  options={[
                    { value: "preferred", label: t("Standard (preferred)") },
                    { value: "supplement", label: t("Supplement only") },
                  ]}
                />
                <span className="mkb-dp-role-note">
                  {currentPriority === "supplement"
                    ? t("Used only to fill gaps when other sources lack data.")
                    : t("Used first when multiple sources cover the same market.")}
                </span>
              </div>
            </div>
          )}
          {failMessage && <div className="mkb-dp-fail">
            <span className="mkb-fixing">{t("Failed")}</span>
            <p>{failMessage}</p>
            {remedy?.action === "market.launch_source" && !(terminalDetail && !terminalDetail.running) && <div className="mkb-dp-acts">
              <TxButton size="sm" variant="primary" onClick={() => onLaunch(String(remedy.input?.source ?? source.source.sourceId))}>
                <span>{remedy.label}</span>
              </TxButton>
            </div>}
          </div>}
          {terminalDetail && <DataSourceMt5Section
            mt5={terminalDetail}
            sourceName={t(source.source.name)}
            hasAutoLaunchSetting={hasAutoLaunchSetting}
            autoLaunchOnStartup={autoLaunchOnStartup}
            busy={busy}
            launching={launchingSourceId === source.source.sourceId}
            installingBridge={installingMt5Bridge}
            onLaunch={() => onLaunch(source.source.sourceId)}
            onInstallBridge={onInstallMt5Bridge ? () => onInstallMt5Bridge(terminalDetail.selectedPath ?? terminalDetail.path) : undefined}
            onRecheckBridge={() => onTest(source.source.sourceId)}
            onConfigure={settings => onConfigureMt5(source.source.sourceId, settings)}
          />}
          <DataSourceSettingsForm
            source={source}
            busy={busy}
            onSave={onSaveSettings}
            onClearSecret={onClearSecret}
          />
          {!source.localGateway && source.network && (
            <DataSourceNetworkSection
              sourceId={source.source.sourceId}
              network={source.network}
              busy={busy}
              onSaved={onRefresh}
            />
          )}
          <div className="mkb-f-sec">
            <h3>{t("Gives")}</h3>
            <div className="mkb-dp-gives-grid">
              {buildSourceGivesRows(source).map((row, idx) => <Fragment key={idx}>
                <span>{row.left}</span>
                <span>{row.right}</span>
              </Fragment>)}
            </div>
          </div>
          <div className="mkb-f-sec">
            <h3>{t("Series using it now")}<span className="mkb-num">{num(source.held ?? 0, 0)}</span></h3>
            <div className="mkb-dp-acts">
              <TxButton size="sm" disabled={busy || !source.held} onClick={() => onRequestDeleteData(source)}>
                <span>{t("Delete this source's local data")}</span>
              </TxButton>
            </div>
          </div>
        </div>
      </> : <div className="mkb-f-body"><TxEmpty title={t("Select a source")} /></div>}
    </aside>
  );
}
