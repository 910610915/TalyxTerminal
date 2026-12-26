/* Strategy Setup sections for declared code parameters (with Sweep/Walk-Forward ranges) and linked Library snapshots. */
import type { ReactNode } from "react";
import { TxButton, TxCheckbox, TxIcon } from "@talyx/sdk";
import { t } from "../../i18n";
import type { LibraryItemSummary, ObjectRef, Parameter, ParameterError, ParamValue } from "../../objects";
import { CodeSetting } from "../../shared/CodeSetting";
import { PropertyInput, PropertySelect } from "../../shared/PropertyField";
import { Check, NumberBox, Row } from "../../shared/SettingRows";
import { TxParamLayer } from "../../ui";
import type { StrategyRun } from "../api";
import { paramLabel, presetText } from "../names";
import { RangeBox } from "../validation/RangeBox";
import { EVERY } from "../validation/ranges";
import type { WalkUnit } from "../validation/types";
import type { WalkSettings } from "../validation/useValidation";

export function CodeParamsSection({
  parameters,
  errors,
  params,
  library,
  base,
  changed,
  onParam,
  onLine,
  ranges,
  rangeErrors,
  combinations,
  onRange,
  walk,
  onWalk,
  wfUnits,
}: {
  parameters: Parameter[];
  errors: ParameterError[];
  params: Record<string, ParamValue>;
  library: LibraryItemSummary[] | null;
  base: StrategyRun | null;
  changed: Set<string>;
  onParam(name: string, value: ParamValue): void;
  onLine(file: string | undefined, line: number): void;
  ranges?: Record<string, string>;
  rangeErrors?: Record<string, string>;
  combinations?: number;
  onRange?(name: string, text: string | null): void;
  walk?: WalkSettings;
  onWalk?(patch: Partial<WalkSettings>): void;
  wfUnits: WalkUnit[];
}) {
  const codeChanged = [...changed].filter(key => key.startsWith("param:")).length;
  const paramVal = (name: string) => (params[name] !== undefined ? params[name] : parameters.find(item => item.name === name)?.default);
  const visibleParameters = parameters.filter(item => {
    if (!item.showIf) return true;
    return Object.entries(item.showIf).every(([dep, expected]) => {
      const current = paramVal(dep);
      return Array.isArray(expected) ? expected.some(value => value === current) : current === expected;
    });
  });

  const codeField = (item: Parameter): ReactNode => {
    const value = params[item.name] ?? item.default;
    if ((item.type === "int" || item.type === "float") && onRange) {
      return (
        <RangeBox
          label={paramLabel(item).label}
          value={Number(value)}
          unit={paramLabel(item).unit}
          integer={item.type === "int"}
          min={item.min ?? undefined}
          max={item.max ?? undefined}
          range={ranges?.[item.name]}
          error={rangeErrors?.[item.name]}
          onValue={next => onParam(item.name, next)}
          onRange={text => onRange(item.name, text)}
        />
      );
    }
    if (item.type === "int" || item.type === "float") {
      return (
        <NumberBox
          label={paramLabel(item).label}
          value={Number(value)}
          unit={paramLabel(item).unit}
          integer={item.type === "int"}
          min={item.min ?? undefined}
          max={item.max ?? undefined}
          onValue={next => next !== null && onParam(item.name, next)}
        />
      );
    }
    if (item.type === "bool") {
      return (
        <TxCheckbox
          label={item.label === item.name ? t("On") : item.label}
          checked={Boolean(value)}
          onCheckedChange={next => onParam(item.name, next)}
        />
      );
    }
    if (item.type === "choice") {
      return (
        <PropertySelect
          aria-label={presetText(item.label)}
          value={onRange && ranges?.[item.name] === EVERY ? EVERY : JSON.stringify(value)}
          onChange={event => {
            if (event.target.value === EVERY) { onRange?.(item.name, EVERY); return; }
            onRange?.(item.name, null);
            onParam(item.name, JSON.parse(event.target.value));
          }}
        >
          {(item.options ?? []).map(option => (
            <option key={JSON.stringify(option.value)} value={JSON.stringify(option.value)}>{presetText(option.label)}</option>
          ))}
          {onRange && <option value={EVERY}>{t("Each (sweep)")}</option>}
        </PropertySelect>
      );
    }
    if (item.type === "table" || item.type === "pick") {
      return <CodeSetting item={item} value={value} change={next => onParam(item.name, next)} />;
    }
    if (item.type === "library") {
      const items = (library ?? []).filter(entry => !item.kinds?.length || item.kinds.includes(entry.kind));
      const current = typeof value === "string" ? value : (value as unknown as { name?: string } | null)?.name ?? "";
      return (
        <PropertySelect
          aria-label={item.label}
          value={current}
          onChange={event => onParam(item.name, event.target.value)}
        >
          <option value="">{t("None")}</option>
          {items.map(entry => <option key={entry.itemId} value={entry.name}>{entry.name}</option>)}
        </PropertySelect>
      );
    }
    return (
      <PropertyInput
        aria-label={presetText(item.label)}
        value={typeof value === "object" && value !== null ? JSON.stringify(value) : String(value ?? "")}
        onChange={event => onParam(item.name, event.target.value)}
      />
    );
  };

  return (
    <>
      <TxParamLayer title={t("Strategy parameters")} changed={codeChanged} />
      {combinations !== undefined && combinations > 1 && (
        <div className="sv-combos">{t("{combinations} combinations in sweep", { combinations })}</div>
      )}
      {errors.map((error, index) => (
        <TxButton
          key={index}
          variant="quiet"
          size="sm"
          className="fx-paramerror"
          onClick={() => error.line && onLine(error.file, error.line)}
        >
          <TxIcon name="alert" /><span>{error.message}</span>
        </TxButton>
      ))}
      <div className="tx-params-group">
        {visibleParameters.map(item =>
          item.type === "bool" && onRange ? (
            <Row
              key={item.name}
              id={`param:${item.name}`}
              label={paramLabel(item).label}
              changed={changed.has(`param:${item.name}`)}
              onRevert={() => { onRange(item.name, null); onParam(item.name, base?.settings.params[item.name] ?? item.default); }}
              hint={item.help ?? undefined}
            >
              <PropertySelect
                aria-label={paramLabel(item).label}
                value={ranges?.[item.name] === EVERY ? "both" : Boolean(params[item.name] ?? item.default) ? "on" : "off"}
                onChange={event => {
                  const next = event.target.value;
                  if (next === "both") { onRange(item.name, EVERY); return; }
                  onRange(item.name, null);
                  onParam(item.name, next === "on");
                }}
              >
                <option value="on">{t("On")}</option>
                <option value="off">{t("Off")}</option>
                <option value="both">{t("Both (sweep)")}</option>
              </PropertySelect>
            </Row>
          ) : item.type === "bool" ? (
            <Check
              key={item.name}
              label={item.label}
              checked={Boolean(params[item.name] ?? item.default)}
              changed={changed.has(`param:${item.name}`)}
              onRevert={() => onParam(item.name, base?.settings.params[item.name] ?? item.default)}
              onChange={next => onParam(item.name, next)}
            />
          ) : (
            <Row
              key={item.name}
              id={`param:${item.name}`}
              label={paramLabel(item).label}
              changed={changed.has(`param:${item.name}`)}
              onRevert={() => { onRange?.(item.name, null); onParam(item.name, base?.settings.params[item.name] ?? item.default); }}
              hint={item.help ? presetText(item.help) : t("q.param(\"{name}\")", { name: item.name })}
            >
              {codeField(item)}
            </Row>
          ),
        )}
      </div>
      {!parameters.length && !errors.length && <div className="fx-paramnone">{t("No declared parameters")}</div>}

      {walk && onWalk && combinations !== undefined && combinations > 1 && (() => {
        const unit: WalkUnit = walk.unit ?? "month";
        const unitLabel = unit === "hour" ? t.c("unit", "h") : unit === "day" ? t.c("unit", "d") : unit === "week" ? t.c("unit", "wk") : t.c("unit", "mo");
        return (
          <>
            <TxParamLayer title={t("Walk-forward")} />
            <div className="tx-params-group">
              <Row id="walk:type" label={t("Window type")} changed={false}>
                <PropertySelect aria-label={t("Window type")} value={walk.windowType} onChange={event => onWalk({ windowType: event.target.value as "anchored" | "rolling" })}>
                  <option value="rolling">{t("Rolling")}</option>
                  <option value="anchored">{t("Anchored")}</option>
                </PropertySelect>
              </Row>
              <Row id="walk:unit" label={t("Window unit")} changed={false}>
                <PropertySelect aria-label={t("Window unit")} value={unit} onChange={event => onWalk({ unit: event.target.value as WalkUnit })}>
                  {wfUnits.includes("hour") && <option value="hour">{t("Hours")}</option>}
                  {wfUnits.includes("day") && <option value="day">{t("Days")}</option>}
                  {wfUnits.includes("week") && <option value="week">{t("Weeks")}</option>}
                  {wfUnits.includes("month") && <option value="month">{t("Months")}</option>}
                </PropertySelect>
              </Row>
              <Row id="walk:pickOn" label={t("Train window")} changed={false}>
                <NumberBox label={t("Train window")} value={walk.pickOn} unit={unitLabel} integer min={1} onValue={next => next !== null && onWalk({ pickOn: next })} />
              </Row>
              <Row id="walk:trade" label={t("Test window")} changed={false}>
                <NumberBox label={t("Test window")} value={walk.trade} unit={unitLabel} integer min={1} onValue={next => next !== null && onWalk({ trade: next })} />
              </Row>
              <Row id="walk:warmupDuration" label={t("Warmup duration")} changed={false} hint={t("Optional time-based warmup such as 24h or 7d")}>
                <PropertyInput
                  aria-label={t("Warmup duration")}
                  value={walk.warmupDuration ?? ""}
                  placeholder="24h, 7d"
                  onChange={event => onWalk({ warmupDuration: event.target.value })}
                />
              </Row>
              <Row id="walk:pickBy" label={t("Pick by")} changed={false}>
                <PropertySelect aria-label={t("Pick by")} value={walk.pickBy} onChange={event => onWalk({ pickBy: event.target.value as "sharpe" | "cagr" | "calmar" })}>
                  <option value="sharpe">{t("Sharpe")}</option>
                  <option value="cagr">{t("CAGR")}</option>
                  <option value="calmar">{t("Calmar")}</option>
                </PropertySelect>
              </Row>
            </div>
            <p className="sv-walknote">{t("Re-picks from the ranges above across {combinations} combinations per window", { combinations })}</p>
          </>
        );
      })()}
    </>
  );
}

