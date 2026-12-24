/* Allocation PoolSheet dialog: pure Market symbols, immutable strategy_returns snapshots, workspace strategies, and per-group fees. */
import { useEffect, useMemo, useState } from "react";
import { TxButton, TxDialog, TxIcon, TxIconButton, TxSkeleton, type ModuleContext } from "@talyx/sdk";
import { QuantSymbolSearch, UniverseEditor, useIndexMaterials, useResearchLists, withSymbol } from "../../DataSettings";
import { t } from "../../i18n";
import { monthsBack, symbolEntryId, universeText, type Api, type DataSettings } from "../../objects";
import type { Draft } from "../../shared/draft";
import { PropertyInput } from "../../shared/PropertyField";
import { NumberBox } from "../../shared/SettingRows";
import { TxParamRow } from "../../ui";
import {
  groupDisplay,
  type BudgetRow,
  type CostRow,
  type PoolRow,
  type StrategyLibraryCandidate,
  type WorkspaceStrategyCandidate,
} from "../api";
import {
  buildPoolRows,
  defaultGroupBps,
  normalizeGroupCosts,
  parseOptionalNumber,
  poolImpact,
  withStrategySnapshot,
  withWorkspaceStrategy,
} from "./allocationHelpers";

export type PoolProps = {
  ctx: ModuleContext;
  api: Api;
  draft: Draft;
  objectId: string;
  data: DataSettings;
  values: Record<string, unknown>;
  pool: PoolRow[];
  costs: CostRow[];
  snapshots: StrategyLibraryCandidate[] | null;
  workspaceStrategies?: WorkspaceStrategyCandidate[] | null;
  onClose(): void;
  onLoadSnapshots(): void;
  onLoadWorkspaceStrategies?(): void;
  onApply(data: DataSettings, pool: PoolRow[], costs: CostRow[], extra: Record<string, unknown>, code?: string): Promise<void>;
};

export function PoolSheet({ open, ...props }: PoolProps & { open: boolean }) {
  return open ? <EditPool {...props} /> : null;
}

