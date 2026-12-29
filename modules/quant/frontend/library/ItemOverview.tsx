/* Snapshot Overview tab: frozen metadata, consumers (refs) with one-click Switch to latest, and frozen report summary. */
import { t } from "../i18n";
import { TxButton, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { bindingLabel, mdy, nf, ownerLabel } from "./format";
import type { ItemDetail, SnapshotRef, SnapshotVersion } from "./api";
import { KIND_LABEL } from "./LibraryTable";

export function sourceKindLabel(sourceKind: string): string {
  if (sourceKind === "import") return t("Imported file");
  if (sourceKind === "rerun") return t("Manual rerun");
  return t("Research run");
}

export function RefsBlock({
  detail,
  workspaceId,
  switchingId,
  onSwitchOne,
  onSwitchAll,
  onOpenObject,
}: {
  detail: ItemDetail;
  workspaceId: string | null;
  switchingId: string | null;
  onSwitchOne(ref: SnapshotRef, toVersionId: string): void;
  onSwitchAll(fromVersionId: string, toVersionId: string): void;
  onOpenObject(objectId: string): void;
}) {
  const latest = detail.versions[0] ?? null;
  if (detail.refs.length === 0) {
    return (
      <section className="lb-sec">
        <div className="lb-sub">
          <b>{t("Consumers")}</b>
          <span>{t("No objects reference this snapshot")}</span>
        </div>
      </section>
    );
  }

  const switchableByVersion = new Map<string, SnapshotRef[]>();
  if (latest) {
    for (const ref of detail.refs) {
      if (["signal", "allocation", "strategy"].includes(ref.ownerKind) && ref.versionId !== latest.versionId && ref.workspaceId === workspaceId) {
        const list = switchableByVersion.get(ref.versionId) ?? [];
        list.push(ref);
        switchableByVersion.set(ref.versionId, list);
      }
    }
  }

  return (
    <section className="lb-sec">
      <div className="lb-sub lb-wrap">
        <b>{t("Consumers")}</b>
        <span className="lb-num">{detail.refs.length}</span>
        <span className="lb-sp" />
        {latest && [...switchableByVersion.entries()].map(([fromVid, list]) => {
          const fromVer = list[0]?.version;
          const busy = switchingId === `all:${fromVid}`;
          return (
            <TxButton
              key={fromVid}
              size="sm"
              variant="primary"
              disabled={switchingId !== null}
              loading={busy}
              onClick={() => onSwitchAll(fromVid, latest.versionId)}
            >
              {t("Switch {count} from v{from} to v{to}", { count: list.length, from: fromVer ?? "", to: latest.version })}
            </TxButton>
          );
        })}
      </div>
      <div className="lb-panel">
        <TxTable className="lb-table">
          <thead>
            <tr>
              <TxTh>{t("Object")}</TxTh>
              <TxTh>{t("Kind")}</TxTh>
              <TxTh>{t("Binding")}</TxTh>
              <TxTh align="right">{t("Version")}</TxTh>
              <TxTh align="right">{t("Actions")}</TxTh>
            </tr>
          </thead>
          <tbody>
            {detail.refs.map(ref => {
              const inThisWorkspace = workspaceId === ref.workspaceId;
              const editable = ["signal", "allocation", "strategy"].includes(ref.ownerKind);
              const canSwitch = editable && latest !== null && ref.versionId !== latest.versionId && inThisWorkspace;
              const busy = switchingId === `${ref.versionId}:${ref.ownerId}`;
              return (
                <tr key={`${ref.versionId}-${ref.ownerId}-${ref.bindingKind}`}>
                  <TxTd className="lb-name">{ref.ownerName || ref.ownerId}</TxTd>
                  <TxTd className="lb-kind">{ownerLabel(ref.ownerKind)}</TxTd>
                  <TxTd className="lb-t3">{bindingLabel(ref.bindingKind)}</TxTd>
                  <TxTd align="right" className="lb-num lb-t2">
                    {`v${ref.version}`}
                    {!inThisWorkspace ? ` · ${t("Other workspace")}` : ""}
                  </TxTd>
                  <TxTd align="right">
                    <span className="lb-acts lb-acts-end">
                      {canSwitch && latest && (
                        <TxButton
                          size="sm"
                          variant="primary"
                          disabled={switchingId !== null}
                          loading={busy}
                          onClick={() => onSwitchOne(ref, latest.versionId)}
                        >
                          {t("Switch to v{version}", { version: latest.version })}
                        </TxButton>
                      )}
                      {inThisWorkspace && (editable || ref.ownerKind === "notebook") && (
                        <TxButton size="sm" variant="quiet" onClick={() => onOpenObject(ref.ownerId)}>
                          {t.c("action", "Open")}
                        </TxButton>
                      )}
                    </span>
                  </TxTd>
                </tr>
              );
            })}
          </tbody>
        </TxTable>
      </div>
    </section>
  );
}

export function ItemOverview({
  detail,
  version,
  workspaceId,
  switchingId,
  onSwitchOne,
  onSwitchAll,
  onOpenObject,
  onOpenRun,
  onOpenCode,
}: {
  detail: ItemDetail;
  version: SnapshotVersion;
  workspaceId: string | null;
  switchingId: string | null;
  onSwitchOne(ref: SnapshotRef, toVersionId: string): void;
  onSwitchAll(fromVersionId: string, toVersionId: string): void;
  onOpenObject(objectId: string): void;
  onOpenRun(runId: string, cell?: number): void;
  onOpenCode(): void;
}) {
  const note = typeof version.meta.note === "string" && version.meta.note.trim() ? version.meta.note.trim() : null;
  const importMeta =
    version.meta.import && typeof version.meta.import === "object"
      ? (version.meta.import as Record<string, unknown>)
      : null;

  return (
    <div className="lb-pad">
      <section className="lb-sec">
        <div className="lb-sub">
          <b>{t("Frozen metadata")}</b>
          <span className="lb-num">{`v${version.version}`}</span>
          {version.legacyCalc && (
            <span
              className="lb-t3"
              title={t("Produced by an earlier calculation engine; recompute to refresh.")}
            >
              {t("Legacy")}
            </span>
          )}
          <span className="lb-sp" />
          <TxButton size="sm" variant="quiet" onClick={onOpenCode}>
            {t("Inspect frozen source & report")}
          </TxButton>
        </div>
        <div className="lb-panel lb-meta-panel">
          <dl className="lb-kvgrid">
            <dt>{t("Kind")}</dt>
            <dd>{KIND_LABEL[detail.item.kind]}</dd>
            <dt>{t("Source")}</dt>
            <dd>{sourceKindLabel(version.sourceKind)}</dd>
            <dt>{t("Published")}</dt>
            <dd>{mdy(version.createdAt)}</dd>
            <dt>{t("Rows")}</dt>
            <dd className="lb-num">{nf(version.rowCount, 0)}</dd>
            {version.freezeId && (
              <>
                <dt>{t("Freeze ID")}</dt>
                <dd className="lb-num" title={version.freezeId}>{version.freezeId.slice(0, 12)}</dd>
              </>
            )}
            {version.start && version.end && <>
              <dt>{t("Coverage")}</dt><dd>{version.start} – {version.end}</dd>
            </>}
            {version.baseVersionId && <>
              <dt>{t("Based on")}</dt><dd>{detail.versions.find(v => v.versionId === version.baseVersionId)
                ? `v${detail.versions.find(v => v.versionId === version.baseVersionId)!.version}` : version.baseVersionId}</dd>
            </>}
            {version.rerunReason && <><dt>{t("Update")}</dt><dd>{version.rerunReason}</dd></>}
            {!version.runAvailable && version.runId && <><dt>{t("Source run")}</dt><dd title={version.runId}>{version.runLabel ?? t("Source unavailable")}</dd></>}
            {version.runAvailable && version.runId && (
              <>
                <dt>{t("Source run")}</dt>
                <dd>
                  <TxButton
                    size="sm"
                    variant="quiet"
                    className="lb-kv-link"
                    onClick={() => onOpenRun(version.runId!, typeof version.meta.cell === "number" ? version.meta.cell : undefined)}
                  >
                    {version.runLabel ?? t("Source run")}
                  </TxButton>
                </dd>
              </>
            )}
            {version.currency && (
              <>
                <dt>{t("Currency")}</dt>
                <dd className="lb-num">{version.currency}</dd>
              </>
            )}
            {version.calendarId && (
              <>
                <dt>{t("Calendar")}</dt>
                <dd className="lb-num">{version.calendarId}</dd>
              </>
            )}
            {version.netOfCost !== null && (
              <>
                <dt>{t("Return basis")}</dt>
                <dd>{version.netOfCost ? t("Net of cost") : t("Gross")}</dd>
              </>
            )}
            {importMeta && typeof importMeta.filename === "string" && (
              <>
                <dt>{t("Imported file")}</dt>
                <dd className="lb-num">{importMeta.filename}</dd>
              </>
            )}
            {importMeta && typeof importMeta.timingRule === "string" && (
              <>
                <dt>{t("Timing rule")}</dt>
                <dd className="lb-num">{importMeta.timingRule}</dd>
              </>
            )}
            {importMeta && Array.isArray(importMeta.skippedUnmatched) && importMeta.skippedUnmatched.length > 0 && (
              <>
                <dt>{t("Skipped symbols")}</dt>
                <dd className="lb-num">{importMeta.skippedUnmatched.length}</dd>
              </>
            )}
            {note && (
              <>
                <dt>{t("Note")}</dt>
                <dd>{note}</dd>
              </>
            )}
          </dl>
        </div>
      </section>

      <RefsBlock
        detail={detail}
        workspaceId={workspaceId}
        switchingId={switchingId}
        onSwitchOne={onSwitchOne}
        onSwitchAll={onSwitchAll}
        onOpenObject={onOpenObject}
      />
    </div>
  );
}
