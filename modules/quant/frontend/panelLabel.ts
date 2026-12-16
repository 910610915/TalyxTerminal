import { useEffect, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { createClient } from "../../market/public/ts/types";
import { KINDS, type Kind } from "./objects";
import { t } from "./i18n";

// Only abbreviate explicit labels. Never infer the strategy from the code or from current settings.
const leadingStock = /^(?:CN:)?(\d{6}\.(?:SH|SZ|BJ))(?=$|[\s·｜|])/i;

export function panelLabel(kind: Kind, results: boolean, name: string, stockName?: string) {
  const role = kind === "strategy" && results ? t("Backtest") : KINDS[kind].label;
  const match = leadingStock.exec(name);
  if (!match) return name === role || name.startsWith(role + " · ") ? name : role + " · " + name;

  const symbol = match[1];
  let subject = name.slice(match[0].length).replace(/^[\s·｜|]+/, "");
  if (kind === "strategy") {
    const sma = /^SMA\s*(\d+)\s*[-/]\s*(\d+)(?:\s+多头研究)?$/i.exec(subject);
    if (sma) subject = t("MA {fast}/{slow}", { fast: sma[1], slow: sma[2] });
    subject = subject.replace(/^买入并?持有对照(?=\s|$)/, "持有对照");
  }
  return [role, stockName || symbol, subject].filter(Boolean).join(" · ");
}

// Query the local instrument catalogue only for codes explicitly present in the title.
// Key the result by symbol so switching tabs never borrows the previous stock's name.
export function usePanelLabel(ctx: ModuleContext, kind: Kind | undefined, results: boolean, name: string) {
  const symbol = kind && leadingStock.exec(name)?.[1].toUpperCase();
  const [stock, setStock] = useState<{symbol: string; name: string}>();
  useEffect(() => {
    if (!symbol) return;
    let current = true;
    async function lookup(code: string) {
      const page = await createClient(ctx)["instruments.get"]({symbols: [code]});
      const match = page.items[0];
      const item = match?.instrument;
      if (current && match?.status === "found" && item?.symbol === code && item.name?.trim()) {
        setStock({symbol: code, name: item.name.trim()});
      }
    }
    void lookup(symbol).catch(() => { /* A title must work without Market. */ });
    return () => { current = false; };
  }, [ctx, symbol]);
  return kind ? panelLabel(kind, results, name, stock && stock.symbol === symbol ? stock.name : undefined) : name;
}