/** All edits, including membership and associated fees, are staged until Apply. */
function EditPool({
  ctx,
  api,
  draft,
  objectId,
  data,
  values,
  pool: initial,
  costs: initialCosts,
  snapshots,
  workspaceStrategies = null,
  onClose,
  onLoadSnapshots,
  onLoadWorkspaceStrategies,
  onApply,
}: PoolProps) {
  const [selection, setSelection] = useState(data);
  const [code, setCode] = useState<string | undefined>();
  const [pool, onPoolChange] = useState(initial);
  const [costs, onCostsChange] = useState(initialCosts);
  const dynamic = !!(selection.universe || selection.list || selection.listId || selection.index);
  const [editingSource, setEditingSource] = useState(false);
  const [addingSymbol, setAddingSymbol] = useState(!dynamic && initial.length === 0);
  const [addingStrategy, setAddingStrategy] = useState(false);
  const [addingWorkspaceStrategy, setAddingWorkspaceStrategy] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const { items: lists, error: listsError } = useResearchLists(ctx, api);
  const indexes = useIndexMaterials(ctx);
  const impact = poolImpact(initial, pool, values);
  const [shares, setShares] = useState<Record<string, string>>({});
  const effectiveCosts = useMemo(
    () => (dynamic && pool.length === 0 ? (costs.length ? costs : [{ group: "Stocks", bps: defaultGroupBps("Stocks") }]) : normalizeGroupCosts(pool, costs)),
    [dynamic, pool, costs],
  );
  const active = effectiveCosts.map(row => row.group);
  const budget = (values.budget as BudgetRow[] | undefined) ?? [];
  const nextBudget = active.map(group => ({ group, share: shares[group] ?? budget.find(row => row.group === group)?.share ?? "" }));
  const total = nextBudget.reduce((sum, row) => sum + Number(row.share), 0);
  const badBudgetShare = nextBudget.some(row => {
    const raw = String(row.share ?? "").trim();
    if (!raw) return true;
    const n = Number(raw);
    return !Number.isFinite(n) || n < 0;
  });
  const invalidBudget = impact.changedBudget && nextBudget.length > 0 &&
    (badBudgetShare || !Number.isFinite(total) || Math.abs(total - 100) > 1e-6);

  useEffect(() => {
    if (addingStrategy && snapshots === null) onLoadSnapshots();
  }, [addingStrategy, snapshots, onLoadSnapshots]);
  useEffect(() => {
    if ((addingWorkspaceStrategy || pool.some(r => Boolean(r.strategyObjectId))) && workspaceStrategies === null) {
      onLoadWorkspaceStrategies?.();
    }
  }, [addingWorkspaceStrategy, pool, workspaceStrategies, onLoadWorkspaceStrategies]);

  const updateSelection = (next: DataSettings, nextCode?: string) => {
    const keep = new Set((next.symbols ?? []).map(symbolEntryId));
    setSelection({ ...next, timeframe: "1d" });
    setCode(nextCode);
    onPoolChange(buildPoolRows(next, pool.filter(r => Boolean(r.versionId || r.strategyObjectId) || (Boolean(r.instrumentId) && keep.has(r.instrumentId!)))));
    setEditingSource(false);
  };
  const onRemoveSymbol = (id: string) => {
    updateSelection({ ...selection, symbols: selection.symbols?.filter(item => symbolEntryId(item) !== id) });
  };
  const apply = async () => {
    if (busy || invalidBudget) return;
    const extra: Record<string, unknown> = {};
    if (impact.removed.length && Array.isArray(values.group_limits)) extra.group_limits = impact.limits;
    if (impact.changedBudget) extra.budget = nextBudget.map(row => ({ group: row.group, share: Number(row.share) }));
    setBusy(true);
    try {
      const next: DataSettings = { ...selection, timeframe: "1d", since: selection.since ?? monthsBack(24), until: selection.until ?? "latest" };
      await onApply(next, pool, effectiveCosts, extra, code);
      onClose();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally { setBusy(false); }
  };

  if (editingSource) {
    return (
      <UniverseEditor
        ctx={ctx}
        api={api}
        kind="allocation"
        draft={draft}
        objectId={objectId}
        data={selection}
        lists={lists}
        indexes={indexes}
        busy={busy}
        multiple
        error={listsError}
        onClose={() => setEditingSource(false)}
        onApply={updateSelection}
      />
    );
  }

  const marketRows = pool.filter(r => !r.versionId && !r.strategyObjectId);
  const strategyRows = pool.filter(r => Boolean(r.versionId || r.strategyObjectId));
  const usedVersionIds = new Set(strategyRows.map(r => r.versionId).filter(Boolean));
  const usedStrategyIds = new Set(strategyRows.map(r => r.strategyObjectId).filter(Boolean));
  const availableSnapshots = (snapshots ?? []).filter(s => !usedVersionIds.has(s.versionId));
  const availableWorkspaceStrategies = (workspaceStrategies ?? []).filter(s => !usedStrategyIds.has(s.objectId));
  const wsById = new Map((workspaceStrategies ?? []).map(s => [s.objectId, s]));

  const rowIdentity = (row: PoolRow) => row.versionId ?? row.strategyObjectId ?? row.instrumentId ?? row.ticker;
  const updateRow = (target: PoolRow, patch: Partial<PoolRow>) => {
    const id = rowIdentity(target);
    onPoolChange(pool.map(row => (rowIdentity(row) === id ? { ...row, ...patch } : row)));
  };

  const setGroupCost = (group: string, bps: number) => {
    const next = effectiveCosts.map(c => (c.group === group ? { group, bps } : c));
    onCostsChange(next);
  };

  return (
    <TxDialog
      open
      onOpenChange={next => { if (!next && !busy) onClose(); }}
      title={t("Asset & strategy pool")}
      size="standard"
      footer={
        <>
          <TxButton size="sm" disabled={busy} onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton
            size="sm"
            variant="primary"
            disabled={invalidBudget || pool.some(row => !row.group.trim())}
            loading={busy}
            onClick={() => void apply()}
          >
            {t("Apply")}
          </TxButton>
        </>
      }
    >
      <div className="al-poolsheet">
        <div className="qx-data-symbols">
          {!dynamic && (
            <TxButton size="sm" aria-pressed={addingSymbol} onClick={() => { setAddingStrategy(false); setAddingWorkspaceStrategy(false); setAddingSymbol(v => !v); }}>
              <TxIcon name="plus" />
              <span>{t("Symbols")}</span>
            </TxButton>
          )}
          <TxButton size="sm" aria-pressed={addingStrategy} onClick={() => { setAddingSymbol(false); setAddingWorkspaceStrategy(false); setAddingStrategy(v => !v); }}>
            <TxIcon name="bookmark" />
            <span>{t("Add strategy snapshot")}</span>
          </TxButton>
          {onLoadWorkspaceStrategies && (
            <TxButton size="sm" aria-pressed={addingWorkspaceStrategy} onClick={() => { setAddingSymbol(false); setAddingStrategy(false); setAddingWorkspaceStrategy(v => !v); }}>
              <TxIcon name="bolt" />
              <span>{t("Add workspace strategy")}</span>
            </TxButton>
          )}
          <TxButton size="sm" variant="quiet" onClick={() => { setAddingSymbol(false); setAddingStrategy(false); setAddingWorkspaceStrategy(false); setEditingSource(true); }}>
            {t("Universe")}<TxIcon name="chevron" />
          </TxButton>
        </div>
        {error && <span className="qx-error" role="alert">{error}</span>}
        {dynamic && <div>{t("Universe")} · {universeText(selection, lists, indexes.items)}</div>}
        {addingSymbol && !dynamic && (
          <div className="qd-pool-search">
            <QuantSymbolSearch
              ctx={ctx}
              kind="allocation"
              selected={new Set((selection.symbols ?? []).map(symbolEntryId))}
              onSelected={inst => {
                if (marketRows.some(row => row.instrumentId === inst.instrumentId)) onRemoveSymbol(inst.instrumentId);
                else updateSelection(withSymbol(selection, inst));
              }}
              onClosed={() => setAddingSymbol(false)}
            />
          </div>
        )}
        {impact.removed.length > 0 && (
          <p className="fx-attn">
            {t("Removing these groups also removes their fees and limits: {groups}", { groups: impact.removed.map(groupDisplay).join(", ") })}
          </p>
        )}
        {impact.changedBudget && nextBudget.map(row => {
          const parsed = parseOptionalNumber(row.share);
          const rowErr = parsed.empty || !parsed.ok || parsed.value < 0 ? t("Must be 0% or more") : undefined;
          return (
            <TxParamRow key={row.group} label={groupDisplay(row.group)}>
              <PropertyInput
                numeric
                aria-label={groupDisplay(row.group)}
                aria-invalid={Boolean(rowErr) || undefined}
                problem={rowErr}
                value={row.share}
                suffix="%"
                onChange={event => setShares({ ...shares, [row.group]: event.target.value })}
              />
            </TxParamRow>
          );
        })}
        {invalidBudget && (
          <span className="qx-error" role="alert">
            {Number.isFinite(total)
              ? t("Risk budget shares sum to {sum}%, must be 100%", { sum: Number(total.toFixed(2)) })
              : t("Enter a non-negative percentage for each group (must sum to 100%)")}
          </span>
        )}

        {addingStrategy && (
          <div className="al-pool-picker" role="region" aria-label={t("Published strategy snapshots")}>
            <div className="al-picker-title">{t("Published strategy return snapshots")}</div>
            {snapshots === null ? (
              <TxSkeleton width="60%" />
            ) : availableSnapshots.length === 0 ? (
              <p className="fx-empty">
                {snapshots.length > 0
                  ? t("All published strategy snapshots are already in this pool.")
                  : t("No strategy return snapshots in Library yet. Publish a strategy run or import daily returns first.")}
              </p>
            ) : (
              <div className="al-snap-list">
                {availableSnapshots.map(snap => (
                  <TxButton
                    key={snap.versionId}
                    size="sm"
                    variant="row"
                    className="al-snap-row"
                    onClick={() => {
                      const nextPool = withStrategySnapshot(pool, snap);
                      onPoolChange(nextPool);
                      setAddingStrategy(false);
                    }}
                  >
                    <span>{snap.name}</span>
                    <span className="fx-num fx-t3">{`v${snap.version} · ${snap.currency} · ${snap.calendarId}${snap.netOfCost ? ` · ${t("net")}` : ""}`}</span>
                  </TxButton>
                ))}
              </div>
            )}
          </div>
        )}

        {addingWorkspaceStrategy && (
          <div className="al-pool-picker" role="region" aria-label={t("Workspace strategies")}>
            <div className="al-picker-title">{t("Workspace strategies (uses latest completed run)")}</div>
            {workspaceStrategies === null ? (
              <TxSkeleton width="60%" />
            ) : availableWorkspaceStrategies.length === 0 ? (
              <p className="fx-empty">
                {workspaceStrategies.length > 0
                  ? t("All workspace strategies are already in this pool.")
                  : t("No strategies in this workspace yet.")}
              </p>
            ) : (
              <div className="al-snap-list">
                {availableWorkspaceStrategies.map(ws => (
                  <TxButton
                    key={ws.objectId}
                    size="sm"
                    variant="row"
                    className="al-snap-row"
                    onClick={() => {
                      onPoolChange(withWorkspaceStrategy(pool, ws));
                      setAddingWorkspaceStrategy(false);
                    }}
                  >
                    <span>{ws.name}</span>
                    <span className="fx-num fx-t3">
                      {ws.runNumber != null && ws.runState === "completed"
                        ? t("Run #{number}", { number: ws.runNumber })
                        : t("No completed run")}
                    </span>
                  </TxButton>
                ))}
              </div>
            )}
          </div>
        )}

        {pool.length === 0 ? (
          !dynamic && <p className="fx-empty">{t("Pool is empty. Add Market symbols, published strategy snapshots, or workspace strategies.")}</p>
        ) : (
          <div className="fx-rtable">
            <table className="fx-g al-pool-table" aria-label={t("Pool items")}>
              <thead>
                <tr>
                  <th className="l">{t("Item")}</th>
                  <th className="l">{t("Group")}</th>
                  <th className="l">{t("Source / Calendar")}</th>
                  <th className="l">{t("Currency")}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {marketRows.map(row => (
                  <tr key={row.instrumentId ?? row.ticker}>
                    <td className="l fx-num" title={row.name}>{row.ticker}</td>
                    <td className="l">
                      <PropertyInput
                        aria-label={t("Group of {ticker}", { ticker: row.ticker })}
                        value={row.group}
                        onChange={event => updateRow(row, { group: event.target.value })}
                      />
                    </td>
                    <td className="l fx-t3">{t("Market")}</td>
                    <td className="l fx-t3">{row.currency || "—"}</td>
                    <td>
                      <TxIconButton
                        size="sm"
                        icon="close"
                        label={t("Remove {ticker}", { ticker: row.ticker })}
                        onClick={() => { if (row.instrumentId) onRemoveSymbol(row.instrumentId); }}
                      />
                    </td>
                  </tr>
                ))}
                {strategyRows.map(row => {
                  const ws = row.strategyObjectId ? wsById.get(row.strategyObjectId) : undefined;
                  const runNum = ws?.runNumber ?? row.resolvedRunNumber;
                  const wsStatus = row.strategyObjectId
                    ? (ws?.runState === "completed" && runNum != null
                      ? t("Workspace · #{number} (unpublished)", { number: runNum })
                      : row.resolvedRunId
                        ? t("Workspace · resolved (unpublished)")
                        : t("Workspace · no completed run"))
                    : `${row.calendarId || "—"} · ${row.netOfCost == null ? "—" : row.netOfCost ? t("net of cost") : t("before costs")}`;
                  return (
                    <tr key={row.versionId ?? row.strategyObjectId ?? row.ticker}>
                      <td className="l" title={row.versionId ?? row.strategyObjectId}>{row.name ?? row.ticker}{row.version ? ` v${row.version}` : ""}</td>
                      <td className="l">
                        <PropertyInput
                          aria-label={t("Group of {ticker}", { ticker: row.ticker })}
                          value={row.group}
                          onChange={event => updateRow(row, { group: event.target.value })}
                        />
                      </td>
                      <td className="l fx-t3">{wsStatus}</td>
                      <td className="l fx-t3">{row.currency || ws?.currency || "—"}</td>
                      <td>
                        <TxIconButton
                          size="sm"
                          icon="close"
                          label={t("Remove {ticker}", { ticker: row.ticker })}
                          onClick={() => onPoolChange(pool.filter(r => rowIdentity(r) !== rowIdentity(row)))}
                        />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}

        {effectiveCosts.length > 0 && (
          <div className="al-pool-costs">
            <div className="al-picker-title">{t("Trading fee by group (bps one-way)")}</div>
            <div className="fx-rtable">
              <table className="fx-g">
                <thead>
                  <tr>
                    <th className="l">{t("Group")}</th>
                    <th>{t("Fee (bps)")}</th>
                  </tr>
                </thead>
                <tbody>
                  {effectiveCosts.map(c => (
                    <tr key={c.group}>
                      <td className="l">{groupDisplay(c.group)}</td>
                      <td>
                        <NumberBox
                          label={t("Fee for {group}", { group: c.group })}
                          value={c.bps}
                          unit={t("bps")}
                          min={0}
                          max={500}
                          onValue={v => { if (v !== null) setGroupCost(c.group, v); }}
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </TxDialog>
  );
}
