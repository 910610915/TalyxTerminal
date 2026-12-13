/* Plain-text representative run cell and UTC timestamp formatter for Quant object tables. */
import { intlLocale } from "@talyx/sdk";
import { t } from "../i18n";
import type { ObjectRow } from "../objects";

const two = (value: number) => String(value).padStart(2, "0");

/** When an object last changed in UTC: "today 08:12 UTC", "Nov 3, 18:20 UTC" within six days, else "Jun 30, 2025". */
export function whenText(ms: number, now = Date.now()): string {
  const day = new Date(ms);
  const clock = `${two(day.getUTCHours())}:${two(day.getUTCMinutes())} UTC`;
  if (day.toISOString().slice(0, 10) === new Date(now).toISOString().slice(0, 10)) {
    return t("today {clock}", { clock });
  }
  if (now - ms < 6 * 86_400_000) {
    return `${day.toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", day: "numeric" })}, ${clock}`;
  }
  return day.toLocaleDateString(intlLocale(), { timeZone: "UTC", month: "short", day: "numeric", year: "numeric" });
}

/** Plain-text representative run label (no bordered tags, no status dots, no decorative icons). */
export function RepCell({ o }: { o: ObjectRow }) {
  const rep = o.representative;
  if (o.kind === "notebook") return <span className="qv-objects-dim">{o.reads ?? "—"}</span>;
  if (rep.how === "none") {
    if ((o.runsCount ?? 0) === 0 && !rep.note) {
      return <span className="qv-objects-dim">{t("Not run yet")}</span>;
    }
    return (
      <span>
        <span className="qv-objects-fix">{t("No successful run")}</span>
        {rep.note ? (
          <>
            {" "}
            <span className="qv-objects-dim qv-objects-why" title={rep.note}>
              {rep.note}
            </span>
          </>
        ) : null}
      </span>
    );
  }
  return (
    <span className="qv-objects-rep">
      <span className="tx-num">{rep.number !== null ? `#${rep.number}` : ""}</span>
      {rep.version && <span className="tx-num qv-objects-ver">{rep.version}</span>}
      {rep.how === "published" ? (
        <span className="qv-objects-dim">{t("published")}</span>
      ) : rep.how === "starred" ? (
        <span className="qv-objects-dim">{t("starred")}</span>
      ) : null}
    </span>
  );
}
