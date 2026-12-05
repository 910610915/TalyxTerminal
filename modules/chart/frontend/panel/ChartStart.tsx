import { t } from "../i18n";
/* A new panel whose chart could not open (its default symbol unreachable, say): the top bar keeps symbol search, and
   the body renders a centered recovery state with Retry, Symbol search, and Network settings. */
import { useState } from "react";
import { ModuleView, TxButton, TxDialog, TxIcon, type Json, type ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import type { ContractTypes } from "../../../market/public/ts/types";

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String((error as { message?: unknown })?.message ?? error);
}

export function ChartStart({ ctx, problem, onPick, onRetry }: {
  ctx: ModuleContext;
  problem: string;
  onPick: (instrument: Instrument) => Promise<void>;
  onRetry?: () => Promise<void>;
}) {
  const [searching, setSearching] = useState(false);
  const [shown, setShown] = useState(problem);
  const [opening, setOpening] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const pick = (instrument: Instrument) => {
    setSearching(false);
    setOpening(true);
    onPick(instrument).catch(error => { setOpening(false); setShown(errorText(error)); });
  };
  const retry = () => {
    if (!onRetry) return;
    setRetrying(true);
    onRetry().catch(error => { setRetrying(false); setShown(errorText(error)); });
  };
  const props: ContractTypes["view:search_box"] = { query: "", placeholder: t("Symbol, name or code") };
  return <div className="chart-panel">
    <div className="chart-bar-wrap chart-topbar-wrap">
      <div className="chart-topbar" role="toolbar" aria-label={t("Chart")}>
        <TxButton variant="tool" size="sm" className="chart-tb-symbol" loading={opening} disabled={retrying} onClick={() => setSearching(true)}><TxIcon name="search" />{t("Symbol search")}</TxButton>
      </div>
    </div>
    <div className="chart-start-body">
      <div className="chart-start-card">
        <TxIcon name="alert" className="chart-start-icon" />
        <h3 className="chart-start-title">{t("Chart couldn't open")}</h3>
        <p role="alert" className="chart-start-problem">{opening || retrying ? t("Opening chart…") : shown}</p>
        <div className="chart-start-actions">
          {onRetry && <TxButton variant="primary" size="sm" loading={retrying} disabled={opening} onClick={retry}><TxIcon name="refresh" />{t("Retry")}</TxButton>}
          <TxButton variant={onRetry ? undefined : "primary"} size="sm" disabled={opening || retrying} onClick={() => setSearching(true)}><TxIcon name="search" />{t("Symbol search")}</TxButton>
          <TxButton variant="quiet" size="sm" onClick={() => ctx.platform?.settings?.open("general")}><TxIcon name="settings" />{t("Network settings")}</TxButton>
        </div>
        <p className="chart-muted chart-start-hint">{t("Pick another symbol, or check your proxy in Settings → General → Network.")}</p>
      </div>
    </div>
    {searching && <TxDialog open onOpenChange={open => { if (!open) setSearching(false); }} title={t("Symbol search")} size="wide" footer={false}>
      <div className="chart-search">
        <ModuleView context={ctx} id="market.search_box" props={props as unknown as Json}
          on={{ selected: payload => pick((payload as unknown as { instrument: Instrument }).instrument), closed: () => setSearching(false) }} />
      </div>
    </TxDialog>}
  </div>;
}
