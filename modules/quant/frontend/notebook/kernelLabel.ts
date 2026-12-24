/* Shared NotebookPage constants, cell metadata helpers, and plain-text Python 3.13 kernel status label. */
import { t } from "../i18n";
import type { Json } from "@talyx/sdk";
import type { ContractTypes as DeveloperTypes } from "../../../developer/public/ts/types";
import { kernelControls, type Cell, type CellType, type Doc } from "../notebook";

export type EditorProps = DeveloperTypes["view:text_editor"];
export type Answer = NonNullable<EditorProps["answer"]>;
export type Key = NonNullable<EditorProps["keys"]>[number];

export const KEYS: Key[] = ["Shift+Enter", "Ctrl+Enter", "Alt+Enter", "Ctrl+S"];

export const COMPLETION_KINDS: Record<
  string,
  NonNullable<Extract<Answer, { kind: "complete" }>["items"][number]["kind"]>
> = {
  function: "function",
  builtin_function: "function",
  method: "function",
  class: "class",
  type: "class",
  module: "module",
  instance: "variable",
  statement: "variable",
  param: "variable",
  keyword: "keyword",
  property: "property",
  path: "file",
  magic: "keyword",
};

export interface Actions {
  edit(cell: string, value: string): void;
  focus(cell: string): void;
  key(cell: string, key: Key): void;
  ask(cell: string, kind: "complete" | "inspect", request: { requestId: string; value: string; offset: number }): void;
  run(cell: string): void;
  move(cell: string, by: -1 | 1): void;
  remove(cell: string): void;
  convert(cell: string, type: CellType): void;
  clear(cell: string): void;
  editMarkdown(cell: string): void;
  toggleOutput(cell: string): void;
  packages(): void;
  interrupt(): void;
  tick(cell: string): void;
  reply(cell: string, value: string): void;
}

export const jupyterMeta = (cell: Cell) =>
  cell.metadata.jupyter !== null && typeof cell.metadata.jupyter === "object" && !Array.isArray(cell.metadata.jupyter)
    ? (cell.metadata.jupyter as Record<string, Json>)
    : {};

export const outputsHidden = (cell: Cell) => jupyterMeta(cell).outputs_hidden === true;

/** Plain-text Python 3.13 single-environment kernel status (silent when idle; spinner only while busy/starting). */
export function kernelLabel(
  doc: Doc,
  now: number,
  busy = kernelControls(doc).busy,
): { text: string; tone: "ok" | "busy" | "wait" | "off" } {
  const pyVer = doc.kernel.pythonVersion ?? doc.kernel.environment?.pythonVersion ?? "3.13";
  const mode = doc.kernel.mode ?? doc.kernel.environment?.mode;
  const python = mode === "overlay" ? `Python ${pyVer} · ${t("overlay")}` : `Python ${pyVer}`;
  if (!doc.connected) {
    return { text: `${python} · ${doc.kernel.sessionId === null ? t("connecting") : t("reconnecting")}`, tone: "wait" };
  }
  const waited = doc.kernel.since === undefined ? "" : ` · ${Math.max(0, Math.round((now - doc.kernel.since) / 1000))} s`;
  switch (doc.kernel.state) {
    case "none":
    case "preparing": {
      const preparation = doc.kernel.environment?.preparation ?? null;
      const step = preparation?.message ?? t("Preparing Python 3.13 environment");
      return { text: step + waited, tone: "wait" };
    }
    case "starting":
      return { text: t("{python} · starting{waited}", { python, waited }), tone: "wait" };
    case "restarting":
      return { text: t("{python} · restarting{waited}", { python, waited }), tone: "wait" };
    case "stopped":
    case "dead":
      return {
        text:
          doc.kernel.message !== null
            ? t("{python} · stopped: {message}", { python, message: doc.kernel.message.split("\n").slice(-3).join(" ") })
            : t("{python} · stopped", { python }),
        tone: "off",
      };
    default: {
      if (busy) return { text: t("{python} · running", { python }), tone: "busy" };
      if (doc.restarted) return { text: t("{python} · restarted", { python }), tone: "ok" };
      return { text: python, tone: "ok" };
    }
  }
}
