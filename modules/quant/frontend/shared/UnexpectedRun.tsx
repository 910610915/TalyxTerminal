import { TxButton, TxDetails, TxFailure } from "@talyx/sdk";
import { t } from "../i18n";

/** Quant's own exception. The author's code errors keep their original result views and tracebacks. */
export function UnexpectedRun({details, onRetry}: {details: Record<string, unknown>; onRetry?(): void}) {
  const text = JSON.stringify(details, null, 2);
  return <div>
    <TxFailure title={t("The run stopped unexpectedly")} actions={onRetry && <TxButton size="sm" onClick={onRetry}>{t("Run current draft")}</TxButton>} />
    <TxDetails><pre className="qx-log">{text}</pre>
      <TxButton size="sm" onClick={() => void navigator.clipboard.writeText(text)}>{t("Copy")}</TxButton>
    </TxDetails>
  </div>;
}
