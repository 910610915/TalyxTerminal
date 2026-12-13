import { TxButton } from "@talyx/sdk";
import { t } from "../i18n";
import type { SignalInputsPreflight } from "./api";

export function SplitPreview({params, run, preflight, onEdit}: {
  params: Record<string, unknown>;
  run: Record<string, unknown>;
  preflight: SignalInputsPreflight | null;
  onEdit?: () => void;
}) {
  const train = Number(params.trainBars);
  const validation = Number(params.valBars);
  const test = Number(params.testBars);
  const step = Number(params.stepBars ?? test);
  const delay = Math.max(run.returnClock === "next_open_to_next_open" ? 1 : 0, Number(run.delay));
  const gap = delay + Number(run.holding) - 1;
  const total = train + validation + test + (validation ? 2 : 1) * gap + 2 * step;
  if (!Number.isFinite(total)) return null;
  const width = (bars: number) => String(100 * bars / total) + "%";
  const parts = [
    ["train", t("Train"), train],
    ["gap", t("Purge gap"), gap],
    ["validation", t("Validation"), validation],
    ["test", t("Test"), test],
  ] as const;
  return <section className="sg-split-preview" aria-label={t("Rolling splits")}>
    <div className="sg-split-details">
      <b>{params.expanding ? t("Expanding training window") : t("Rolling splits")}</b>
      <span className="sg-split-head-right">
        <span>{t("Step bars")} <b className="fx-num">{step}</b></span>
        {onEdit && <TxButton variant="quiet" size="sm" onClick={onEdit}>{t("Edit parameters")}</TxButton>}
      </span>
    </div>
    <div className="sg-split-legend">
      {parts.map(([id, label, n]) => n > 0 &&
        <span key={id} className="sg-split-legend-item" data-part={id}>
          <span className="sg-split-swatch" data-part={id} aria-hidden="true" />
          <span>{label} <b className="fx-num">{n}</b></span>
        </span>)}
    </div>
    {[0, 1, 2].map(index => (
      <div key={index} className="sg-split-row">
        <span className="sg-split-fold">{t("Fold {n}", { n: index + 1 })}</span>
        <div className="sg-split-range" aria-hidden="true">
          <span style={{width: width(params.expanding ? 0 : index * step)}} />
          <span data-part="train" style={{width: width(train + (params.expanding ? index * step : 0))}} />
          {validation > 0 && <>
            <span data-part="gap" style={{width: width(gap)}} />
            <span data-part="validation" style={{width: width(validation)}} />
          </>}
          <span data-part="gap" style={{width: width(gap)}} />
          <span data-part="test" style={{width: width(test)}} />
        </div>
      </div>
    ))}
    <div className="sg-split-details">
      <span>{t("First test bar")} <b className="fx-num">{total - test - 2 * step + 1}</b></span>
      {preflight?.barCount != null && <span>{t("{bars} bars", {bars: preflight.barCount})}</span>}
    </div>
  </section>;
}
