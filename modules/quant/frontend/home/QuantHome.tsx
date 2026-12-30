/* TALYX Quant Home — wired to real Quant backend (`GET /home` + `read_resources(part="presets")`).
   4 equal-rank vector cover cards (Signal / Allocation / Strategy / Notebook) and Recently changed table.
   Plain-text status & metadata hierarchy — zero bordered status pills, zero Attention/Queue/Checks columns. */
import { useEffect, useMemo, useRef, useState } from "react";
import {
  TxButton, TxIcon, TxSearch, TxSegmented, TxTable, TxTd, TxTh, type ModuleContext,
} from "@talyx/sdk";
import { t } from "../i18n";
import { route } from "../types";
import { PEER_KINDS, normalizeObjectSummary, useEvent, useThrottled, type Kind, type LegacyArchiveInfo, type ObjectRow, type Preset, type ResearchKind } from "../objects";
import { nf, pc, sgn, toneClassFor, when } from "../shared/format";
import { HomeCoverArt } from "./HomeCovers";
import "./home.css";

export interface HomeResponse {
  scope: "workspace" | "all";
  workspaceId: string;
  counts: Record<string, number>;
  totalObjects: number;
  libraryCount: number;
  recent: Record<string, unknown>[];
  legacyArchive?: LegacyArchiveInfo;
}

export interface QuantHomeProps {
  ctx: ModuleContext;
  all: boolean;
  onAll: (value: boolean) => void;
  presets: Preset[];
  archiveNotice?: LegacyArchiveInfo | null;
  onDismissArchiveNotice?: () => void;
  onOpen: (id: string, runId?: string) => void;
  onCreate: (kind: Kind, preset?: string) => void;
  onOpenObjects: () => void;
  onOpenLibrary: (itemId?: string) => void;
  onOpenPackages: () => void;
}

const KIND_COPY: Record<ResearchKind, {label: string; blankLabel: string}> = {
  signal: {label: t("Signal"), blankLabel: t("New signal")},
  allocation: {label: t("Allocation"), blankLabel: t("New allocation")},
  strategy: {label: t("Strategy"), blankLabel: t("New strategy")},
  notebook: {label: t("Notebook"), blankLabel: t("Blank notebook")},
};

export interface MetricDisplay {
  label: string;
  value: string;
  tone?: "tx-up" | "tx-down";
}

/** Extract the single primary neutral headline metric for a Quant object row. */
export function primaryMetricOf(row: ObjectRow): MetricDisplay {
  const nums = row.keyNumbers ?? (row.representativeRun?.numbers as Record<string, unknown> | undefined) ?? null;
  if (row.kind === "signal" || row.kind === "factor" || row.kind === "model") {
    const ic = typeof nums?.rankIc === "number" ? nums.rankIc : typeof nums?.ic === "number" ? nums.ic : null;
    if (ic !== null) {
      const value = sgn(ic, 4);
      const tone = toneClassFor(ic, value);
      return tone ? {label: t("Rank IC"), value, tone} : {label: t("Rank IC"), value};
    }
    const spread = typeof nums?.longShortNet === "number"
      ? nums.longShortNet
      : typeof nums?.longShort === "number"
        ? nums.longShort
        : null;
    if (spread !== null) {
      const value = pc(spread);
      const tone = toneClassFor(spread, value);
      return tone ? {label: t("Long–Short"), value, tone} : {label: t("Long–Short"), value};
    }
  }
  if (row.kind === "strategy" || row.kind === "allocation") {
    const sharpe = typeof nums?.sharpe === "number" ? nums.sharpe : typeof nums?.dailySharpe === "number" ? nums.dailySharpe : null;
    if (sharpe !== null) {
      const value = nf(sharpe, 2);
      const tone = toneClassFor(sharpe, value);
      return tone ? {label: t("Sharpe"), value, tone} : {label: t("Sharpe"), value};
    }
    const total = typeof nums?.totalReturn === "number" ? nums.totalReturn : typeof nums?.cagr === "number" ? nums.cagr : null;
    if (total !== null) {
      const value = pc(total, 1);
      const tone = toneClassFor(total, value);
      return tone ? {label: t("Return"), value, tone} : {label: t("Return"), value};
    }
  }
  if (row.kind === "notebook") {
    if (typeof row.cells === "number") return {label: t("Cells"), value: String(row.cells)};
  }
  const latestState = row.lastRun?.state;
  if (latestState === "failed") return {label: "", value: t("Failed")};
  if (latestState === "running" || latestState === "preparing") return {label: "", value: t("Running")};
  return {label: "", value: "—"};
}

