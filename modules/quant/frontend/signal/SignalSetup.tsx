import { PropertySelect } from "../shared/PropertyField";
import { CodeSetting } from "../shared/CodeSetting";
import { FundamentalsControls, isEquityUniverse } from "../shared/FundamentalsControls";
import { signalUniverseFlags, type SignalUniverseFlags } from "../shared/universeMarkets";

export { signalUniverseFlags, type SignalUniverseFlags };
import { DerivedSeriesPicker } from "../data/DerivedSeriesPicker";
/* Tailored left Setup column for Signal Research's 4 modes:
   - Formula: evaluation & preprocessing + universe filters
   - Multi-factor: immutable snapshot library upstream factor picker (refs + one-click version switch),
     weighting (equal / rolling_ic / rolling_icir), rolling window, min valid days, negative IC rule, coverage threshold
   - Tabular ML: feature set (Alpha158 157 cols / Price Styles v1 / library factors), algorithm (LightGBM / XGBoost /
     CatBoost / Ridge / Lasso / Linear — zero Qlib / zero 18 NNs), rolling split config + Check inputs preflight
   - Code: declared q.param parameters, libraryInputs, Open common code, on-demand Check code lookahead. */
import { t } from "../i18n";
import { useEffect, useState } from "react";
import { TxButton, TxCheckbox, TxIcon, TxIconButton, TxPopover, TxSkeleton, type ModuleContext } from "@talyx/sdk";
import { TxParamGroup, TxParamLayer, TxParamRow, TxParams, TxParamValue } from "../ui";
import { NumberBox } from "../shared/SettingRows";
import { isOptionalPackageId, type OptionalPackageId, type OptionalPackagesMap } from "../optionalPackages";
import { symbolEntryId, type DataSettings, type ObjectRef, type Parameter, type ParameterError, type ParamValue } from "../objects";
import type {
  MultiFactorInput,
  SignalInputsPreflight,
  SignalLibraryCandidate,
  SignalMode,
  SignalOptions,
  SignalRunRow,
} from "./api";
import { isLookaheadLeak, isSignalUsable, lookaheadPlainText } from "./api";

export const ALGO_LABELS: Record<string, string> = {
  lightgbm: "LightGBM",
  xgboost: "XGBoost",
  catboost: "CatBoost",
  ridge: t("Linear (Ridge)"),
  lasso: t("Linear (Lasso)"),
  linear: t("Linear (OLS)"),
};

export interface HyperparamSpec {
  key: string;
  label: () => string;
  defaultValue: number;
  integer?: boolean;
  min: number;
  max: number;
}

export const TABULAR_ML_HYPERPARAMS: Record<string, HyperparamSpec[]> = {
  lightgbm: [
    { key: "n_estimators", label: () => t("Trees"), defaultValue: 80, integer: true, min: 10, max: 2000 },
    { key: "learning_rate", label: () => t("Learning rate"), defaultValue: 0.05, min: 0.001, max: 1 },
    { key: "num_leaves", label: () => t("Max leaves"), defaultValue: 15, integer: true, min: 2, max: 256 },
    { key: "min_child_samples", label: () => t("Min leaf samples"), defaultValue: 20, integer: true, min: 1, max: 500 },
    { key: "subsample", label: () => t("Row subsample"), defaultValue: 0.8, min: 0.1, max: 1 },
    { key: "colsample_bytree", label: () => t("Feature subsample"), defaultValue: 0.8, min: 0.1, max: 1 },
  ],
  xgboost: [
    { key: "n_estimators", label: () => t("Trees"), defaultValue: 80, integer: true, min: 10, max: 2000 },
    { key: "learning_rate", label: () => t("Learning rate"), defaultValue: 0.05, min: 0.001, max: 1 },
    { key: "max_depth", label: () => t("Max depth"), defaultValue: 4, integer: true, min: 1, max: 16 },
    { key: "subsample", label: () => t("Row subsample"), defaultValue: 0.8, min: 0.1, max: 1 },
    { key: "colsample_bytree", label: () => t("Feature subsample"), defaultValue: 0.8, min: 0.1, max: 1 },
  ],
  catboost: [
    { key: "iterations", label: () => t("Iterations"), defaultValue: 80, integer: true, min: 10, max: 2000 },
    { key: "learning_rate", label: () => t("Learning rate"), defaultValue: 0.05, min: 0.001, max: 1 },
    { key: "depth", label: () => t("Tree depth"), defaultValue: 4, integer: true, min: 1, max: 10 },
  ],
  ridge: [
    { key: "alpha", label: () => t("L2 penalty (alpha)"), defaultValue: 10, min: 0, max: 100000 },
  ],
  lasso: [
    { key: "alpha", label: () => t("L1 penalty (alpha)"), defaultValue: 0.001, min: 0.000001, max: 1000 },
  ],
  linear: [],
};

export const FEATURE_SETS: { value: string; label: string }[] = [
  { value: "alpha158", label: t("Alpha158 (157 features)") },
  { value: "styles", label: t("Price Styles v1 (7 features)") },
  { value: "alpha158+styles", label: t("Alpha158 + Price Styles v1") },
  { value: "library", label: t("Library snapshots only") },
];

