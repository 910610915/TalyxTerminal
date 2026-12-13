/* Minimal Publish dialog for immutable Allocation snapshots (`publish_snapshot(source="from_run")`).
   Zero legacy auto-production switches, zero Checks tables, zero factor/publish.css imports. */
import { t } from "../i18n";
import { useEffect, useState } from "react";
import { TxButton, TxDialog, TxInput } from "@talyx/sdk";

export function PublishSheet({
  open,
  defaultName,
  source,
  busy,
  onClose,
  onPublish,
}: {
  open: boolean;
  defaultName: string;
  source: string;
  busy: boolean;
  onClose(): void;
  onPublish(name: string, note: string): void;
}) {
  const [name, setName] = useState(defaultName);
  const [note, setNote] = useState("");

  useEffect(() => {
    if (open) {
      setName(defaultName);
      setNote("");
    }
  }, [open, defaultName]);

  return (
    <TxDialog
      open={open}
      onOpenChange={next => { if (!next) onClose(); }}
      title={t("Publish allocation snapshot")}
      footer={
        <>
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" disabled={busy || !name.trim()} onClick={() => onPublish(name.trim(), note.trim())}>
            {busy ? t("Publishing…") : t("Publish")}
          </TxButton>
        </>
      }
    >
      <div className="qx-publish-form">
        <strong>{source}</strong>
        <p className="fx-t2">
          {t("Publishes this run’s target period weights as an immutable allocation snapshot version in Library.")}
        </p>
        <TxInput
          aria-label={t("Snapshot name")}
          placeholder={defaultName}
          value={name}
          onChange={event => setName(event.target.value)}
        />
        <TxInput
          aria-label={t("Note (optional)")}
          placeholder={t("Note (optional)")}
          value={note}
          onChange={event => setNote(event.target.value)}
        />
      </div>
    </TxDialog>
  );
}
