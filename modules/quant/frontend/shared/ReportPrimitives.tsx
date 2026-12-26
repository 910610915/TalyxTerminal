/* Shared report UI primitives used across Strategy, Signal, and Allocation Results views.
   Covers truly common solid-surface card, chart figure box, notice banner, and key-value table primitives. */
import type { ReactNode } from "react";
import { Plot, type PlotFigure, type PlotPoint } from "../chart/Plot";
import { TxRegionHead } from "../ui";
import { toneClass } from "./format";

export function ReportNotice({ children, className }: { children: ReactNode; className?: string }) {
  return <p className={className ? `fx-why ${className}` : "fx-why"} role="status">{children}</p>;
}

export function ReportFigure({
  figure,
  ariaLabel,
  empty,
  size = "m",
  onPoint,
  className,
}: {
  figure: PlotFigure | null | undefined;
  ariaLabel: string;
  empty: ReactNode;
  size?: "s" | "m" | "l" | "dd";
  onPoint?(point: PlotPoint): void;
  className?: string;
}) {
  if (!figure) return <ReportNotice>{empty}</ReportNotice>;
  return (
    <div className={className ? `fx-rch ${className}` : "fx-rch"} data-size={size}>
      <Plot figure={figure} ariaLabel={ariaLabel} onPoint={onPoint} />
    </div>
  );
}

export function ReportCard({
  title,
  sub,
  actions,
  className = "qr-card",
  bodyClassName = "qr-card-pad",
  children,
}: {
  title: string;
  sub?: string;
  actions?: ReactNode;
  className?: string;
  bodyClassName?: string;
  children: ReactNode;
}) {
  return (
    <section className={className}>
      <TxRegionHead title={title} sub={sub}>{actions}</TxRegionHead>
      <div className={bodyClassName}>{children}</div>
    </section>
  );
}

export function KeyValueTable({
  rows,
  headers,
  empty,
  className,
  valueAlign = "right",
}: {
  rows: readonly [ReactNode, ReactNode][];
  headers?: [string, string];
  empty?: ReactNode;
  className?: string;
  valueAlign?: "left" | "right";
}) {
  if (!rows.length) {
    return empty ? <p className="fx-empty">{empty}</p> : null;
  }
  return (
    <div className={className ? `fx-rtable ${className}` : "fx-rtable"}>
      <table className="fx-g">
        {headers && (
          <thead>
            <tr>
              <th className="l">{headers[0]}</th>
              <th className={valueAlign === "left" ? "l" : undefined}>{headers[1]}</th>
            </tr>
          </thead>
        )}
        <tbody>
          {rows.map(([key, value], idx) => (
            <tr key={idx}>
              <td className="l fx-t3">{key}</td>
              <td className={valueAlign === "left" ? "l" : undefined}>{value}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function SignedCell({
  value,
  format,
}: {
  value: number | null | undefined;
  format(n: number): string;
}) {
  return <td className={toneClass(value)}>{value != null ? format(value) : "—"}</td>;
}
