import { useMemo, useState } from "react";
import { t } from "../../i18n";
import { useProjection } from "../../shared/projection";
import { validationApi } from "./api";
import type { ModuleContext } from "@talyx/sdk";
import type { StrategyWork, VerifyOnTicksResult } from "../api";
import { SweepView } from "./SweepView";
import { WalkView } from "./WalkView";
import type { SweepAxis, SweepCase } from "./types";

export function ValidationPane({ctx, runId, state, kind, selectedCell, preview, pending, expanding, verifying, verifyingWalk, tickVerification, canVerifyTicks, verifyTicksDisabledReason, onSelect, onGenerate, onVerifyTicks,
  onApply, onRunValues, onOpenCellResults, onInspectCell, onWiden}: {
  ctx: ModuleContext;
  runId: string;
  state: string;
  kind: "sweep" | "walk_forward";
  selectedCell: number | null;
  preview: StrategyWork | null;
  pending: boolean;
  expanding: number | null;
  verifying?: number | null;
  verifyingWalk?: boolean;
  tickVerification?: VerifyOnTicksResult | null;
  canVerifyTicks?: boolean;
  verifyTicksDisabledReason?: string | null;
  onSelect(cell: SweepCase): void;
  onGenerate(cell: number): void;
  onVerifyTicks?(cell: number | null): void;
  onApply?(cell: SweepCase): void;
  onRunValues?(cell: SweepCase): void;
  onOpenCellResults?(cell: number): void;
  onInspectCell?(cell: number): void;
  onWiden?(axis: SweepAxis, end: "smallest" | "largest"): void;
}) {
  const [failed, setFailed] = useState<number | null>(null);
  const api = useMemo(() => validationApi(ctx), [ctx]);
  const {value, error} = useProjection(state === "completed" ? runId : "",
    () => kind === "walk_forward" ? api.walkForward(runId, state) : api.sweep(runId, state));
  if (error) return <p className="sv-why" role="alert">{error}</p>;
  if (!value) return <p className="sv-why" role="status">
    {state === "cancelled" || state === "interrupted" ? t("This run has no Results yet.")
      : kind === "walk_forward" ? t("Reading the walk-forward…") : t("Reading the sweep…")}
  </p>;
  if (kind === "walk_forward") {
    return (
      <WalkView
        detail={value}
        verifying={Boolean(verifyingWalk)}
        tickVerification={tickVerification}
        canVerifyTicks={canVerifyTicks}
        verifyTicksDisabledReason={verifyTicksDisabledReason}
        onVerifyTicks={onVerifyTicks ? () => onVerifyTicks(null) : undefined}
      />
    );
  }

  const cases = value.cases.map(row => row.index === selectedCell ? {...row, reportBuilt: Boolean(preview)} : row);
  return <SweepView
    detail={{...value, cases, selected: selectedCell ?? failed, viewed: selectedCell ?? failed,
      figures: {...value.figures, preview: preview?.figures?.equity}}}
    expanding={expanding}
    verifying={verifying}
    tickVerification={tickVerification}
    canVerifyTicks={canVerifyTicks}
    verifyTicksDisabledReason={verifyTicksDisabledReason}
    pending={pending}
    onCell={index => {
      const row = cases.find(item => item.index === index)!;
      setFailed(row.state === "completed" ? null : index);
      onSelect(row);
    }}
    onGenerate={onGenerate}
    onVerifyTicks={onVerifyTicks ? cell => onVerifyTicks(cell) : undefined}
    onUse={onApply && (index => onApply(cases.find(row => row.index === index)!))}
    onRunCell={onRunValues && (index => onRunValues(cases.find(row => row.index === index)!))}
    onOpenResults={onOpenCellResults}
    onInspect={onInspectCell}
    onWiden={onWiden}
  />;
}
