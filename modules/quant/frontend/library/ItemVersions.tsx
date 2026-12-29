/* Immutable Versions tab: lists every snapshot version (v1, v2, ...), compares two versions, and manages refs/deletions. */
import { t } from "../i18n";
import { useEffect, useState } from "react";
import { TxButton, TxFailure, TxSelect, TxSkeleton, TxTable, TxTd, TxTh } from "@talyx/sdk";
import { mdy, nf, sgn } from "./format";
import type { ItemDetail, LibraryApi, SnapshotCompare, SnapshotRef, SnapshotVersion } from "./api";
import { RefsBlock, sourceKindLabel } from "./ItemOverview";

export function ItemVersions({
  api,
  detail,
  current,
  workspaceId,
  switchingId,
  onSelect,
  onSwitchOne,
  onSwitchAll,
  onDeleteVersion,
  onOpenObject,
  onOpenCode,
}: {
  api: LibraryApi;
  detail: ItemDetail;
  current: SnapshotVersion;
  workspaceId: string | null;
  switchingId: string | null;
  onSelect(versionId: string): void;
  onSwitchOne(ref: SnapshotRef, toVersionId: string): void;
  onSwitchAll(fromVersionId: string, toVersionId: string): void;
  onDeleteVersion(version: SnapshotVersion): void;
  onOpenObject(objectId: string): void;
  onOpenCode(): void;
}) {
  const others = detail.versions.filter(v => v.versionId !== current.versionId);
  const [otherId, setOtherId] = useState<string>(others[0]?.versionId ?? "");
  const partner = others.find(v => v.versionId === otherId) ?? others[0] ?? null;
  const [compare, setCompare] = useState<SnapshotCompare | string | null>(null);

  useEffect(() => {
    setCompare(null);
    if (!partner) return;
    let live = true;
    void api.item(detail.item.itemId, { versionId: current.versionId, compareTo: partner.versionId }).then(
      res => {
        if (live) setCompare(res.compare);
      },
      reason => {
        if (live) setCompare(reason instanceof Error ? reason.message : String(reason));
      },
    );
    return () => {
      live = false;
    };
  }, [api, detail.item.itemId, current.versionId, partner?.versionId]);

  const refCounts = new Map<string, number>();
  for (const ref of detail.refs) {
    refCounts.set(ref.versionId, (refCounts.get(ref.versionId) ?? 0) + 1);
  }

  return (
    <div className="lb-pad lb-vtab">
      <div className="lb-panel lb-vscroll">
        <TxTable className="lb-table lb-vtable">
          <thead>
            <tr>
              <TxTh>{t("Ver.")}</TxTh>
              <TxTh>{t("Published")}</TxTh>
              <TxTh>{t("Source")}</TxTh>
              <TxTh align="right">{t("Rows")}</TxTh>
              <TxTh>{t("Freeze ID")}</TxTh>
              <TxTh align="right">{t("Refs")}</TxTh>
              <TxTh align="right">{t("Actions")}</TxTh>
            </tr>
          </thead>
          <tbody>
            {detail.versions.map(ver => {
              const count = refCounts.get(ver.versionId) ?? 0;
              return (
                <tr
                  key={ver.versionId}
                  className="lb-click"
                  data-selected={ver.versionId === current.versionId}
                  onClick={() => onSelect(ver.versionId)}
                >
                  <TxTd className="lb-num lb-strong">
                    {`v${ver.version}`}
                    {ver.legacyCalc && (
                      <span
                        className="lb-t3 lb-legacy-note"
                        title={t("Produced by an earlier calculation engine; recompute to refresh.")}
                      >
                        {t("Legacy")}
                      </span>
                    )}
                  </TxTd>
                  <TxTd className="lb-t2">{mdy(ver.createdAt)}</TxTd>
                  <TxTd className="lb-t3">{sourceKindLabel(ver.sourceKind)}</TxTd>
                  <TxTd align="right" className="lb-num">
                    {nf(ver.rowCount, 0)}
                  </TxTd>
                  <TxTd className="lb-num lb-t3">{ver.freezeId ?? "—"}</TxTd>
                  <TxTd align="right" className="lb-num">
                    {count > 0 ? count : <span className="lb-t4">0</span>}
                  </TxTd>
                  <TxTd align="right" onClick={e => e.stopPropagation()}>
                    <TxButton
                      size="sm"
                      variant="quiet"
                      onClick={() => onDeleteVersion(ver)}
                    >
                      {t("Delete")}
                    </TxButton>
                  </TxTd>
                </tr>
              );
            })}
          </tbody>
        </TxTable>
      </div>

      {partner && (
        <section className="lb-sec">
          <div className="lb-sub lb-wrap">
            <b>{t("Compare v{version} with", { version: current.version })}</b>
            <TxSelect
              aria-label={t("Compare version")}
              value={partner.versionId}
              onChange={e => setOtherId(e.target.value)}
            >
              {others.map(ver => (
                <option key={ver.versionId} value={ver.versionId}>
                  {`v${ver.version} · ${mdy(ver.createdAt)}`}
                </option>
              ))}
            </TxSelect>
            <span className="lb-sp" />
            <TxButton size="sm" variant="quiet" onClick={onOpenCode}>
              {t("Inspect frozen source & report")}
            </TxButton>
          </div>
          {typeof compare === "string" ? (
            <TxFailure title={t("The comparison could not be read")} message={compare} />
          ) : compare === null ? (
            <div className="lb-pad-s">
              <TxSkeleton width="40%" />
            </div>
          ) : (
            <div className="lb-panel lb-meta-panel">
              <dl className="lb-kvgrid">
                <dt>{t("Row count delta")}</dt>
                <dd className="lb-num">
                  {compare.rowCountDelta === 0 ? "0" : sgn(compare.rowCountDelta, 0)}
                </dd>
                <dt>{t("Shared data freeze")}</dt>
                <dd>{compare.sameFreeze ? t("Same freeze") : t("Different freeze")}</dd>
                <dt>{`v${current.version} ${t("rows")}`}</dt>
                <dd className="lb-num">{nf(current.rowCount, 0)}</dd>
                <dt>{`v${partner.version} ${t("rows")}`}</dt>
                <dd className="lb-num">{nf(partner.rowCount, 0)}</dd>
              </dl>
            </div>
          )}
        </section>
      )}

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
