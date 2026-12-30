import { t } from "../i18n";
/* Snapshot and export: the chart as an image (download or copy), the bars and every indicator output as a file. */
import { formatShortcut, TxButton, TxIcon, TxMenu, useTxToast, type ModuleContext } from "@talyx/sdk";
import { post } from "../api";
import { message, useStore } from "../store";
import type { ChartBinding } from "../chart/binding";

function save(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob), link = document.createElement("a");
  link.href = url; link.download = filename; link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const imageOf = (binding: ChartBinding) => new Promise<Blob>((done, fail) =>
  binding.view!.screenshot().toBlob(blob => blob ? done(blob) : fail(new Error(t("The chart could not be drawn as an image"))), "image/png"));

export function SnapshotMenu({ ctx, chartId, binding, name }: { ctx: ModuleContext; chartId: string; binding: () => ChartBinding | undefined; name: string }) {
  const toast = useTxToast();
  const fail = (error: unknown) => toast({ title: t("Couldn't finish"), detail: message(error), tone: "failed" });
  const stamp = () => new Date().toISOString().slice(0, 16).replace(/[:T]/g, "-");
  const exportAs = async (format: "csv" | "json" | "parquet") => {
    try {
      const file = await post(ctx, "/charts/export", { chartId, format }, { timeoutMs: 60_000 });
      const response = await ctx.routes.fetch(`/charts/export/${encodeURIComponent(file.downloadId)}`);
      if (!response.ok) {
        throw new Error(t("{path} answered {status}", { path: "/charts/export", status: response.status }));
      }
      save(await response.blob(), file.filename);
      toast({ title: t("Exported {rows} rows", { rows: file.rows.toLocaleString("en-US") }), detail: file.filename });
    } catch (error) {
      fail(error);
    }
  };
  const viewReady = useStore(state => Boolean(state.charts[chartId]?.viewReady));
  const shown = viewReady || Boolean(binding()?.view);
  return <TxMenu label={t("Snapshot and export")} align="end" trigger={<TxButton variant="tool" size="sm" aria-label={t("Snapshot and export")}><TxIcon name="camera" /></TxButton>}
    items={[
      ...(shown ? [
        { id: "download", label: t("Download image"), icon: "download" as const, onSelect: () => void imageOf(binding()!).then(blob => save(blob, `${name}_${stamp()}.png`), fail) },
        { id: "copy", label: t("Copy image"), icon: "copy" as const, shortcut: formatShortcut("Ctrl+Shift+S"), onSelect: () => void imageOf(binding()!)
          .then(blob => navigator.clipboard.write([new ClipboardItem({ "image/png": blob })])).then(() => toast({ title: t("Image copied") }), fail) },
      ] : []),
      { id: "csv", label: t("Export data as CSV"), separated: Boolean(shown), group: t("Data"), onSelect: () => void exportAs("csv") },
      { id: "json", label: t("Export data as JSON"), onSelect: () => void exportAs("json") },
      { id: "parquet", label: t("Export data as Parquet"), onSelect: () => void exportAs("parquet") },
    ]} />;
}
