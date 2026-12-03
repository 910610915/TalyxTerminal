import { t } from "./i18n";

export interface DataProgress {
  stage?: string;
  activity?: string | null;
  step?: string | null;
  nextStep?: string | null;
  providers?: string[] | null;
  done?: number;
  total?: number;
  waitingFor?: string | null;
}

const phases: Record<string, string> = {
  inputs: t("Preparing model inputs"), members: t("Fetching index members"), indexPrices: t("Checking historical constituent identities"),
  names: t("Checking instruments"), prices: t("Checking bars and filling gaps"), checking: t("Checking price coverage"),
  export: t("Exporting data"), facts: t("Fetching industry and shares"), classification: t("Downloading industry classifications"),
  readIndustry: t("Reading stored classifications"), shares: t("Downloading shares outstanding"), readShares: t("Reading stored share counts"), snapshot: t("Verifying the data snapshot"),
  environment: t("Preparing the environment"), compute: t("Computing values"), numbers: t("Groups, IC, checks"),
  train: t("Training the model"), optimize: t("Optimizing period"), backtest: t("Backtesting"), results: t("Results"),
};

export function dataActivity(p: DataProgress) {
  const stage = phases[p.step ?? ""] ?? phases[p.stage ?? ""] ?? t("Preparing the data");
  const source = p.providers?.join(", ");
  const total = p.total ?? 0;
  const fraction = total > 0 ? (p.done ?? 0) / total : null;
  const count = fraction === null ? undefined : t("{done} of {total} ({percent}%)", {done: p.done ?? 0, total, percent: Math.floor(fraction * 100)});
  const parts = [count,
    source, p.activity, p.waitingFor ? t("Waiting for {source}", {source: p.waitingFor}) : undefined];
  return {stage, count: parts.filter(Boolean).join(" · ") || undefined,
    value: fraction};
}

const following: Record<string, string> = {
  members: "indexPrices", indexPrices: "names", names: "prices", prices: "export", export: "checking",
};

export function RunActivity({current, next, data}: {current: {stage: string; count?: string}; next: string; data?: DataProgress | null}) {
  const upcoming = data?.nextStep ?? following[data?.step ?? ""] ?? next;
  return <div className="qx-run-activity" role="status">
    <span><strong>{current.stage}</strong>{current.count && <span> · {current.count}</span>}</span>
    <span>{t("Next: {stage}", {stage: phases[upcoming] ?? upcoming})}</span>
  </div>;
}
