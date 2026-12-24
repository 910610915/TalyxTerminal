/* Individual notebook cell view: code/markdown editor, cell toolbar, outputs, stdin prompt, and cell notes. */
import { t } from "../i18n";
import { memo, useMemo, useState } from "react";
import {
  ModuleView,
  TxButton,
  TxCheckbox,
  TxIcon,
  TxIconButton,
  TxInput,
  TxMenu,
  type Json,
  type ModuleContext,
} from "@talyx/sdk";
import { NotebookOutput, renderMarkdown } from "../NotebookOutput";
import type { Cell } from "../notebook";
import { KEYS, outputsHidden, type Actions, type Answer, type EditorProps, type Key } from "./kernelLabel";

function CellOutputs({
  cell,
  hidden,
  input,
  actions,
}: {
  cell: Cell;
  hidden: boolean;
  input: { prompt: string; password: boolean } | undefined;
  actions: Actions;
}) {
  const id = cell.id;
  const result = cell.outputs.find(output => output.output_type === "execute_result");
  return (
    <>
      <TxButton
        size="sm"
        variant="quiet"
        className="qx-nb-prompt qx-nb-out-prompt"
        onClick={() => actions.toggleOutput(id)}
        title={hidden ? t("Show output") : t("Hide output")}
      >
        {result !== undefined && !hidden
          ? t("Out[{executionCount}]:", { executionCount: cell.executionCount !== null ? cell.executionCount : " " })
          : ""}
      </TxButton>
      <div className="qx-nb-outputs">
        {hidden ? (
          <TxButton size="sm" variant="quiet" className="qx-nb-hidden" onClick={() => actions.toggleOutput(id)}>
            {t("Output hidden · show")}
          </TxButton>
        ) : (
          cell.outputs.map((output, index) => (
            <NotebookOutput
              key={index}
              output={output}
              onStop={actions.interrupt}
              live={cell.status === "running" || cell.status === "queued"}
            />
          ))
        )}
        {input !== undefined && (
          <InputLine prompt={input.prompt} password={input.password} onReply={value => actions.reply(id, value)} />
        )}
        {cell.note !== null &&
          (cell.note.kind === "interrupted" ? (
            <p className="qx-nb-note">{t("Interrupted")}</p>
          ) : (
            <div className="qx-nb-note" data-tone="warn" role="alert">
              <span>{cell.note.message}</span>
              {cell.note.code === "pip_blocked" && (
                <TxButton size="sm" onClick={actions.packages}>
                  <TxIcon name="box" />
                  {t("Open packages")}
                </TxButton>
              )}
            </div>
          ))}
      </div>
    </>
  );
}

