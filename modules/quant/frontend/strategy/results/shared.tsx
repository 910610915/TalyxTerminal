/* Shared formatting and layout primitives for Strategy Results sections. */
import type { ReactNode } from "react";
import { t } from "../../i18n";
import { dayText, mdy, nf, sgn, toneClassFor } from "../../shared/format";
import { ReportFigure, ReportNotice } from "../../shared/ReportPrimitives";
import { TxRegionHead } from "../../ui";
import type { Figure, Stats } from "../api";

export interface ComparedRun {
  runId: string;
  number: number;
  label: string;
  stats: Stats | null;
  rows?: Record<string, number | null>;
  against?: Record<string, number | null>;
  tradeStats?: Record<string, any>;
  whatDiffers?: string[];
}

export interface Stretch {
  n?: number;
  label?: string;
  from: number;
  to: number;
}

export function Why({ text }: { text: string }) {
  return <ReportNotice>{text}</ReportNotice>;
}

export function Fig({ fig, why, label, size }: { fig?: Figure | null; why?: string; label: string; size?: "s" | "l" | "m" | "dd" }) {
  if (!fig) return <Why text={why ?? t("This chart was not built")} />;
  if ("unavailable" in fig) return <Why text={t("{label} could not be drawn: {unavailable}", { label, unavailable: fig.unavailable })} />;
  return <ReportFigure figure={fig} ariaLabel={label} size={size} empty={why ?? t("This chart was not built")} />;
}

export function Block({ title, sub, children }: { title: string; sub?: string; children: ReactNode }) {
  return <div className="qx-block"><TxRegionHead title={title} sub={sub} />{children}</div>;
}

export function Grid({ head, rows, left = [0] }: { head: ReactNode[]; rows: ReactNode[][]; left?: number[] }) {
  return (
    <div className="fx-rtable">
      <table className="fx-g">
        {head.length > 0 && (
          <thead>
            <tr>{head.map((item, index) => <th key={index} className={left.includes(index) ? "l" : undefined}>{item}</th>)}</tr>
          </thead>
        )}
        <tbody>
          {rows.map((row, index) => (
            <tr key={index}>
              {row.map((cell, at) => <td key={at} className={left.includes(at) ? "l" : undefined}>{cell}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function Sec({ title, sub, children }: { title: string; sub?: string; children: ReactNode }) {
  return <section className="qx-sec"><TxRegionHead title={title} sub={sub} />{children}</section>;
}

export const num = (value: number | null | undefined, digits = 2) => (value == null ? "—" : nf(value, digits));

export const sgnCell = (value: number | null | undefined, digits = 0, unit = "") => {
  if (value == null) return "—";
  const text = sgn(value, digits);
  return <span className={toneClassFor(value, text)}>{text}{unit}</span>;
};

export const dataToText = (value: unknown): string =>
  typeof value === "number"
    ? mdy(value)
    : typeof value === "string" && /^\d{4}-\d{2}-\d{2}/.test(value)
      ? dayText(value.slice(0, 10))
      : "";

export const day = (value: unknown): string | undefined =>
  typeof value === "string" && /^\d{4}-\d{2}-\d{2}/.test(value)
    ? dayText(value.slice(0, 10))
    : typeof value === "string"
      ? value
      : undefined;

export function formatOrderPrice(price: number): string {
  const abs = Math.abs(price);
  if (abs === 0) return nf(0, 2);
  if (abs >= 1000) return nf(price, 2);
  if (abs >= 10) return Math.abs(price - Math.round(price * 100) / 100) > 1e-6 ? nf(price, 4) : nf(price, 2);
  if (abs >= 0.1) return nf(price, 5);
  return nf(price, 6);
}
