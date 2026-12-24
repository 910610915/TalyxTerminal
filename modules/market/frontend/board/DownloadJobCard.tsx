/* Shared download task card used by Market's Get Data and Local Library tabs. */
import { TxButton, TxProgress } from "@talyx/sdk";
import { t } from "../i18n";
import { failureKindLabel, type Task } from "../panel/data";

export function DownloadJobCard({
  task,
  showCancelWhenDone = true,
  onControl,
}: {
  task: Task;
  showCancelWhenDone?: boolean;
  onControl: (op: "cancel" | "resume" | "retry_failed", jobId: string, billing?: "free" | "paid") => void;
}) {
  const canRetry = (task.canRetry ?? (task.failed ?? 0) > 0) && task.state !== "running" && task.state !== "waiting";
  const canCancel = task.state !== "failed" && (showCancelWhenDone || task.state !== "done");
  const pct = task.state === "done" ? 100 : (task.done / Math.max(1, task.total)) * 100;

  return (
    <div className="mkb-dp-job">
      <div className="l1">
        <span className="what">{task.title}</span>
        {task.state === "interrupted" && (
          <TxButton size="sm" variant="quiet" onClick={() => onControl("resume", task.id, task.billing)}>
            <span>{t("Resume")}</span>
          </TxButton>
        )}
        {canRetry && (
          <TxButton size="sm" variant="quiet" onClick={() => onControl("retry_failed", task.id, task.billing)}>
            <span>{t("Retry failed")}</span>
          </TxButton>
        )}
        {canCancel && (
          <TxButton size="sm" variant="quiet" onClick={() => onControl("cancel", task.id, task.billing)}>
            <span>{t("Cancel")}</span>
          </TxButton>
        )}
      </div>
      <TxProgress value={pct} />
      <div className="l3">
        <span className="mkb-num">{task.done} / {task.total}</span>
        <span className="jst">{task.text || task.detail}</span>
      </div>
      {task.failures && task.failures.length > 0 && (
        <div className="mkb-dp-job-fails">
          {task.failures.slice(0, 3).map((f, idx) => (
            <span key={`${f.target}-${f.kind}-${idx}`} className="mkb-dp-job-fail-line">
              {f.target} · {failureKindLabel(f.kind)}: {f.problem?.message || f.problem?.code || t("Failed")}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}