export function QuantHome({
  ctx,
  all,
  onAll,
  presets,
  archiveNotice,
  onDismissArchiveNotice,
  onOpen,
  onCreate,
  onOpenObjects,
  onOpenLibrary,
  onOpenPackages,
}: QuantHomeProps) {
  const [home, setHome] = useState<HomeResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [query, setQuery] = useState("");
  const workspaceId = ctx.workspace.identity.get()?.workspaceId ?? null;
  const loadSeq = useRef(0);

  const load = () => {
    const seq = ++loadSeq.current;
    return route<HomeResponse>(ctx, "GET", "/home", {scope: all ? "all" : "workspace", limit: 50}).then(
      value => {
        if (seq !== loadSeq.current) return;
        setHome(value);
        setError(null);
      },
      reason => {
        if (seq !== loadSeq.current) return;
        setError(reason instanceof Error ? reason.message : String(reason));
      },
    );
  };

  useEffect(() => {void load();}, [ctx, all]);
  const refresh = useThrottled(() => void load());
  useEvent(ctx, "quant.object_changed", refresh);
  useEvent(ctx, "quant.object_run_changed", refresh);
  useEvent(ctx, "quant.library_changed", refresh);

  const rows = useMemo(
    () => (home?.recent ?? []).map(raw => normalizeObjectSummary(raw, workspaceId)),
    [home, workspaceId],
  );

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter(row => {
      const kindLabel = KIND_COPY[row.kind as ResearchKind]?.label ?? row.kind;
      return (
        row.name.toLowerCase().includes(q)
        || kindLabel.toLowerCase().includes(q)
        || (row.folder ?? "").toLowerCase().includes(q)
      );
    });
  }, [rows, query]);

  const totalObjects = home?.totalObjects ?? rows.length;
  const counts = home?.counts ?? {};
  const scopeValue = all ? "all" : "workspace";

  return (
    <div className="qv2-page">
      <header className="tx-panelhead qv2-head">
        <div className="qv2-home-brand">{t("Quant")}</div>
        <span className="tx-spacer" />
        <nav className="qv2-head-links" aria-label={t("Quant sections")}>
          <TxButton variant="quiet" size="sm" onClick={onOpenObjects}>{t("All objects")}</TxButton>
          <TxButton variant="quiet" size="sm" onClick={() => onOpenLibrary()}>{t("Library")}</TxButton>
          <TxButton variant="quiet" size="sm" onClick={onOpenPackages}>{t("Packages")}</TxButton>
          <TxButton
            variant="quiet"
            size="sm"
            onClick={() => ctx.platform.community.open({ half: "discover", category: "strategy" })}
          >
            <span>{t("Community")}</span>
            <TxIcon name="arrow-up-right" />
          </TxButton>
        </nav>
      </header>
      {error && (
        <div className="qx-page-error" role="alert">
          <span>{error}</span>
          <TxButton size="sm" variant="quiet" onClick={() => setError(null)}>{t("Dismiss")}</TxButton>
        </div>
      )}

      <div className="qv2-home-scroll">
        <div className="qv2-home-inner">
          {archiveNotice?.hasLegacyArchive && (
            <div className="qv2-archive-notice" role="status">
              <span>
                {t("This workspace referenced an older Quant v0.3 object. Previous files were archived to")}{" "}
                <code>{archiveNotice.archivePath}</code>.
              </span>
              {onDismissArchiveNotice && (
                <TxButton variant="quiet" size="sm" onClick={onDismissArchiveNotice}>{t("Dismiss")}</TxButton>
              )}
            </div>
          )}

          <section className="qv2-home-section">
            <div className="qv2-section-bar">
              <h2>{t("New")}</h2>
              <span className="tx-spacer" />
              <TxButton size="sm" variant="quiet" onClick={() => ctx.platform.settings.open("quant")}>
                <TxIcon name="settings" />{t("Quant defaults")}
              </TxButton>
            </div>

            <div className="qv2-card-grid">
              {PEER_KINDS.map(kind => {
                const copy = KIND_COPY[kind];
                const kindPresets = presets.filter(item => item.kind === kind);
                const count = counts[kind] ?? 0;
                return (
                  <article key={kind} className="qv2-card">
                    <div className="qv2-card-cover">
                      <HomeCoverArt kind={kind} />
                      <TxButton
                        variant="row"
                        className="qv2-cover-hit"
                        aria-label={copy.blankLabel}
                        onClick={() => onCreate(kind)}
                      />
                    </div>

                    <div className="qv2-card-body">
                      <div className="qv2-card-title">
                        <h3>{copy.label}</h3>
                        <span className="tx-num qv2-card-count">{count}</span>
                      </div>

                      <div className="qv2-card-actions">
                        <TxButton
                          variant="row"
                          size="sm"
                          className="qv2-card-blank"
                          onClick={() => onCreate(kind)}
                        >
                          <TxIcon name="plus" />
                          <span>{copy.blankLabel}</span>
                        </TxButton>

                        {kindPresets.length > 0 && (
                          <div className="qv2-card-presets">
                            <span className="qv2-preset-heading">{t("Presets")}</span>
                            {kindPresets.slice(0, 3).map(preset => (
                              <TxButton
                                key={preset.id}
                                variant="row"
                                size="sm"
                                className="qv2-card-preset"
                                title={preset.description}
                                onClick={() => onCreate(kind, preset.id)}
                              >
                                <span>{preset.label || preset.name || preset.id}</span>
                              </TxButton>
                            ))}
                          </div>
                        )}
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          </section>

          <section className="qv2-home-section">
            <div className="qv2-section-bar">
              <h2>{t("Recently changed")}</h2>
              <TxSegmented
                label={t("Workspace scope")}
                size="sm"
                value={scopeValue}
                onChange={value => onAll(value === "all")}
                options={[
                  {value: "workspace", label: t("This workspace")},
                  {value: "all", label: t("All workspaces")},
                ]}
              />
              <span className="tx-spacer" />
              <TxSearch
                className="qv2-home-search"
                value={query}
                onValueChange={setQuery}
                placeholder={t("Filter objects")}
                aria-label={t("Filter recently changed objects")}
              />
              <TxButton variant="quiet" size="sm" onClick={onOpenObjects}>
                {totalObjects === 1 ? t("All objects") : t("All {total} objects", {total: totalObjects})}
              </TxButton>
            </div>

            <div className="qv2-home-table-wrap">
              <TxTable className="qv2-recent-table">
                <thead>
                  <tr>
                    <TxTh>{t("Name")}</TxTh>
                    <TxTh>{t("Kind")}</TxTh>
                    <TxTh className="qv2-col-folder">{t("Folder")}</TxTh>
                    <TxTh numeric>{t("Key metric")}</TxTh>
                    <TxTh align="right">{t("Updated")}</TxTh>
                  </tr>
                </thead>
                <tbody>
                  {filtered.map(row => {
                    const kindLabel = KIND_COPY[row.kind as ResearchKind]?.label ?? row.kind;
                    const metric = primaryMetricOf(row);
                    const repNumber = row.representative.number;
                    const repVersion = row.representative.version;
                    return (
                      <tr
                        key={row.id}
                        className="qv2-clickable-row"
                        onClick={() => onOpen(row.id, row.representative.run ?? undefined)}
                      >
                        <TxTd>
                          <span className="qv2-obj-cell">
                            <span className="qv2-obj-name">{row.name}</span>
                            {repVersion ? <span className="qv2-obj-meta">{repVersion}</span> : repNumber !== null ? <span className="qv2-obj-meta">#{repNumber}</span> : null}
                            {all && !row.inThisWorkspace && <span className="qv2-obj-meta">{t("Other workspace")}</span>}
                          </span>
                        </TxTd>
                        <TxTd className="tx-muted">{kindLabel}</TxTd>
                        <TxTd className="tx-muted qv2-col-folder">{row.folder ?? "—"}</TxTd>
                        <TxTd numeric>
                          <span className="qv2-metric-cell">
                            {metric.label && <span className="qv2-metric-label">{metric.label}</span>}
                            <span className={metric.tone}>{metric.value}</span>
                          </span>
                        </TxTd>
                        <TxTd align="right" className="tx-muted">
                          {row.updatedAt ? when(row.updatedAt) : "—"}
                        </TxTd>
                      </tr>
                    );
                  })}
                  {filtered.length === 0 && (
                    <tr>
                      <TxTd colSpan={5} className="qv2-table-empty">
                        {query.trim()
                          ? t("No matching objects in this view.")
                          : all
                            ? t("No Quant objects yet. Start from a card above.")
                            : t("No objects in this workspace yet. Start from a card above.")}
                      </TxTd>
                    </tr>
                  )}
                </tbody>
              </TxTable>
            </div>
          </section>
        </div>
      </div>
    </div>
  );
}
