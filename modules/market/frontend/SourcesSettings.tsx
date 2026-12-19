/* Market's page in the settings window (platform.settings_section): concise summary and jump link
   to Market → Data → Sources so data sources have one full-featured management surface. */
import { t } from "./i18n";
import { useCallback, useEffect, useState } from "react";
import { TxButton, TxRow, TxSettingsGroup, TxSettingsNote, TxSettingsPage, type ModuleContext } from "@talyx/sdk";
import { errorText, panelCall, sourceOf, type Source, type SourcesAnswer } from "./panel/data";
import { groupsOf } from "./panel/Sources";

export function SourcesSettings({ ctx }: { ctx: ModuleContext }) {
  const [sources, setSources] = useState<Source[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [opening, setOpening] = useState(false);

  const refresh = useCallback(async () => {
    try { setSources((await panelCall<SourcesAnswer>(ctx, "sources")).sources.map(sourceOf)); }
    catch (error) { setProblem(errorText(error)); }
  }, [ctx]);
  useEffect(() => { void refresh(); }, [refresh]);

  const openInMarket = async () => {
    setOpening(true);
    setProblem(null);
    try {
      await ctx.platform.panels.openTarget({ module: "market", panelType: "main", objectId: "source" });
    } catch (error) {
      setProblem(errorText(error));
    } finally {
      setOpening(false);
    }
  };

  const groups = sources ? groupsOf(sources) : [];
  const attention = groups.find(g => g.id === "attention")?.sources.length ?? 0;
  const active = groups.find(g => g.id === "used")?.sources.length ?? 0;
  const summary = !sources
    ? t("Loading…")
    : attention > 0
      ? t("{active} active · {attention} need attention", { active, attention })
      : t("{active} active", { active });

  return <TxSettingsPage lede={t("Market data sources, API keys, coverage, and per-source network routes are managed in the Market panel.")}>
    <TxSettingsGroup title={t("Data sources")}>
      <TxRow
        tone={attention > 0 ? "failed" : "default"}
        title={t("Sources")}
        detail={summary}
      >
        <TxButton size="sm" loading={opening} onClick={() => void openInMarket()}>
          {t("Open in Market")}
        </TxButton>
      </TxRow>
      {problem && <TxSettingsNote tone="error">{problem}</TxSettingsNote>}
    </TxSettingsGroup>
  </TxSettingsPage>;
}
