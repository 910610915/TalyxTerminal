/* Market session clocks and status helpers for the Market board. */
import { t } from "../i18n";
import type { BoardInstrument, MarketCode, Session } from "./types";

export type { Session };

export const SESSION: Record<MarketCode, Session> = {
  CN: { T: 240, labels: ["09:30", "11:30 / 13:00", "15:00"], mid: 120 },
  HK: { T: 330, labels: ["09:30", "12:00 / 13:00", "16:00"], mid: 150 },
  US: { T: 390, labels: ["09:30", "", "16:00"] },
  TW: { T: 270, labels: ["09:00", "11:15", "13:30"] },
  CR: { T: 288, labels: ["−24h", "−12h", ""], roll: true, mid: 144 },
  FX: { T: 288, labels: ["−24h", "−12h", ""], roll: true, mid: 144 },
};

export const sessionOf = (r: BoardInstrument): Session => r.session ?? SESSION[r.market] ?? SESSION.US;
export const halted = (r: BoardInstrument): boolean => Boolean(r.halted);
export const closed = (r: BoardInstrument): boolean => Boolean(r.closed || sessionOf(r).shut);

export function closedLabel(r: BoardInstrument): string {
  const shut = sessionOf(r).shut;
  if (shut) return `${t("Closed")} · ${shut}`;
  if (r.market === "CN") return `${t("Closed")} · 15:00 CST`;
  if (r.market === "HK") return `${t("Closed")} · 16:00 HKT`;
  if (r.market === "US") return `${t("Closed")} · 16:00 ET`;
  if (r.market === "TW") return `${t("Closed")} · 13:30 TST`;
  return t("Closed");
}
