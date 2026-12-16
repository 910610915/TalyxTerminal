import { type ProductExtensions, type HomeEntry } from "../productExtensions";
import { platformRuntime } from "../kernel/runtime";
import { t } from "../i18n";
import { HomeRankings } from "./HomeRankings";
import { LauncherArtwork } from "./LauncherArtwork";

const order = ["market", "chart", "market.intelligence", "quant", "agent", "developer", "market.monitor"];
const rank = (id: string) => order.includes(id) ? order.indexOf(id) : order.length;

export const desktop: ProductExtensions = {
  homeEntries(modules) {
    const entries: HomeEntry[] = modules.map(({ id, name }) => ({
      id, owner: id, name: id === "quant" ? t("Quantitative research & simulations") : name,
    }));
    if (platformRuntime().kernel.panelType("market.intelligence"))
      entries.push({ id: "market.intelligence", panelType: "market.intelligence", owner: "market", name: t("Insights") });
    if (platformRuntime().kernel.panelType("market.monitor"))
      entries.push({ id: "market.monitor", panelType: "market.monitor", owner: "market", name: t("Stock monitor"), icon: "bell" });
    return entries.sort((a, b) => rank(a.id) - rank(b.id));
  },
  Overview: ({ open }) => <HomeRankings onChart={symbol => open("chart", symbol)} />,
  Artwork: LauncherArtwork,
  async resolveSheet(id, symbol) {
    if (id !== "chart") throw new Error(t("Unknown security {code}", { code: symbol }));
    const { items } = await platformRuntime().bridge.call("market.instruments.get", { symbols: [symbol] }) as {
      items: { status: string; instrument?: { instrumentId: string } | null }[];
    };
    const match = items[0];
    if (!match?.instrument || !["found", "redirect"].includes(match.status))
      throw new Error(t("Unknown security {code}", { code: symbol }));
    return { panelType: "chart.main", objectId: `instrument:${match.instrument.instrumentId}/1d` };
  },
  groupSheets: (kind, beside, target) => kind === "module:chart" && (beside || (typeof target === "string" && target.startsWith("chart:"))),
  projectDefaultsOwner: "quant",
};