export interface SignalSetupProps {
  ctx?: ModuleContext;
  mode: SignalMode;
  data?: DataSettings;
  options: SignalOptions | null;
  params: Record<string, unknown>;
  runCfg: Record<string, unknown>;
  libraryInputs: Record<string, string | null>;
  refs: ObjectRef[];
  codeParameters: Parameter[];
  codeErrors: ParameterError[];
  selectedRun: SignalRunRow | null;
  libraryCandidates: SignalLibraryCandidate[] | null;
  preflight: SignalInputsPreflight | null;
  preflightBusy: boolean;
  checkingLookahead: boolean;
  optionalPackages?: OptionalPackagesMap | null;
  onInstallOptionalPackage?(pkgId: OptionalPackageId): void;
  onDataChange?(patch: Partial<DataSettings>): void;
  onParamsChange(patch: Record<string, unknown>): void;
  onRunChange(patch: Record<string, unknown>): void;
  onLibraryInputsChange(next: Record<string, string | null>): void;
  onLoadLibrary(): void;
  onLoadItemVersions(itemId: string): Promise<{ versionId: string; version: number }[]>;
  onSwitchRef(fromVersionId: string, toVersionId: string): void;
  onOpenLibraryVersion(versionId: string): void;
  onPreflight(): void;
  onOpenCommonCode(): void;
  onCheckLookahead(): void;
  onCodeErrorLine?(file: string | null | undefined, line: number): void;
  onError?(reason: unknown): void;
}

