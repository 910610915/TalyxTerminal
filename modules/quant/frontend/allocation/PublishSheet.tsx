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
  unpublishedStrategies = [],
  error,
  onOpenStrategy,
  onClose,
  onPublish,
}: {
  open: boolean;
  defaultName: string;
  source: string;
  busy: boolean;
  unpublishedStrategies?: { objectId?: string; name: string }[];
  error?: string | null;
  onOpenStrategy?(objectId: string): void;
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

  const blockedByUnpublished = unpublishedStrategies.length > 0;

  return (
    <TxDialog
      open={open}
      onOpenChange={next => { if (!next) onClose(); }}
      title={t("Publish allocation snapshot")}
      footer={
        <>
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" disabled={busy || !name.trim() || blockedByUnpublished} onClick={() => onPublish(name.trim(), note.trim())}>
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
        {blockedByUnpublished && (
          <div className="al-pool-picker" role="alert">
            <p className="al-publish-warn">
              {t("Publish these workspace strategies as snapshots first before publishing this allocation: {names}", {
                names: unpublishedStrategies.map(s => s.name).join(", "),
              })}
            </p>
            {onOpenStrategy && (
              <div className="al-inline">
                {unpublishedStrategies.filter(s => Boolean(s.objectId)).map(s => (
                  <TxButton key={s.objectId} size="sm" variant="quiet" className="al-inline-btn" onClick={() => { onClose(); onOpenStrategy(s.objectId!); }}>
                    {t("Open {name}", { name: s.name })}
                  </TxButton>
                ))}
              </div>
            )}
          </div>
        )}
        {error && <p className="al-publish-err" role="alert">{error}</p>}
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