export const NotebookCell = memo(function NotebookCell({
  ctx,
  canRun,
  cell,
  active,
  actions,
  answer,
  focusRequestId,
  ticked,
  ticking,
  input,
}: {
  ctx: ModuleContext;
  canRun: boolean;
  cell: Cell;
  active: boolean;
  actions: Actions;
  answer: Answer | undefined;
  focusRequestId: string | undefined;
  ticked: boolean;
  ticking: boolean;
  input: { prompt: string; password: boolean } | undefined;
}) {
  const id = cell.id;
  const on = useMemo(
    () => ({
      changed: (payload: Json) => actions.edit(id, (payload as { value: string }).value),
      focus: (payload: Json) => {
        if ((payload as { focused: boolean }).focused) actions.focus(id);
      },
      key: (payload: Json) => actions.key(id, (payload as { key: Key }).key),
      complete: (payload: Json) => actions.ask(id, "complete", payload as { requestId: string; value: string; offset: number }),
      inspect: (payload: Json) => actions.ask(id, "inspect", payload as { requestId: string; value: string; offset: number }),
    }),
    [id, actions],
  );
  const language = cell.type === "code" ? "python" : cell.type === "markdown" ? "markdown" : "plaintext";
  const props = useMemo(
    () =>
      ({
        value: cell.source,
        language,
        autoHeight: true,
        keys: KEYS,
        assist: cell.type === "code",
        ...(answer !== undefined ? { answer } : {}),
        ...(focusRequestId !== undefined ? { focusRequestId } : {}),
      } satisfies EditorProps as unknown as Json),
    [cell.source, language, cell.type, answer, focusRequestId],
  );
  const prompt =
    cell.type !== "code" ? "" : cell.status !== "idle" ? "[*]:" : cell.executionCount !== null ? `[${cell.executionCount}]:` : "[ ]:";
  const hidden = outputsHidden(cell);
  const rendered = cell.type === "markdown" && !cell.editing;
  const hasOutputs = cell.type === "code" && (cell.outputs.length > 0 || cell.note !== null || input !== undefined);

  return (
    <div
      className="qx-nb-cell"
      role="listitem"
      data-active={active}
      data-status={cell.status}
      data-ticked={ticked ? "" : undefined}
      data-ticking={ticking ? "" : undefined}
      onPointerDown={() => actions.focus(id)}
    >
      <div className="qx-nb-prompt">{prompt}</div>
      {cell.type === "code" && (
        <span className="qv-notebook-tick" onPointerDown={event => event.stopPropagation()}>
          <TxCheckbox checked={ticked} onCheckedChange={() => actions.tick(id)} name={t("Select for Extract to new object")} />
        </span>
      )}
      <div className="qx-nb-source" data-kind={cell.type}>
        {rendered ? (
          <div
            className="qx-nb-markdown qx-nb-rendered"
            onDoubleClick={() => actions.editMarkdown(id)}
            title={t("Double-click to edit")}
            dangerouslySetInnerHTML={{ __html: renderMarkdown(cell.source, cell.attachments) }}
          />
        ) : (
          <div className="qx-nb-editor">
            <ModuleView id="developer.text_editor" context={ctx} props={props} on={on} />
          </div>
        )}
        <div className="qx-nb-tools">
          <TxIconButton
            size="sm"
            icon="play"
            disabled={cell.type === "code" && !canRun}
            label={cell.type === "code" ? t("Run cell (Shift+Enter)") : t("Show (Shift+Enter)")}
            onClick={() => actions.key(id, "Shift+Enter")}
          />
          <TxIconButton size="sm" icon="arrow-up" label={t("Move up")} onClick={() => actions.move(id, -1)} />
          <TxIconButton size="sm" icon="arrow-down" label={t("Move down")} onClick={() => actions.move(id, 1)} />
          <TxMenu
            label={t("Cell actions")}
            align="end"
            items={[
              ...(rendered ? [{ id: "edit", label: t("Edit"), icon: "edit" as const, onSelect: () => actions.editMarkdown(id) }] : []),
              cell.type === "code"
                ? { id: "markdown", label: t("Change to text"), icon: "file", onSelect: () => actions.convert(id, "markdown") }
                : { id: "code", label: t("Change to code"), icon: "code", onSelect: () => actions.convert(id, "code") },
              ...(cell.type === "code" && cell.outputs.length > 0
                ? [{ id: "clear", label: t("Clear output"), icon: "close" as const, onSelect: () => actions.clear(id) }]
                : []),
              { id: "delete", label: t("Delete cell"), icon: "trash", tone: "danger", separated: true, onSelect: () => actions.remove(id) },
            ]}
            trigger={<TxIconButton size="sm" icon="more" label={t("Cell actions")} />}
          />
        </div>
      </div>
      {hasOutputs && <CellOutputs cell={cell} hidden={hidden} input={input} actions={actions} />}
    </div>
  );
});

function InputLine({ prompt, password, onReply }: { prompt: string; password: boolean; onReply(value: string): void }) {
  const [value, setValue] = useState("");
  return (
    <div className="qv-notebook-input">
      <span>{prompt}</span>
      <TxInput
        autoFocus
        type={password ? "password" : "text"}
        value={value}
        onChange={event => setValue(event.target.value)}
        onKeyDown={event => {
          if (event.key === "Enter") onReply(value);
        }}
      />
    </div>
  );
}
