/* Shared backend-capability-driven option selector list (used by Strategy and Signal timeframe & stream pickers).
   Unavailable options render greyed out (disabled + data-disabled="true") with hover/tooltip explanation. */
import { TxButton, TxTooltip } from "@talyx/sdk";

export interface CapabilityOption {
  id: string;
  enabled: boolean;
  disabled?: boolean;
  reason: string | null;
  subMinute?: boolean;
}

export function isCapabilityOptionEnabled(option: Pick<CapabilityOption, "enabled" | "disabled">): boolean {
  if (typeof option.disabled === "boolean") {
    return !option.disabled && option.enabled !== false;
  }
  return option.enabled !== false;
}

export function CapabilityOptionRow({
  text,
  enabled,
  selected,
  busy = false,
  reason,
  onSelect,
}: {
  text: string;
  enabled: boolean;
  selected: boolean;
  busy?: boolean;
  reason: string | null | undefined;
  onSelect(): void;
}) {
  const tip = !enabled && reason ? reason : undefined;
  const row = (
    <div className="qd-opt-row" data-disabled={!enabled ? "true" : undefined} title={tip}>
      <TxButton
        size="sm"
        variant="row"
        disabled={busy || !enabled}
        aria-pressed={selected}
        title={tip}
        onClick={onSelect}
      >
        <span className="qd-opt-label" data-disabled={!enabled ? "true" : undefined}>{text}</span>
      </TxButton>
    </div>
  );
  return tip ? <TxTooltip label={tip}>{row}</TxTooltip> : row;
}

export function CapabilityOptionList({
  options,
  selectedId,
  busy = false,
  blockedReason,
  formatLabel,
  onSelect,
}: {
  options: readonly CapabilityOption[];
  selectedId: string | null | undefined;
  busy?: boolean;
  blockedReason?: string | null;
  formatLabel(option: CapabilityOption): string;
  onSelect(option: CapabilityOption): void;
}) {
  return (
    <>
      {options.map(opt => {
        const enabled = !blockedReason && isCapabilityOptionEnabled(opt);
        const reason = blockedReason || opt.reason;
        return (
          <CapabilityOptionRow
            key={opt.id}
            text={formatLabel(opt)}
            enabled={enabled}
            selected={selectedId === opt.id}
            busy={busy}
            reason={reason}
            onSelect={() => onSelect(opt)}
          />
        );
      })}
    </>
  );
}
