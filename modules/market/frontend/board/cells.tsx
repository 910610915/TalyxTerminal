/* Shared cells & sector/category ranking table for the Market board. */
import { TxTable, TxTd, TxTh } from "@talyx/sdk";
import { t } from "../i18n";
import { dir, pct } from "./format";
import type { BoardInstrument } from "./types";

/** Format display code cleanly: strip leading '^' (Yahoo indices) and preserve full HK (5-digit .HK) and TW (.TW/.TWO) suffixes. */
export function formatDisplayCode(rawCode: string | null | undefined, market?: string): string {
  const raw = (rawCode ?? "").trim();
  if (!raw) return "";
  const afterColon = raw.includes(":") ? raw.slice(raw.indexOf(":") + 1) : raw;
  const cleaned = afterColon.replace(/^\^+/, "");
  if (!cleaned) return "";
  const upper = cleaned.toUpperCase();
  if (market === "HK" || upper.endsWith(".HK")) {
    const stem = upper.endsWith(".HK") ? upper.slice(0, -3) : upper;
    if (/^\d{1,5}$/.test(stem)) {
      return `${stem.padStart(5, "0")}.HK`;
    }
    return upper.endsWith(".HK") ? upper : cleaned;
  }
  if (market === "TW" || upper.endsWith(".TW") || upper.endsWith(".TWO")) {
    if (upper.endsWith(".TW") || upper.endsWith(".TWO")) return upper;
    return cleaned;
  }
  return cleaned.split(".")[0] ?? cleaned;
}

/** Compute deduplicated primary and secondary labels for an instrument cell (prevents e.g. "BTCUSDT BTCUSDT"). */
export function resolveInstLabels(r: Pick<BoardInstrument, "name" | "code" | "sym" | "crypto" | "noCode" | "market"> & { venue?: string }): {
  primary: string;
  secondary: string | null;
  monoPrimary: boolean;
  codeSecondary: boolean;
} {
  if (r.sym || r.crypto) {
    const rawCode = formatDisplayCode(r.code, r.market) || r.code;
    const primary = (r.crypto ? r.name : rawCode) || rawCode || r.name;
    const candidate = r.crypto ? (r.venue || rawCode) : r.name;
    const secondary = candidate && candidate.trim().toLowerCase() !== primary.trim().toLowerCase()
      ? candidate
      : null;
    return { primary, secondary, monoPrimary: true, codeSecondary: false };
  }
  const codeText = !r.noCode ? formatDisplayCode(r.code, r.market) : "";
  const primary = r.name || codeText;
  const secondary = codeText && codeText.trim().toLowerCase() !== primary.trim().toLowerCase()
    ? codeText
    : null;
  return { primary, secondary, monoPrimary: false, codeSecondary: Boolean(secondary) };
}

export function InstCell({ r }: { r: BoardInstrument & { venue?: string } }) {
  const { primary, secondary, monoPrimary, codeSecondary } = resolveInstLabels(r);
  return <div className="mkb-inst" data-sym={monoPrimary ? "" : undefined} title={secondary ? `${primary} · ${secondary}` : primary}>
    <b>{primary}</b>
    {secondary && <span className={codeSecondary ? "mkb-num mkb-inst-code" : undefined}>{secondary}</span>}
  </div>;
}

export interface RankRow {
  name: string;
  pct: number;
  leader?: { name: string; code?: string; pct?: number | null } | null;
  group?: string;
}

export function RankTable({ head, rows, picked, onPick, mono, loading = false }: {
  head: [string, string, string];
  rows: RankRow[];
  picked: string | null;
  onPick: (row: RankRow) => void;
  mono?: boolean;
  loading?: boolean;
}) {
  return <div className="mkb-sectors">
    <TxTable className="mkb-side" stickyHead>
      <thead><tr><TxTh>{head[0]}</TxTh><TxTh numeric sort="descending">{head[1]}</TxTh><TxTh>{head[2]}</TxTh><TxTh numeric /></tr></thead>
      <tbody>{rows.length === 0 && loading
        ? <tr><TxTd colSpan={4} className="mkb-asof">{t("Loading…")}</TxTd></tr>
        : rows.map(s => <tr key={s.name}>
          <TxTd title={s.name}>{s.name}</TxTd>
          <TxTd numeric className={dir(s.pct)}>{pct(s.pct)}</TxTd>
          {s.leader
            ? <TxTd className="q" data-pick="" data-on={picked === s.leader.name ? "" : undefined} onClick={() => onPick(s)}>
              {mono ? <span className="mkb-num">{s.leader.name}</span> : s.leader.name}
            </TxTd>
            : <TxTd className="q">–</TxTd>}
          <TxTd numeric className={s.leader?.pct != null ? dir(s.leader.pct) : "q"}>
            {s.leader?.pct != null ? pct(s.leader.pct) : ""}
          </TxTd>
        </tr>)}</tbody>
    </TxTable>
  </div>;
}
