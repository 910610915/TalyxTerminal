/** Banner shown when a notebook was created from a run (`create_object(kind="notebook", fromRun=...)`).
 *  Global Holdout (`heldOutFrom`) has been removed. */
import { t } from "../i18n";
import { TxButton, TxIcon } from "@talyx/sdk";
import { TxSpacer } from "../ui";
import { hm, md, my } from "../shared/format";
import "./notebook.css";

/** When the run was made, in UTC as every time in Quant. */
export const madeWhen = (when: Date) => `${md(when)}, ${hm(when)} UTC`;

export interface OpenedFrom {
  objectId?: string;
  runId: string;
  cell?: number | null;
  cellLabel?: string | null;
  objectName?: string;
  number?: number;
  deleted?: boolean;
  kind?: string;
  at?: number;
  dataFrom?: number;
  dataTo?: number;
}

export function RunBand({ from, onOpen }: { from: OpenedFrom; onOpen(): void }) {
  const when = from.at === undefined ? null : new Date(from.at);
  const period =
    from.dataFrom !== undefined && from.dataTo !== undefined
      ? `${my(new Date(from.dataFrom))} – ${my(new Date(from.dataTo))}`
      : null;

  return (
    <div className="qv-notebook-band">
      <TxIcon name="flask" />
      <span>
        {t.rich("Opened from {objectName}", { objectName: <b>{from.objectName ?? t("a run")}</b> })}
        {from.kind === undefined ? "" : ` · ${from.kind}`}
        {from.number === undefined ? "" : <>{t.rich(" · run {number}", { number: <b>#{from.number}</b> })}</>}
        {from.cellLabel
          ? ` · ${from.cellLabel}`
          : from.cell !== undefined && from.cell !== null
            ? ` · ${t("Combination #{cell}", { cell: from.cell })}`
            : ""}
        {when === null ? "" : `, ${madeWhen(when)}`}
      </span>
      {period !== null && (
        <>
          <span className="qv-notebook-sep" />
          <span>{period}</span>
        </>
      )}
      {from.dataTo !== undefined && (
        <>
          <span className="qv-notebook-sep" />
          <span>{t.rich("data to {dataTo}", { dataTo: <b>{md(new Date(from.dataTo))}</b> })}</span>
        </>
      )}
      <TxSpacer />
      {from.deleted ? (
        <span>
          {from.number === undefined
            ? t("Run was deleted")
            : t("Run #{number} was deleted", { number: from.number })}
        </span>
      ) : from.runId ? (
        <TxButton variant="quiet" size="sm" onClick={onOpen}>
          {t("Open the run")}
        </TxButton>
      ) : null}
    </div>
  );
}
