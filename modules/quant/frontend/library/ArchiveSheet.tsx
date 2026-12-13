/* Ref-protected snapshot version deletion sheet (`manage_library(op="delete_version")`).
   Blocks deletion and lists blocking consumers whenever active `refs` exist across any workspace. */
import { t } from "../i18n";
import { useEffect, useState } from "react";
import { ContractError, TxButton, TxSheet } from "@talyx/sdk";
import { bindingLabel, mdy, nf, ownerLabel } from "./format";
import type { DeleteImpact, LibraryApi, SnapshotRef, SnapshotVersion } from "./api";

export function deleteBlockReason(refs: SnapshotRef[]): string {
  if (refs.length === 0) return "";
  return refs.length === 1
    ? t("Referenced by 1 object; switch or remove that reference first.")
    : t("Referenced by {count} objects; switch or remove those references first.", { count: refs.length });
}

export function extractConflictRefs(error: unknown): SnapshotRef[] {
  if (!(error instanceof ContractError) || error.code !== "conflict") return [];
  const details = error.value.details;
  if (!details || typeof details !== "object" || Array.isArray(details)) return [];
  const raw = (details as { refs?: unknown }).refs;
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === "object"))
    .map(entry => ({
      versionId: String(entry.versionId ?? ""),
      version: typeof entry.version === "number" ? entry.version : 0,
      ownerId: String(entry.ownerId ?? ""),
      workspaceId: String(entry.workspaceId ?? ""),
      ownerKind: String(entry.ownerKind ?? ""),
      ownerName: String(entry.ownerName ?? ""),
      bindingKind: String(entry.bindingKind ?? ""),
    }));
}

export function ArchiveSheet({
  api,
  open,
  name,
  version,
  refs,
  onClose,
  onDone,
  onOpenObject,
}: {
  api: LibraryApi;
  open: boolean;
  name: string;
  version: SnapshotVersion;
  refs: SnapshotRef[];
  onClose(): void;
  onDone(result: { itemDeleted: boolean }): void;
  onOpenObject?(objectId: string): void;
}) {
  const [error, setError] = useState<string | null>(null);
  const [conflictRefs, setConflictRefs] = useState<SnapshotRef[]>([]);
  const [busy, setBusy] = useState(false);

  const [review, setReview] = useState<DeleteImpact | null>(null);
  useEffect(() => {
    let live = true;
    setReview(null);
    setError(null);
    setConflictRefs([]);
    setBusy(false);
    if (open) void api.impact(version.versionId).then(
      value => { if (live) setReview(value); },
      reason => { if (live) setError(reason.message); },
    );
    return () => { live = false; };
  }, [api, open, version.versionId]);
  const activeRefs = conflictRefs.length > 0 ? conflictRefs : review?.refs ?? refs;
  const blocked = review?.blocked || conflictRefs.length ? deleteBlockReason(activeRefs) : "";

  const confirmDelete = () => {
    setBusy(true);
    setError(null);
    setConflictRefs([]);
    void api.deleteVersion(version.versionId, review?.confirmationToken).then(
      res => {
        setBusy(false);
        onDone({ itemDeleted: res.itemDeleted });
      },
      reason => {
        setBusy(false);
        const blocking = extractConflictRefs(reason);
        if (blocking.length > 0) setConflictRefs(blocking);
        setError(reason instanceof Error ? reason.message : String(reason));
      },
    );
  };

  return (
    <TxSheet
      open={open}
      onOpenChange={value => {
        if (!value) {
          setError(null);
          setConflictRefs([]);
          onClose();
        }
      }}
      title={t("Delete {name} v{version}", { name, version: version.version })}
      label={t("Delete version")}
      footer={
        <div className="lb-sheet-foot">
          {blocked && <span className="lb-block">{blocked}</span>}
          <span className="lb-sp" />
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          {blocked === "" && (
            <TxButton variant="primary" disabled={busy || !review || error !== null} onClick={confirmDelete}>
              {t("Delete v{version}", { version: version.version })}
            </TxButton>
          )}
        </div>
      }
    >
      <div className="lb-sheet-body">
        {!!review?.historical && !review.blocked && <div className="lb-block">
          {t("{count} reports will remain readable. Deletion prevents restoring or recalculating those runs.", {count: review.historical})}
        </div>}
        {activeRefs.length > 0 && (
          <>
            <h4>{t("Affected references ({count})", { count: activeRefs.length })}</h4>
            <div className="lb-ulist">
              {activeRefs.map(ref => (
                <div key={`${ref.ownerId}-${ref.bindingKind}`}>
                  <span className="lb-strong">{ref.ownerName || ref.ownerId}</span>
                  {onOpenObject && ["strategy", "signal", "allocation", "notebook"].includes(ref.ownerKind) && ref.ownerId && (
                    <TxButton
                      size="sm"
                      variant="quiet"
                      onClick={() => {
                        onClose();
                        onOpenObject(ref.ownerId);
                      }}
                    >
                      {t.c("action", "Open")}
                    </TxButton>
                  )}
                  <span className="lb-t3">
                    {ownerLabel(ref.ownerKind)} · {bindingLabel(ref.bindingKind)}
                  </span>
                </div>
              ))}
            </div>
          </>
        )}
        <div className="lb-kv2">
          <span>{t("Version")}</span>
          <span className="lb-num">{`v${version.version}`}</span>
          <span>{t("Published")}</span>
          <span>{mdy(version.createdAt)}</span>
          <span>{t("Rows")}</span>
          <span className="lb-num">{nf(version.rowCount, 0)}</span>
          <span>{t("References")}</span>
          <span>{activeRefs.length === 0 ? t("None") : String(activeRefs.length)}</span>
          <span>{t("Effect")}</span>
          <span>{t("Permanently removes this version's Parquet table and metadata. Cannot be undone.")}</span>
        </div>
        {error && (
          <div className="lb-block lb-sheet-error" role="alert">
            {error}
          </div>
        )}
      </div>
    </TxSheet>
  );
}