export function LinkedSnapshotsSection({
  refs,
  onSwitchRef,
  onOpenLibraryVersion,
}: {
  refs: ObjectRef[];
  onSwitchRef(fromVersionId: string, toVersionId: string): void;
  onOpenLibraryVersion(versionId: string): void;
}) {
  if (!refs.length) return null;
  return (
    <>
      <TxParamLayer title={t("Linked snapshots")} />
      <div className="qx-refs-list">
        {refs.map(ref => {
          const hasNewer = Boolean(ref.latestVersionId && ref.latestVersionId !== ref.versionId && (ref.latestVersion ?? 0) > ref.version);
          return (
            <div key={`${ref.param ?? ref.name ?? ref.itemId}:${ref.versionId}`} className="qx-ref-row">
              <div className="qx-ref-head">
                <TxButton variant="quiet" size="sm" className="qx-ref-name" onClick={() => onOpenLibraryVersion(ref.versionId)}>
                  {ref.itemName ?? ref.name ?? ref.itemId}
                </TxButton>
                <span className="qx-ref-ver tx-num">v{ref.version}</span>
              </div>
              {hasNewer && ref.latestVersionId && (
                <div className="qx-ref-upgrade">
                  <span className="fx-attn">{t("Newer snapshot v{version} available", { version: ref.latestVersion ?? "" })}</span>
                  <TxButton size="sm" variant="quiet" onClick={() => onSwitchRef(ref.versionId, ref.latestVersionId!)}>
                    {t("Switch to v{version}", { version: ref.latestVersion ?? "" })}
                  </TxButton>
                </div>
              )}
            </div>
          );
        })}
      </div>
    </>
  );
}
