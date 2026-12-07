import { t } from "../i18n";
/* Symbol search: TradingView's large search overlay, with Market's search box inside (Market owns the catalog, the
   categories and the rows). Picking switches the chart's symbol, adds a comparison, or appends to a watchlist section. */
import { ModuleView, TxDialog, type Json, type ModuleContext } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import type { ContractTypes } from "../../../market/public/ts/types";
import { commit, message, openOverlay, store, switchSymbol, useStore } from "../store";
import { addToWatchlist, consumePendingWatchlistSection, notifyWatchlistFeedback, peekPendingWatchlistSection } from "../rail/watchlists";
import { comparisonColor, newComparisonColor } from "../engine/theme";

export function SymbolSearch({ ctx, panelId, mode, query, watchlistId }: { ctx: ModuleContext; panelId: string; mode: "symbol" | "compare" | "watchlist"; query: string; watchlistId?: string }) {
  const close = () => {
    if (mode === "watchlist" && watchlistId) consumePendingWatchlistSection(panelId, watchlistId);
    openOverlay(panelId, null);
  };
  const current = useStore(state => state.charts[state.layouts[panelId]?.active ?? ""]?.chart?.document.instrument.instrumentId);
  const targetSectionName = useStore(state => {
    if (mode !== "watchlist" || !watchlistId) return "";
    const pendingId = peekPendingWatchlistSection(panelId, watchlistId);
    if (!pendingId) return "";
    return state.watchlists[watchlistId]?.sections.find(section => section.id === pendingId)?.name.trim() ?? "";
  });
  const picked = (instrument: Instrument) => {
    const sectionId = mode === "watchlist" && watchlistId ? consumePendingWatchlistSection(panelId, watchlistId) : null;
    openOverlay(panelId, null);
    const layout = store.getState().layouts[panelId];
    if (mode === "watchlist") {
      if (!watchlistId) return;
      void addToWatchlist(ctx, watchlistId, instrument, sectionId)
        .then(result => {
          if (result.status === "added") {
            notifyWatchlistFeedback({ watchlistId, message: null, expandedSectionId: result.sectionId });
          } else {
            notifyWatchlistFeedback({ watchlistId, message: result.message });
          }
        })
        .catch(failed => {
          notifyWatchlistFeedback({ watchlistId, message: message(failed) });
        });
      return;
    }
    if (mode === "compare") {
      // TradingView turns the price scale to percent when a symbol is compared.
      const document = store.getState().charts[layout.active].chart!.document, scale = document.display.scale ?? {};
      const color = newComparisonColor(document.comparisons.map((item, at) => item.color ?? comparisonColor(at)));
      void commit(ctx, layout.active, [{ type: "comparison.add", id: `cmp-${crypto.randomUUID().slice(0, 8)}`, instrumentId: instrument.instrumentId, scale: "same_percent", color },
        { type: "display.update", patch: { scale: { ...scale, mode: "percent" } } }]);
      return;
    }
    switchSymbol(ctx, panelId, instrument.instrumentId);
  };
  const watchlistTitle = targetSectionName ? t("Add to {section}", { section: targetSectionName }) : t("Add symbol");
  const watchlistPlaceholder = targetSectionName ? t("Add to {section}…", { section: targetSectionName }) : t("Add symbol");
  const props: ContractTypes["view:search_box"] = { query, placeholder: mode === "symbol" ? t("Symbol, name or code") : mode === "compare" ? t("Compare symbol") : watchlistPlaceholder, ...(current ? { currentInstrumentId: current } : {}) };
  return <TxDialog open onOpenChange={open => { if (!open) close(); }} title={mode === "compare" ? t("Compare symbol") : mode === "watchlist" ? watchlistTitle : t("Symbol search")} size="wide" footer={false}>
    <div className="chart-search">
      <ModuleView context={ctx} id="market.search_box" props={props as unknown as Json}
        on={{ selected: payload => picked((payload as unknown as { instrument: Instrument }).instrument), closed: close }} />
    </div>
  </TxDialog>;
}