export function SignalSetup({
  ctx,
  mode,
  data,
  options,
  params,
  runCfg,
  libraryInputs,
  refs,
  codeParameters,
  codeErrors,
  selectedRun,
  libraryCandidates,
  preflight,
  preflightBusy,
  checkingLookahead,
  optionalPackages,
  onInstallOptionalPackage,
  onDataChange,
  onParamsChange,
  onRunChange,
  onLibraryInputsChange,
  onLoadLibrary,
  onLoadItemVersions,
  onSwitchRef,
  onOpenLibraryVersion,
  onPreflight,
  onOpenCommonCode,
  onCheckLookahead,
  onCodeErrorLine,
  onError,
}: SignalSetupProps) {
  const [pickerOpen, setPickerOpen] = useState(false);
  const [versionMenus, setVersionMenus] = useState<Record<string, { versionId: string; version: number }[]>>({});

  useEffect(() => {
    if (pickerOpen && libraryCandidates === null) onLoadLibrary();
  }, [pickerOpen, libraryCandidates, onLoadLibrary]);

  if (!options) return <TxSkeleton width="70%" />;
  const filters = ((runCfg.filters && typeof runCfg.filters === "object" ? runCfg.filters : {}) as Record<string, unknown>);
  const returnClock = String(runCfg.returnClock);
  const holding = Number(runCfg.holding);
  const delay = Number(runCfg.delay);
  const groups = Number(runCfg.groups);
  const costBps = Number(runCfg.costBps);
  const borrowPct = Number(runCfg.borrowPct);
  const portfolioMode = String(runCfg.portfolioMode ?? "auto");
  const includeFunding = runCfg.includeFunding !== false;
  const includeStampDuty = runCfg.includeStampDuty !== false;
  const enforcePriceLimits = runCfg.enforcePriceLimits !== false;
  const excludeSt = filters.excludeSt !== false;
  const resolvedMarkets = options?.markets;
  const universeFlags = signalUniverseFlags(data, resolvedMarkets);
  const showShortBorrow = portfolioMode !== "long_only" && !universeFlags.isPurePerp;
  const extremes = String(runCfg.extremes);
  const scale = String(runCfg.scale);
  const neutralize = String(runCfg.neutralize ?? "none");
  const showNeutralize = universeFlags.hasEquity || neutralize !== "none";

  const updateFilter = (patch: Record<string, unknown>) => {
    onRunChange({ filters: { ...filters, ...patch } });
  };

  // Multi-factor upstream inputs list
  const mfInputs: MultiFactorInput[] = Array.isArray(params.inputs)
    ? (params.inputs as MultiFactorInput[]).filter(item => item && typeof item === "object" && Boolean(item.versionId))
    : [];
  const weighting = String(params.weighting);
  const mfWindow = Number(params.window);
  const mfMinValid = Number(params.minValidDays);
  const mfNegIc = String(params.negativeIc);
  const mfMinCov = Number(params.minCoverage);
  const mfPostScale = String(params.postScale);

  // Tabular ML settings
  const featureSet = String(params.featureSet);
  const algorithm = String(params.algorithm);
  const selectedOptPkg = isOptionalPackageId(algorithm) ? optionalPackages?.[algorithm] ?? null : null;
  const formatAlgorithmOption = (algo: string): string => {
    const label = ALGO_LABELS[algo] ?? algo;
    const opt = isOptionalPackageId(algo) ? optionalPackages?.[algo] : undefined;
    if (opt?.status === "not_installed") return t("{name} (not installed)", { name: label });
    if (opt?.status === "installing") return t("{name} (installing…)", { name: label });
    return label;
  };
  const trainBars = Number(params.trainBars);
  const valBars = Number(params.valBars);
  const testBars = Number(params.testBars);
  const stepBars = params.stepBars != null ? Number(params.stepBars) : testBars;
  const expanding = Boolean(params.expanding);
  const seed = Number(params.seed);
  const hyperparams = (params.hyperparams && typeof params.hyperparams === "object" ? params.hyperparams : {}) as Record<string, unknown>;
  const hyperparamSpecs = TABULAR_ML_HYPERPARAMS[algorithm] ?? [];
  const updateHyperparam = (key: string, value: number) => {
    onParamsChange({ hyperparams: { ...hyperparams, [key]: value } });
  };

  const addFactorInput = (cand: SignalLibraryCandidate) => {
    if (!cand.latestVersionId) return;
    if (mode === "multi_factor") {
      if (mfInputs.some(item => item.versionId === cand.latestVersionId)) {
        setPickerOpen(false);
        return;
      }
      onParamsChange({
        inputs: [...mfInputs, { versionId: cand.latestVersionId, name: cand.name, itemId: cand.itemId, version: cand.latestVersion }],
      });
    } else {
      const base = cand.name.replace(/[^A-Za-z0-9_]+/g, "_").replace(/^_+|_+$/g, "") || "sig";
      let slug = base;
      for (let n = 2; slug in libraryInputs; n++) slug = base + "_" + n;
      onLibraryInputsChange({ ...libraryInputs, [slug]: cand.latestVersionId });
    }
    setPickerOpen(false);
  };

  const removeFactorInput = (versionId: string) => {
    onParamsChange({ inputs: mfInputs.filter(item => item.versionId !== versionId) });
  };

  const replaceFactorVersion = (oldVersionId: string, newVersionId: string, newVersion: number) => {
    onParamsChange({
      inputs: mfInputs.map(item => (item.versionId === oldVersionId ? { ...item, versionId: newVersionId, version: newVersion } : item)),
    });
  };

  const ensureVersionsLoaded = async (itemId: string) => {
    if (!itemId || versionMenus[itemId]) return;
    try {
      const list = await onLoadItemVersions(itemId);
      setVersionMenus(prev => ({ ...prev, [itemId]: list }));
    } catch (reason) {
      onError?.(reason);
    }
  };

  const activeLibraryEntries = Object.entries(libraryInputs).filter(([, vid]) => Boolean(vid));

  const portfolioModeLabel = portfolioMode === "long_only" ? t("Long only") : portfolioMode === "long_short" ? t("Long / Short") : t("Auto");
  const evalSummary = `${portfolioModeLabel} · ${returnClock === "next_open_to_next_open" ? t("Next open") : t("Close")} · ${t("{bars} bars", { bars: holding })} · Q${groups}`;
  const extremesLabel = extremes === "mad3" ? t("MAD × 3") : extremes === "pct1" ? t("1% / 99% winsorize") : "";
  const scaleLabel = scale === "zscore" ? t("Z-score") : scale === "rank" ? t("Rank [0, 1]") : "";
  const neutralizeLabel = neutralize === "industry" ? t("Industry") : neutralize === "size" ? t("Size") : neutralize === "industry+size" ? t("Industry + Size") : "";
  const prepSummary = [extremesLabel, scaleLabel, neutralizeLabel].filter(Boolean).join(", ") || t("raw");
  const weightingLabel = weighting === "equal" ? t("Equal") : weighting === "rolling_ic" ? t("Rolling IC") : weighting === "rolling_icir" ? t("Rolling ICIR") : weighting;
  const featureSetLabel = FEATURE_SETS.find(item => item.value === featureSet)?.label ?? featureSet;
  const filterSummary = [
    filters.halted !== false ? t("exclude halted") : t("include halted"),
    ...(universeFlags.hasCn ? [excludeSt ? t("exclude ST") : t("include ST")] : []),
    `${Number(filters.newListingDays)}d`,
    `${Math.round(Number(filters.illiquidPercentile) * 100)}%`,
  ].join(", ");
  const derivedList = Array.isArray(data?.derivedSeries) ? data.derivedSeries : [];
  const singleInstrumentId = data?.symbols?.length === 1 ? symbolEntryId(data.symbols[0]) : null;

  return <TxParams
    footer={
      mode === "code" && <div className="sg-setup-footer">
        <TxButton size="sm" variant="quiet" className="qx-common-btn" onClick={onOpenCommonCode}>
          <TxIcon name="folder" />
          <span>{t("Open common code")}</span>
        </TxButton>
      </div>
    }
  >
    {/* Mode-specific top layer */}
    {mode === "multi_factor" && (
      <>
        <TxParamLayer title={t("Multi-factor inputs")} source={t("{count} snapshots", { count: mfInputs.length })} />
        <div className="sg-inputs-block">
          {mfInputs.length === 0 ? (
            <p className="fx-paramnone">{t("Add published signal snapshots from the Library to combine.")}</p>
          ) : (
            <div className="sg-refs-list">
              {mfInputs.map((item, idx) => {
                const refMeta = refs.find(r => r.versionId === item.versionId);
                const itemId = item.itemId ?? refMeta?.itemId ?? "";
                const label = item.name ?? refMeta?.itemName ?? item.versionId;
                const verNum = refMeta?.version ?? item.version;
                const hasNewer = Boolean(refMeta?.latestVersionId && refMeta.latestVersionId !== item.versionId);
                const knownVers = itemId ? versionMenus[itemId] : undefined;
                return (
                  <div key={`${item.versionId}-${idx}`} className="sg-ref-item">
                    <div className="sg-ref-row-top">
                      <TxButton
                        size="sm"
                        variant="quiet"
                        className="qx-ref-name"
                        onClick={() => onOpenLibraryVersion(item.versionId)}
                      >
                        {label}
                      </TxButton>
                      <span className="fx-num fx-t3">{verNum != null ? `v${verNum}` : ""}</span>
                      <span className="tx-spacer" />
                      <TxIconButton
                        size="sm"
                        icon="close"
                        label={t("Remove {name}", { name: label })}
                        onClick={() => removeFactorInput(item.versionId)}
                      />
                    </div>
                    <div className="sg-ref-row-sub">
                      {hasNewer && refMeta?.latestVersionId && (
                        <TxButton
                          size="sm"
                          variant="quiet"
                          onClick={() => onSwitchRef(item.versionId, refMeta.latestVersionId!)}
                        >
                          {t("Switch to v{version}", { version: refMeta.latestVersion ?? "" })}
                        </TxButton>
                      )}
                      {itemId && (
                        knownVers && knownVers.length > 1 ? (
                          <PropertySelect
                            aria-label={t("Version of {name}", { name: label })}
                            value={item.versionId}
                            onChange={event => {
                              const picked = knownVers.find(v => v.versionId === event.target.value);
                              if (picked) replaceFactorVersion(item.versionId, picked.versionId, picked.version);
                            }}
                          >
                            {knownVers.map(v => (
                              <option key={v.versionId} value={v.versionId}>{`v${v.version}`}</option>
                            ))}
                          </PropertySelect>
                        ) : (
                          <TxButton size="sm" variant="quiet" onClick={() => void ensureVersionsLoaded(itemId)}>
                            {t("Versions")}
                          </TxButton>
                        )
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          <div className="sg-inputs-actions">
            <TxPopover
              flush
              open={pickerOpen}
              onOpenChange={setPickerOpen}
              label={t("Add library signal")}
              align="start"
              trigger={
                <TxButton size="sm">
                  <TxIcon name="plus" />
                  <span>{t("Add factor snapshot")}</span>
                </TxButton>
              }
            >
              <div className="sg-picker-pop">
                <div className="sg-picker-head"><span>{t("Published signal snapshots")}</span></div>
                {libraryCandidates === null ? (
                  <div className="sg-picker-empty"><TxSkeleton width="70%" /></div>
                ) : libraryCandidates.length === 0 ? (
                  <p className="fx-empty sg-picker-empty">{t("No published signal snapshots in Library yet.")}</p>
                ) : (
                  <div className="tx-popover-scroll sg-picker-list">
                    {libraryCandidates.map(cand => (
                      <TxButton
                        key={cand.itemId}
                        size="sm"
                        variant="row"
                        className="sg-picker-row"
                        onClick={() => addFactorInput(cand)}
                      >
                        <span>{cand.name}</span>
                        <span className="fx-num fx-t3">{`v${cand.latestVersion}`}</span>
                      </TxButton>
                    ))}
                  </div>
                )}
              </div>
            </TxPopover>
            <TxButton size="sm" variant="quiet" disabled={preflightBusy} onClick={onPreflight}>
              {preflightBusy ? t("Checking…") : t("Check correlation")}
            </TxButton>
          </div>
        </div>

        <TxParamGroup title={t("Combination")} summary={weighting === "equal" ? t("Equal") : `${weightingLabel} · ${t("{bars} bars", {bars: mfWindow})}`} defaultOpen>
          <TxParamRow label={t("Weighting")}>
            <PropertySelect
              aria-label={t("Weighting")}
              value={weighting}
              onChange={event => onParamsChange({ weighting: event.target.value })}
            >
              <option value="equal">{t("Equal weight")}</option>
              <option value="rolling_ic">{t("Rolling IC")}</option>
              <option value="rolling_icir">{t("Rolling ICIR")}</option>
            </PropertySelect>
          </TxParamRow>
          {weighting !== "equal" && (
            <>
              <TxParamRow label={t("Rolling window")} hint={t("Strict causal lag: t - (delay + holding)")}>
                <NumberBox
                  label={t("Rolling window")}
                  value={mfWindow}
                  unit={t("bars")}
                  integer
                  min={2}
                  max={2500}
                  onValue={v => { if (v !== null) onParamsChange({ window: v }); }}
                />
              </TxParamRow>
              <TxParamRow label={t("Min valid periods")}>
                <NumberBox
                  label={t("Min valid periods")}
                  value={mfMinValid}
                  unit={t("bars")}
                  integer
                  min={1}
                  max={1000}
                  onValue={v => { if (v !== null) onParamsChange({ minValidDays: v }); }}
                />
              </TxParamRow>
              <TxParamRow label={t("Negative IC")} hint={t("Weights are L1-normalized (sum |w| = 1)")}>
                <PropertySelect
                  aria-label={t("Negative IC")}
                  value={mfNegIc}
                  onChange={event => onParamsChange({ negativeIc: event.target.value })}
                >
                  <option value="allow_flip">{t("Flip sign")}</option>
                  <option value="clip_zero">{t("Clip to zero")}</option>
                </PropertySelect>
              </TxParamRow>
            </>
          )}
          <TxParamRow label={t("Min coverage")} hint={t("Active weight share required on partial missingness")}>
            <NumberBox
              label={t("Min coverage")}
              value={Math.round(mfMinCov * 100)}
              unit="%"
              min={0}
              max={100}
              onValue={v => { if (v !== null) onParamsChange({ minCoverage: v / 100 }); }}
            />
          </TxParamRow>
          <TxParamRow label={t("Post-scale")}>
            <PropertySelect
              aria-label={t("Post-scale")}
              value={mfPostScale}
              onChange={event => onParamsChange({ postScale: event.target.value })}
            >
              <option value="none">{t("None")}</option>
              <option value="zscore">{t("Z-score")}</option>
              <option value="rank">{t("Rank [0, 1]")}</option>
            </PropertySelect>
          </TxParamRow>
        </TxParamGroup>
      </>
    )}

    {mode === "tabular_ml" && (
      <>
        <TxParamLayer title={t("Tabular ML")} source={ALGO_LABELS[algorithm] ?? algorithm} />
        <TxParamGroup title={t("Model & features")} summary={`${ALGO_LABELS[algorithm] ?? algorithm} · ${featureSetLabel}`} defaultOpen>
          <TxParamRow label={t("Algorithm")}>
            <PropertySelect
              aria-label={t("Algorithm")}
              className="sg-algo-select"
              title={formatAlgorithmOption(algorithm)}
              value={algorithm}
              onChange={event => onParamsChange({ algorithm: event.target.value })}
            >
              {(options.algorithms).map(algo => (
                <option key={algo} value={algo}>{formatAlgorithmOption(algo)}</option>
              ))}
            </PropertySelect>
          </TxParamRow>
          {selectedOptPkg && (selectedOptPkg.status === "not_installed" || selectedOptPkg.status === "installing") && (
            <div className="sg-opt-pkg-note" role="status">
              <span className="sg-opt-pkg-status">
                {selectedOptPkg.status === "installing" && <span className="qx-spin" />}
                <span>
                  {selectedOptPkg.status === "installing"
                    ? t("Installing {name}…", { name: selectedOptPkg.displayName })
                    : t("Optional package · ~{mb} MB download", { mb: selectedOptPkg.estimatedDownloadMb })}
                </span>
              </span>
              {selectedOptPkg.status === "not_installed" && onInstallOptionalPackage && (
                <TxButton
                  size="sm"
                  variant="quiet"
                  onClick={() => onInstallOptionalPackage(selectedOptPkg.id)}
                >
                  {t("Install")}
                </TxButton>
              )}
            </div>
          )}
          <TxParamRow label={t("Feature set")} hint={t("Alpha158 is fixed at 157 columns without VWAP0")}>
            <PropertySelect
              aria-label={t("Feature set")}
              value={featureSet}
              onChange={event => onParamsChange({ featureSet: event.target.value })}
            >
              {FEATURE_SETS.map(item => (
                <option key={item.value} value={item.value}>{item.label}</option>
              ))}
            </PropertySelect>
          </TxParamRow>
          <TxParamRow label={t("Seed")}>
            <NumberBox
              label={t("Seed")}
              value={seed}
              integer
              min={0}
              max={999999}
              onValue={v => { if (v !== null) onParamsChange({ seed: v }); }}
            />
          </TxParamRow>
        </TxParamGroup>

        {hyperparamSpecs.length > 0 && (
          <TxParamGroup
            title={t("Hyperparameters")}
            summary={hyperparamSpecs.slice(0, 2).map(spec => `${spec.label()} ${Number(hyperparams[spec.key] ?? spec.defaultValue)}`).join(" · ")}
            defaultOpen={false}
          >
            {hyperparamSpecs.map(spec => (
              <TxParamRow key={spec.key} label={spec.label()}>
                <NumberBox
                  label={spec.label()}
                  value={Number(hyperparams[spec.key] ?? spec.defaultValue)}
                  integer={spec.integer}
                  min={spec.min}
                  max={spec.max}
                  onValue={v => { if (v !== null) updateHyperparam(spec.key, v); }}
                />
              </TxParamRow>
            ))}
          </TxParamGroup>
        )}

        <TxParamGroup title={t("Rolling splits")} summary={`${trainBars}/${valBars}/${testBars} · ${expanding ? t("expanding") : t("rolling")}`} defaultOpen>
          <TxParamRow label={t("Train bars")}>
            <NumberBox
              label={t("Train bars")}
              value={trainBars}
              integer
              min={5}
              max={5000}
              onValue={v => { if (v !== null) onParamsChange({ trainBars: v }); }}
            />
          </TxParamRow>
          <TxParamRow label={t("Validation bars")}>
            <NumberBox
              label={t("Validation bars")}
              value={valBars}
              integer
              min={0}
              max={2000}
              onValue={v => { if (v !== null) onParamsChange({ valBars: v }); }}
            />
          </TxParamRow>
          <TxParamRow label={t("Test bars")}>
            <NumberBox
              label={t("Test bars")}
              value={testBars}
              integer
              min={1}
              max={2000}
              onValue={v => { if (v !== null) onParamsChange({ testBars: v }); }}
            />
          </TxParamRow>
          <TxParamRow label={t("Step bars")}>
            <NumberBox
              label={t("Step bars")}
              value={stepBars}
              integer
              min={1}
              max={2000}
              onValue={v => { if (v !== null) onParamsChange({ stepBars: v }); }}
            />
          </TxParamRow>
          <div className="fx-chk">
            <TxCheckbox
              label={t("Expanding training window")}
              checked={expanding}
              onCheckedChange={checked => onParamsChange({ expanding: checked })}
            />
          </div>
          <div className="sg-preflight-row">
            <TxButton size="sm" variant="quiet" disabled={preflightBusy} onClick={onPreflight}>
              {preflightBusy ? t("Checking splits…") : t("Check inputs & splits")}
            </TxButton>
          </div>
          {preflight && (
            <div className="sg-preflight-box" role="status">
              <div className="sg-preflight-line">
                <span>{t("Purge gap")}</span>
                <span className="fx-num">{t("{bars} bars", { bars: preflight.purgeGapBars })}</span>
              </div>
              {preflight.minRequiredBars != null && (
                <div className="sg-preflight-line">
                  <span>{t("Min bars needed")}</span>
                  <span className="fx-num">{preflight.minRequiredBars}</span>
                </div>
              )}
              {preflight.rollingSplitCount != null && (
                <div className="sg-preflight-line">
                  <span>{t("Rolling windows")}</span>
                  <span className="fx-num">{preflight.rollingSplitCount}</span>
                </div>
              )}
              {preflight.coverage && (
                <div className="sg-preflight-line">
                  <span>{t("Local coverage")}</span>
                  <span className="fx-num">{`${preflight.coverage.covered}/${preflight.coverage.requested}`}</span>
                </div>
              )}
              {preflight.estimatedBytes != null && preflight.memoryBudgetBytes != null && <div className="sg-preflight-line">
                <span>{t("Memory estimate / budget")}</span>
                <span className="fx-num">{Math.ceil(preflight.estimatedBytes / 1048576)} / {Math.floor(preflight.memoryBudgetBytes / 1048576)} MiB</span>
              </div>}
              {preflight.notice && <p className="fx-t3 sg-preflight-note">{preflight.notice}</p>}
              {preflight.issues.map((iss, idx) => (
                <div key={idx} className="sg-preflight-issue" role="alert">
                  <p className="fx-attn sg-preflight-note">{iss.message}</p>
                  {iss.code === "optional_package_missing" && isOptionalPackageId(iss.package) && onInstallOptionalPackage && (
                    <TxButton
                      size="sm"
                      variant="quiet"
                      onClick={() => onInstallOptionalPackage(iss.package as OptionalPackageId)}
                    >
                      {t("Install")}
                    </TxButton>
                  )}
                </div>
              ))}
            </div>
          )}
        </TxParamGroup>
      </>
    )}

    {mode === "code" && (
      <>
        <TxParamLayer title={t("Code parameters")} source="signal.py" />
        {codeErrors.length > 0 && (
          <div className="sg-code-errors">
            {codeErrors.map((err, idx) => (
              <TxButton
                key={idx}
                size="sm"
                variant="row"
                className="fx-paramerror"
                onClick={() => { if (err.line != null) onCodeErrorLine?.(err.file, err.line); }}
              >
                <TxIcon name="alert" />
                <span>{err.line != null ? t("Line {line}: {message}", { line: err.line, message: err.message }) : err.message}</span>
              </TxButton>
            ))}
          </div>
        )}
        {codeParameters.length === 0 && codeErrors.length === 0 ? (
          <p className="fx-paramnone">{t("No q.param declarations in signal.py")}</p>
        ) : (
          codeParameters.map(param => {
            const val = (params[param.name] ?? param.default) as ParamValue;
            return <TxParamRow key={param.name} wide={param.type === "bool"} label={param.label} hint={param.help ?? undefined}>
                <CodeSetting item={param} value={val} change={next => onParamsChange({[param.name]: next})}/>
              </TxParamRow>;
          })
        )}

        {selectedRun?.mode === "code" && isSignalUsable(selectedRun) && (
          <div className="sg-lookahead-box">
            <TxButton size="sm" variant="quiet" disabled={checkingLookahead} onClick={onCheckLookahead}>
              {checkingLookahead ? t("Checking code lookahead…") : t("Check code lookahead")}
            </TxButton>
            {selectedRun.lookaheadBadge && (
              <span className={isLookaheadLeak(selectedRun.lookaheadBadge) ? "fx-attn sg-lh-text" : "fx-t3 sg-lh-text"}>
                {lookaheadPlainText(selectedRun.lookaheadBadge)}
              </span>
            )}
          </div>
        )}
      </>
    )}

    {/* Attached library inputs for Formula / Tabular ML / Code ($lib.<key> or ML features) */}
    {mode !== "multi_factor" && (
      <TxParamGroup
        title={t("Library inputs")}
        summary={activeLibraryEntries.length ? t("{count} attached", { count: activeLibraryEntries.length }) : t("none")}
        defaultOpen={activeLibraryEntries.length > 0}
      >
        <div className="sg-inputs-block">
          {activeLibraryEntries.map(([key, vid]) => {
            if (!vid) return null;
            const refMeta = refs.find(r => r.versionId === vid);
            const hasNewer = Boolean(refMeta?.latestVersionId && refMeta.latestVersionId !== vid);
            return (
              <div key={key} className="sg-ref-item">
                <div className="sg-ref-row-top">
                  <TxButton size="sm" variant="quiet" className="qx-ref-name" onClick={() => onOpenLibraryVersion(vid)}>
                    {`$lib.${key}` /* i18n-ignore */}
                  </TxButton>
                  <span className="fx-num fx-t3">{refMeta ? `v${refMeta.version}` : ""}</span>
                  <span className="tx-spacer" />
                  <TxIconButton
                    size="sm"
                    icon="close"
                    label={t("Detach {key}", { key })}
                    onClick={() => onLibraryInputsChange({ ...libraryInputs, [key]: null })}
                  />
                </div>
                {hasNewer && refMeta?.latestVersionId && (
                  <div className="sg-ref-row-sub">
                    <TxButton size="sm" variant="quiet" onClick={() => onSwitchRef(vid, refMeta.latestVersionId!)}>
                      {t("Switch to v{version}", { version: refMeta.latestVersion ?? "" })}
                    </TxButton>
                  </div>
                )}
              </div>
            );
          })}
          <TxPopover
            flush
            open={pickerOpen}
            onOpenChange={setPickerOpen}
            label={t("Attach library snapshot")}
            align="start"
            trigger={
              <TxButton size="sm" variant="quiet">
                <TxIcon name="plus" />
                <span>{t("Attach snapshot")}</span>
              </TxButton>
            }
          >
            <div className="sg-picker-pop">
              <div className="sg-picker-head"><span>{t("Published signal snapshots")}</span></div>
              {libraryCandidates === null ? (
                <div className="sg-picker-empty"><TxSkeleton width="70%" /></div>
              ) : libraryCandidates.length === 0 ? (
                <p className="fx-empty sg-picker-empty">{t("No published signal snapshots in Library yet.")}</p>
              ) : (
                <div className="tx-popover-scroll sg-picker-list">
                  {libraryCandidates.map(cand => (
                    <TxButton
                      key={cand.itemId}
                      size="sm"
                      variant="row"
                      className="sg-picker-row"
                      onClick={() => addFactorInput(cand)}
                    >
                      <span>{cand.name}</span>
                      <span className="fx-num fx-t3">{`v${cand.latestVersion}`}</span>
                    </TxButton>
                  ))}
                </div>
              )}
            </div>
          </TxPopover>
        </div>
      </TxParamGroup>
    )}

    {/* Unified Evaluation, Preprocessing & Universe Filters */}
    <TxParamLayer title={t("Evaluation")} source={t("signal")} />

    <TxParamGroup title={t("Return clock & portfolio")} summary={evalSummary} defaultOpen={mode !== "tabular_ml"}>
      <TxParamRow label={t("Portfolio mode")} hint={t("Auto uses long-only for CN A-shares and crypto spot, and long/short for shortable markets")}>
        <PropertySelect
          aria-label={t("Portfolio mode")}
          value={portfolioMode}
          onChange={event => onRunChange({ portfolioMode: event.target.value })}
        >
          <option value="auto">{t("Auto")}</option>
          <option value="long_short">{t("Long / Short")}</option>
          <option value="long_only">{t("Long only")}</option>
        </PropertySelect>
      </TxParamRow>
      <TxParamRow label={t("Return clock")} hint={t("Explicit forward-return clock shared across all 4 modes")}>
        <PropertySelect
          aria-label={t("Return clock")}
          value={returnClock}
          onChange={event => onRunChange({ returnClock: event.target.value })}
        >
          <option value="close_to_close">{t("Close → Close")}</option>
          <option value="next_open_to_next_open">{t("Next open → Next open")}</option>
        </PropertySelect>
      </TxParamRow>
      <TxParamRow label={t("Holding")}>
        <NumberBox
          label={t("Holding")}
          value={holding}
          unit={t("bars")}
          integer
          min={1}
          max={250}
          onValue={v => { if (v !== null) onRunChange({ holding: v }); }}
        />
      </TxParamRow>
      <TxParamRow label={t("Delay")}>
        <NumberBox
          label={t("Delay")}
          value={delay}
          unit={t("bars")}
          integer
          min={0}
          max={30}
          onValue={v => { if (v !== null) onRunChange({ delay: v }); }}
        />
      </TxParamRow>
      <TxParamRow label={t("Quantiles")}>
        <NumberBox
          label={t("Quantiles")}
          value={groups}
          integer
          min={2}
          max={20}
          onValue={v => { if (v !== null) onRunChange({ groups: v }); }}
        />
      </TxParamRow>
      <TxParamRow label={t("Trade cost")}>
        <NumberBox
          label={t("Trade cost")}
          value={costBps}
          unit={t("bps")}
          min={0}
          max={500}
          onValue={v => { if (v !== null) onRunChange({ costBps: v }); }}
        />
      </TxParamRow>
      {showShortBorrow && (
        <TxParamRow label={t("Short borrow")}>
          <NumberBox
            label={t("Short borrow")}
            value={borrowPct}
            unit="%"
            min={0}
            max={100}
            onValue={v => { if (v !== null) onRunChange({ borrowPct: v }); }}
          />
        </TxParamRow>
      )}
      {universeFlags.hasPerp && (
        <div className="fx-chk">
          <TxCheckbox
            label={t("Funding rate settlement")}
            checked={includeFunding}
            onCheckedChange={checked => onRunChange({ includeFunding: checked })}
          />
        </div>
      )}
      {universeFlags.hasStampDutyMarket && (
        <div className="fx-chk">
          <TxCheckbox
            label={t("Exchange stamp duty")}
            checked={includeStampDuty}
            onCheckedChange={checked => onRunChange({ includeStampDuty: checked })}
          />
        </div>
      )}
      {universeFlags.hasPriceLimitMarket && (
        <div className="fx-chk">
          <TxCheckbox
            label={t("Price limit locks")}
            checked={enforcePriceLimits}
            onCheckedChange={checked => onRunChange({ enforcePriceLimits: checked })}
          />
        </div>
      )}
    </TxParamGroup>

    <TxParamGroup title={t("Preprocessing")} summary={prepSummary} defaultOpen={false}>
      <TxParamRow label={t("Extremes")}>
        <PropertySelect
          aria-label={t("Extremes")}
          value={extremes}
          onChange={event => onRunChange({ extremes: event.target.value })}
        >
          <option value="mad3">{t("MAD × 3")}</option>
          <option value="pct1">{t("1% / 99% winsorize")}</option>
          <option value="none">{t("None")}</option>
        </PropertySelect>
      </TxParamRow>
      <TxParamRow label={t("Scale")}>
        <PropertySelect
          aria-label={t("Scale")}
          value={scale}
          onChange={event => onRunChange({ scale: event.target.value })}
        >
          <option value="zscore">{t("Z-score")}</option>
          <option value="rank">{t("Rank [0, 1]")}</option>
          <option value="none">{t("None")}</option>
        </PropertySelect>
      </TxParamRow>
      {showNeutralize && (
        <TxParamRow label={t("Neutralize")}>
          <PropertySelect
            aria-label={t("Neutralize")}
            value={neutralize}
            onChange={event => onRunChange({ neutralize: event.target.value })}
          >
            <option value="none">{t("None")}</option>
            {(universeFlags.hasEquity || neutralize === "industry") && (
              <option value="industry" disabled={!universeFlags.hasEquity}>{t("Industry")}</option>
            )}
            {(universeFlags.hasEquity || neutralize === "size") && (
              <option value="size" disabled={!universeFlags.hasEquity}>{t("Size")}</option>
            )}
            {(universeFlags.hasEquity || neutralize === "industry+size") && (
              <option value="industry+size" disabled={!universeFlags.hasEquity}>{t("Industry + Size")}</option>
            )}
          </PropertySelect>
        </TxParamRow>
      )}
    </TxParamGroup>

    <TxParamGroup title={t("Universe filters")} summary={filterSummary} defaultOpen={false}>
      <div className="fx-chk">
        <TxCheckbox
          label={t("Exclude halted bars")}
          checked={filters.halted !== false}
          onCheckedChange={checked => updateFilter({ halted: checked })}
        />
      </div>
      {universeFlags.hasCn && (
        <div className="fx-chk">
          <TxCheckbox
            label={t("Exclude ST / *ST stocks")}
            checked={excludeSt}
            onCheckedChange={checked => updateFilter({ excludeSt: checked })}
          />
        </div>
      )}
      <TxParamRow label={t("Min listing age")}>
        <NumberBox
          label={t("Min listing age")}
          value={Number(filters.newListingDays)}
          unit="d"
          integer
          min={0}
          max={1000}
          onValue={v => { if (v !== null) updateFilter({ newListingDays: v }); }}
        />
      </TxParamRow>
      <TxParamRow label={t("Drop bottom liquidity")}>
        <NumberBox
          label={t("Drop bottom liquidity")}
          value={Math.round(Number(filters.illiquidPercentile) * 100)}
          unit="%"
          min={0}
          max={90}
          onValue={v => { if (v !== null) updateFilter({ illiquidPercentile: v / 100 }); }}
        />
      </TxParamRow>
      <TxParamRow label={t("Min cross-section")}>
        <TxParamValue>{t("{count} names", { count: options?.minNames ?? 3 })}</TxParamValue>
      </TxParamRow>
      {data && onDataChange && isEquityUniverse(data, resolvedMarkets) && (
        <FundamentalsControls data={data} onDataChange={onDataChange} markets={resolvedMarkets} />
      )}
    </TxParamGroup>

    {ctx && data && onDataChange && (
      <TxParamGroup
        title={t("Derived series")}
        summary={derivedList.length ? t("{count} selected", { count: derivedList.length }) : t("none")}
        defaultOpen={derivedList.length > 0}
      >
        <DerivedSeriesPicker
          ctx={ctx}
          instrumentId={singleInstrumentId}
          selected={derivedList}
          busy={false}
          onChange={nextList => onDataChange({ derivedSeries: nextList.length ? nextList : null })}
        />
      </TxParamGroup>
    )}
  </TxParams>;
}
