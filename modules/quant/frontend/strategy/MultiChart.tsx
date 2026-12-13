/* Multi-symbol main picture: solid-surface equity + benchmark + underwater drawdown via Plot.tsx. */
import { t } from "../i18n";
import { Plot, type PlotFigure } from "../chart/Plot";

export function MultiChart({figure, why}: {figure: PlotFigure | null | undefined; why?: string}) {
  if (!figure) return <p className="fx-empty" role="status">{why ?? t("This chart was not built")}</p>;
  return <div className="fx-rch" data-size="l"><Plot figure={figure} ariaLabel={t("Equity and drawdown")} /></div>;
}
