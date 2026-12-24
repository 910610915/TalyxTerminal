/* Publish immutable strategy_returns snapshot dialog extracted from StrategyPage. */
import { TxButton, TxDialog, TxInput } from "@talyx/sdk";
import { t } from "../i18n";
import { universeText } from "../objects";
import type { StrategyRun, StrategyRunRow } from "./api";

export function PublishDialog({
  open,
  onOpenChange,
  busy,
  selected,
  run,
  chosenParams,
  name,
  note,
  onNameChange,
  onNoteChange,
  onSubmit,
}: {
  open: boolean;
  onOpenChange(open: boolean): void;
  busy: boolean;
  selected: StrategyRunRow | null;
  run: StrategyRun | null;
  chosenParams: string | null;
  name: string;
  note: string;
  onNameChange(value: string): void;
  onNoteChange(value: string): void;
  onSubmit(): void;
}) {
  return (
    <TxDialog
      open={open}
      onOpenChange={onOpenChange}
      title={t("Publish strategy returns snapshot")}
      footer={
        <>
          <TxButton onClick={() => onOpenChange(false)}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" disabled={busy} onClick={onSubmit}>
            {busy ? t("Publishing…") : t("Publish snapshot")}
          </TxButton>
        </>
      }
    >
      <div className="qx-publish-form">
        <p className="qx-muted">{t("Creates an immutable strategy returns snapshot version in the global library from run #{number}.", { number: selected?.number ?? "" })}</p>
        <p>{[chosenParams, universeText(run?.settings.data ?? {}, null), run?.settings.data.since, run?.dataTo].filter(Boolean).join(" · ")}</p>
        <div className="qx-data-grid">
          <span className="qx-data-key">{t("Snapshot name")}</span>
          <TxInput aria-label={t("Snapshot name")} value={name} onChange={e => onNameChange(e.target.value)} />
          <span className="qx-data-key">{t("Note")}</span>
          <TxInput aria-label={t("Note")} placeholder={t("Optional release note")} value={note} onChange={e => onNoteChange(e.target.value)} />
        </div>
      </div>
    </TxDialog>
  );
}
