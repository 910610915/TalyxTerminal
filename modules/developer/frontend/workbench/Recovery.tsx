import { t } from "../i18n";
import { useEffect, useState, useSyncExternalStore } from "react";
import { TxAlert, TxButton, TxDialog, TxEmpty, TxRow, TxSection } from "@talyx/sdk";
import { documents, type CheckpointConflict, type DocumentSnapshot } from "../documents/service";
import type { CompareRequest } from "../documents/Compare";
import { message } from "./errors";

const fileName = (name: string) => name.split(/[\\/]/).at(-1) ?? name;
/** Where an unsaved source belongs, told by its project and project-relative path rather than a machine path. */
function sourceLocation(item: DocumentSnapshot) {
  const { projectId, rootUri } = item.context;
  const project = projectId ? documents.projects.get(projectId) : undefined;
  if (project && rootUri && item.uri.toLowerCase().startsWith(rootUri.toLowerCase() + "/")) return `${project.name} · ${decodeURIComponent(item.uri.slice(rootUri.length + 1))}`;
  return project?.name ?? (item.source.kind === "file" ? t("Local file") : t("Module content"));
}

/** Unsaved edits the backend keeps, even after a restart, and saved workspace versions that differ from current input. */
export function Recovery({ compare, onOpened }: { compare(request: CompareRequest): void; onOpened(): void }) {
  useSyncExternalStore(documents.watch, documents.state, documents.state);
  const [items, setItems] = useState<DocumentSnapshot[]>([]), [error, setError] = useState<string | null>(null), [discard, setDiscard] = useState<DocumentSnapshot | null>(null), [working, setWorking] = useState(false);
  const refresh = async () => { try { setItems((await documents.unsaved()).documents); setError(null); } catch (reason) { setError(message(reason)); } };
  useEffect(() => { void refresh(); }, []);
  const run = async (work: () => Promise<unknown>) => { setWorking(true); setError(null); try { await work(); } catch (reason) { setError(message(reason)); } finally { setWorking(false); } };
  const compareSaved = (conflict: CheckpointConflict) => run(async () => {
    const saved = (await documents.readCheckpoint(conflict.checkpoint)).documents.find(item => item.sourceKey === conflict.sourceKey)!;
    compare({ documentId: conflict.documentId, name: t("{name} saved in workspace", { name: conflict.name }), content: saved.content });
  });
  const conflicts = documents.checkpointConflicts;
  return <>
    <div className="developer-sheet-body">
      <div className="developer-sheet-actions">
        <TxButton size="sm" onClick={() => void refresh()} disabled={working}>{t("Refresh")}</TxButton>
      </div>
      {error && !discard && <TxAlert title={t("Recovery needs attention")}>{error}</TxAlert>}
      {!items.length && !conflicts.length ? <TxEmpty title={t("Nothing to recover")} text={t("Unsaved edits stay here, even after a restart, until you save or discard them.")} /> : <div className="developer-recovery-list">
        {conflicts.length > 0 && <TxSection className="developer-recovery-review" title={t("Needs review")}>
          {conflicts.map(item => <TxRow key={item.sourceKey} title={item.name} detail={t("Saved workspace version differs")}>
            <TxButton size="sm" disabled={working} onClick={() => void compareSaved(item)}>{t("Compare")}</TxButton>
            <TxButton size="sm" disabled={working} onClick={() => void run(() => documents.useSaved(item))}>{t("Use saved version")}</TxButton>
            <TxButton size="sm" disabled={working} onClick={() => documents.keepCurrent(item)}>{t("Keep current")}</TxButton>
          </TxRow>)}
        </TxSection>}
        {items.length > 0 && <TxSection title={t("Unsaved changes")}>
          {items.map(item => <TxRow key={item.documentId} title={fileName(item.name)} detail={sourceLocation(item)}>
            <TxButton size="sm" disabled={working} onClick={() => void run(async () => { await documents.open(item.source); onOpened(); })}>{t("Open")}</TxButton>
            <TxButton size="sm" disabled={working} onClick={() => { setError(null); setDiscard(item); }}>{t("Discard…")}</TxButton>
          </TxRow>)}
        </TxSection>}
      </div>}
    </div>
    <TxDialog open={!!discard} onOpenChange={open => { if (!open && !working) setDiscard(null); }} title={t("Discard unsaved changes")} footer={<><TxButton disabled={working} onClick={() => setDiscard(null)}>{t("Cancel")}</TxButton><TxButton variant="primary" disabled={working} onClick={() => { const item = discard; if (item) void run(async () => { await documents.discard(item.documentId); setDiscard(null); await refresh(); }); }}>{t("Discard")}</TxButton></>}>
      <p>{discard && t("Discard the unsaved changes to {name}? The saved file is kept.", { name: fileName(discard.name) })}</p>
      {error && <TxAlert title={t("Changes were not discarded")}>{error}</TxAlert>}
    </TxDialog>
  </>;
}
