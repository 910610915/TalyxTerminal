/* Strategy Setup pane orchestrator (Plan A left column). */
import { TxButton } from "@talyx/sdk";
import { t } from "../i18n";
import type { DataSettings, LibraryItemSummary, ObjectRef, Parameter, ParameterError, ParamValue } from "../objects";
import { TxParams } from "../ui";
import type { RunSettingsView, StrategyRun } from "./api";
import type { StrategyCapabilities } from "./capabilities";
import { paramLabel } from "./names";
import { CodeParamsSection, LinkedSnapshotsSection } from "./settings/CodeParamsSection";
import { BENCHMARKS, RunSettingsSection, leveragePatch, showsCostField } from "./settings/RunSettingsSection";
import type { WalkUnit } from "./validation/types";
import type { WalkSettings } from "./validation/useValidation";

export { BENCHMARKS, leveragePatch, paramLabel, showsCostField };

export function differing(now: unknown, before: unknown, prefix = ""): Set<string> {
  const found = new Set<string>();
  const walk = (a: unknown, b: unknown, path: string) => {
    if (a !== null && typeof a === "object" && !Array.isArray(a)) {
      for (const key of new Set([...Object.keys(a as object), ...Object.keys((b ?? {}) as object)])) {
        walk((a as Record<string, unknown>)[key], ((b ?? {}) as Record<string, unknown>)[key], path ? `${path}.${key}` : key);
      }
    } else if (a !== undefined && b !== undefined && JSON.stringify(a) !== JSON.stringify(b) && !(a === null && b === undefined)) {
      found.add(path);
    }
  };
  walk(now, before, prefix);
  return found;
}

export function SettingsColumn({
  view,
  capabilities,
  data,
  timeframe,
  parameters,
  errors,
  params,
  library,
  refs,
  base,
  changed,
  extraChangedCount = 0,
  onParam,
  onRun,
  onDataChange,
  onRevert,
  onLine,
  onSwitchRef,
  onOpenLibraryVersion,
  ranges,
  rangeErrors,
  combinations,
  onRange,
  walk,
  onWalk,
}: {
  view: RunSettingsView | null;
  capabilities?: StrategyCapabilities | null;
  data?: DataSettings;
  timeframe?: string;
  parameters: Parameter[];
  errors: ParameterError[];
  params: Record<string, ParamValue>;
  library: LibraryItemSummary[] | null;
  refs: ObjectRef[];
  base: StrategyRun | null;
  changed: Set<string>;
  extraChangedCount?: number;
  onParam(name: string, value: ParamValue): void;
  onRun(patch: Record<string, unknown>): void;
  onDataChange?(patch: Partial<DataSettings>): void;
  onRevert(): void;
  onLine(file: string | undefined, line: number): void;
  onSwitchRef(fromVersionId: string, toVersionId: string): void;
  onOpenLibraryVersion(versionId: string): void;
  ranges?: Record<string, string>;
  rangeErrors?: Record<string, string>;
  combinations?: number;
  onRange?(name: string, text: string | null): void;
  walk?: WalkSettings;
  onWalk?(patch: Partial<WalkSettings>): void;
}) {
  const caps = capabilities ?? view?.strategyCapabilities ?? null;
  const wfUnits: WalkUnit[] = caps?.walkForwardUnits ?? (walk?.unit ? [walk.unit] : ["month"]);
  const totalChanged = changed.size + extraChangedCount;
  const footer = (
    <div className="qx-setup-footer">
      {totalChanged > 0 && base && (
        <div className="qx-setup-changed">
          <span className="fx-attn">{t("{size} changed since #{number}", { size: totalChanged, number: base.number })}</span>
          <span className="tx-spacer" />
          {changed.size > 0 && <TxButton variant="quiet" size="sm" onClick={onRevert}>{t("Revert")}</TxButton>}
        </div>
      )}
    </div>
  );

  return (
    <TxParams footer={totalChanged > 0 && base ? footer : undefined}>
      <CodeParamsSection
        parameters={parameters}
        errors={errors}
        params={params}
        library={library}
        base={base}
        changed={changed}
        onParam={onParam}
        onLine={onLine}
        ranges={ranges}
        rangeErrors={rangeErrors}
        combinations={combinations}
        onRange={onRange}
        walk={walk}
        onWalk={onWalk}
        wfUnits={wfUnits}
      />
      {view && (
        <RunSettingsSection
          view={view}
          caps={caps}
          data={data}
          timeframe={timeframe}
          base={base}
          changed={changed}
          onRun={onRun}
          onDataChange={onDataChange}
        />
      )}
      <LinkedSnapshotsSection
        refs={refs}
        onSwitchRef={onSwitchRef}
        onOpenLibraryVersion={onOpenLibraryVersion}
      />
    </TxParams>
  );
}
