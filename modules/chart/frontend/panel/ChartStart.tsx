import { t } from "../i18n";
/* A new panel whose chart could not open (its default symbol unreachable, say): the top bar keeps symbol search, the
   chart area says why, and picking a symbol opens the chart on it. */
import { useState } from "react";
import { ModuleView, TxButton, TxDialog, TxIcon, type Json, type ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import type { ContractTypes } from "../../../market/public/ts/types";

export function ChartStart({ ctx, problem, onPick }: { ctx: ModuleContext; problem: string; onPick: (instrument: Instrument) => Promise<void> }) {
  const [searching, setSearching] = useState(false);
  const [shown, setShown] = useState(problem);
  const [opening, setOpening] = useState(false);
  const pick = (instrument: Instrument) => {
    setSearching(false);
    setOpening(true);
    onPick(instrument).catch(error => { setOpening(false); setShown(error instanceof Error ? error.message : String((error as { message?: unknown })?.message ?? error)); });
  };
  const props: ContractTypes["view:search_box"] = { query: "", placeholder: t("Symbol, name or code") };
  return <div className="chart-panel">
    <div className="chart-topbar" role="toolbar" aria-label={t("Chart")}>
      <TxButton variant="tool" size="sm" className="chart-tb-symbol" loading={opening} onClick={() => setSearching(true)}><TxIcon name="search" />{t("Symbol search")}</TxButton>
    </div>
    <p role="alert" className="chart-loading">{opening ? t("Opening chart…") : shown}</p>
    {searching && <TxDialog open onOpenChange={open => { if (!open) setSearching(false); }} title={t("Symbol search")} size="wide" footer={false}>
      <div className="chart-search">
        <ModuleView context={ctx} id="market.search_box" props={props as unknown as Json}
          on={{ selected: payload => pick((payload as unknown as { instrument: Instrument }).instrument), closed: () => setSearching(false) }} />
      </div>
    </TxDialog>}
  </div>;
}
