import { useCallback, useEffect, useState } from "react";
import { Platform, TxAlert, TxButton, TxDialog, useTxToast, type ModuleContext } from "@talyx/sdk";
import { t } from "../i18n";
import { message } from "./errors";

export function ModuleLogsDialog({
  ctx,
  moduleId,
  moduleName,
  onClose,
}: {
  ctx: ModuleContext;
  moduleId: string;
  moduleName: string;
  onClose(): void;
}) {
  const toast = useTxToast();
  const [data, setData] = useState<Platform.ModuleLogsOutput | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const result = await Platform.createClient(ctx)["modules.logs"]({ id: moduleId, tail: 300, maxChars: 12000 });
      setData(result);
    } catch (reason) {
      setError(message(reason));
    } finally {
      setLoading(false);
    }
  }, [ctx, moduleId]);

  useEffect(() => {
    void load();
  }, [load]);

  const text = (data?.lines ?? []).map(line => `[${line.ts}] ${line.text}`).join("\n");

  const copyLogs = async () => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      toast({ title: t("Logs copied"), tone: "done" });
    } catch {
      setError(t("Could not copy logs to clipboard."));
    }
  };

  return (
    <TxDialog
      open
      size="standard"
      onOpenChange={open => { if (!open) onClose(); }}
      title={t("Logs · {name}", { name: moduleName })}
      footer={
        <>
          <TxButton disabled={loading || !text} onClick={() => void copyLogs()}>{t("Copy")}</TxButton>
          <TxButton loading={loading} onClick={() => void load()}>{t("Refresh")}</TxButton>
          <TxButton variant="primary" onClick={onClose}>{t("Close")}</TxButton>
        </>
      }
    >
      <div className="developer-logs-body">
        {error && <TxAlert title={t("Logs could not be loaded")}>{error}</TxAlert>}
        {data && (
          <div className="developer-logs-meta">
            <span>{t("State: {state}", { state: data.state })}</span>
            <span>{t("{shown} of {total} lines", { shown: data.lines.length, total: data.totalLines })}</span>
            {(data.truncatedLines > 0 || data.truncatedChars) && (
              <span>{t("Showing latest redacted output")}</span>
            )}
          </div>
        )}
        {data && data.lines.length === 0 ? (
          <p className="developer-muted">{t("No recent log output.")}</p>
        ) : (
          <pre className="developer-logs-pre">{loading && !data ? t("Loading logs…") : text}</pre>
        )}
      </div>
    </TxDialog>
  );
}
