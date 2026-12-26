import { t } from "../i18n";
/* A TradingView picker list: grouped rows (groups fold), the current one marked, a star on each row to pin it. Used by
   the timeframe and chart type menus. */
import { useState, type ReactNode } from "react";
import { TxButton, TxIcon, TxIconButton, TxTooltip } from "@talyx/sdk";

export interface StarRow {
  id: string;
  label: string;
  glyph?: ReactNode;
  starred: boolean;
  removable?: boolean;
  disabled?: boolean;
  disabledReason?: string;
  disabledHint?: string;
}

export interface StarGroup {
  name: string | null;
  disabledHint?: string;
  disabledReason?: string;
  rows: StarRow[];
}

export function StarList({ groups, current, onPick, onStar, onRemove, matchId }: {
  groups: StarGroup[];
  current: string;
  onPick(id: string): void;
  onStar(id: string): void;
  onRemove?(id: string): void;
  matchId?(rowId: string, current: string): boolean;
}) {
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  const isCurrent = (rowId: string) => (matchId ? matchId(rowId, current) : rowId === current);
  return <div className="chart-starlist" role="listbox">
    {groups.map((group, index) => <div key={index} className="chart-starlist-group">
      {group.name && <TxButton variant="row" size="sm" className="chart-starlist-head" aria-expanded={!folded[group.name]}
        title={group.disabledReason}
        onClick={() => setFolded({ ...folded, [group.name!]: !folded[group.name!] })}>
        <span className="chart-starlist-head-name">{group.name}</span>
        {group.disabledHint && <span className="chart-starlist-head-meta">{group.disabledHint}</span>}
        <TxIcon name={folded[group.name] ? "chevron" : "chevron-down"} />
      </TxButton>}
      {!(group.name && folded[group.name]) && group.rows.map(row => {
        const reason = row.disabled && row.disabledReason ? row.disabledReason : undefined;
        const rowNode = (
          <div
            key={row.id}
            className="chart-starlist-row"
            data-starred={row.starred ? "true" : "false"}
            data-disabled={row.disabled ? "true" : undefined}
            title={reason}
          >
            <TxButton
              variant="row"
              size="sm"
              role="option"
              aria-selected={isCurrent(row.id)}
              aria-disabled={row.disabled || undefined}
              disabled={row.disabled}
              title={reason}
              onClick={() => { if (!row.disabled) onPick(row.id); }}
            >
              {row.glyph}
              <span className="chart-starlist-label">{row.label}</span>
              {row.disabled && row.disabledHint && <span className="chart-starlist-hint">{row.disabledHint}</span>}
            </TxButton>
            {row.removable && onRemove && (
              <TxIconButton
                size="sm"
                icon="close"
                className="chart-starlist-remove"
                label={t("Remove custom interval")}
                onClick={() => onRemove(row.id)}
              />
            )}
            {!row.disabled && (
              <TxIconButton
                size="sm"
                icon="star"
                className="chart-starlist-star"
                label={row.starred ? t("Remove from favorites") : t("Add to favorites")}
                tone="default"
                onClick={() => onStar(row.id)}
              />
            )}
          </div>
        );
        return reason ? <TxTooltip key={row.id} label={reason}>{rowNode}</TxTooltip> : rowNode;
      })}
    </div>)}
  </div>;
}
