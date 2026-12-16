/** Extract selected notebook cells into a formal research object (`signal`, `allocation`, or `strategy`).
 *  Removes legacy `factor`, `model`, and `heldOutFrom`, and displays `notTaken` cleanly. */
import { t } from "../i18n";
import { useEffect, useRef, useState } from "react";
import { TxButton, TxInput, TxSegmented, TxSheet } from "@talyx/sdk";
import { mdy } from "../shared/format";
import type { ExtractKind, ExtractPreview } from "../notebook";
import "./notebook.css";

const day = (value: string | null | undefined, fallback: string) =>
  !value
    ? fallback
    : /^\d{4}-\d{2}-\d{2}/.test(value)
      ? mdy(new Date(`${value.slice(0, 10)}T00:00:00Z`))
      : value;

export const EXTRACT_KINDS: readonly ExtractKind[] = ["signal", "allocation", "strategy"];

export function ExtractSheet({
  open,
  count,
  total,
  kind,
  onKind,
  preview,
  failure,
  busy = false,
  onClose,
  onCreate,
}: {
  open: boolean;
  count: number;
  total: number;
  kind: ExtractKind;
  onKind(kind: ExtractKind): void;
  preview: ExtractPreview | null;
  failure: string | null;
  busy?: boolean;
  onClose(): void;
  onCreate(name: string): void;
}) {
  const [name, setName] = useState("");
  const [asked, setAsked] = useState(false);
  const field = useRef<HTMLInputElement>(null);

  const kindLabels: Record<ExtractKind, string> = {
    signal: t("Signal"),
    allocation: t("Allocation"),
    strategy: t("Strategy"),
  };

  useEffect(() => {
    if (open) {
      setName(current => current || t("From notebook"));
      setAsked(false);
    }
  }, [open]);

  const canCreate = preview !== null && preview.valid !== false && !busy;

  const create = () => {
    if (!canCreate) return;
    if (name.trim()) onCreate(name.trim());
    else {
      setAsked(true);
      field.current?.focus();
    }
  };

  const data = preview?.data;
  const hasDataSettings =
    Boolean(
      data
      && (data.list
        || data.index
        || (Array.isArray(data.symbols) && data.symbols.length > 0)
        || data.timeframe
        || data.start
        || data.end),
    )
    || Boolean(preview && (preview.libraryReads.length > 0 || preview.runs.length > 0));

  const displayKind = kindLabels[kind] ?? kind;

  return (
    <TxSheet
      open={open}
      onOpenChange={value => {
        if (!value) onClose();
      }}
      title={
        count === 1
          ? t("Extract to new object · {count} cell", { count })
          : t("Extract to new object · {count} cells", { count })
      }
      footer={
        <div className="qv-notebook-footer">
          <span className="qv-notebook-dim">{t("Enter creates")}</span>
          <span className="qv-notebook-footgap" />
          <TxButton size="sm" onClick={onClose}>
            {t("Cancel")}
          </TxButton>
          {preview !== null && (
            <TxButton variant="primary" size="sm" disabled={!canCreate} loading={busy} onClick={create}>
              {t("Create {kind}", { kind: displayKind.toLowerCase() })}
            </TxButton>
          )}
        </div>
      }
    >
      <dl className="qv-notebook-kv qv-notebook-sheetkv">
        <dt>{t("Kind")}</dt>
        <dd>
          <TxSegmented
            value={kind}
            onChange={value => onKind(value as ExtractKind)}
            options={EXTRACT_KINDS.map(value => ({ value, label: kindLabels[value] }))}
            label={t("Kind")}
          />
        </dd>
        <dt>{t("Name")}</dt>
        <dd>
          <TxInput
            ref={field}
            autoFocus
            onFocus={event => event.currentTarget.select()}
            value={name}
            aria-invalid={(asked && !name.trim()) || undefined}
            onChange={event => setName(event.target.value)}
            onKeyDown={event => {
              if (event.key === "Enter") create();
            }}
          />
        </dd>
      </dl>

      {failure !== null && (
        <p className="qv-notebook-failure" role="alert">
          {failure}
        </p>
      )}

      {preview !== null && (
        <>
          <h4 className="qv-notebook-sheeth">{t("Code for the new project")}</h4>
          <pre className="qv-notebook-pre">{preview.code}</pre>

          {preview.conflicts.map((issue, index) => (
            <p key={index} className="qv-notebook-failure" role="alert">{issue}</p>
          ))}
          {preview.parameters.length > 0 && <dl className="qv-notebook-kv">
            <dt>{t("Parameters")}</dt>
            <dd>{preview.parameters.map(item => item.name + " = " + JSON.stringify(item.default)).join(", ")}</dd>
          </dl>}
          <h4 className="qv-notebook-sheeth">{t("Data settings, from these cells")}</h4>
          {hasDataSettings ? (
            <dl className="qv-notebook-kv">
              {(data?.list || data?.index || (data?.symbols && data.symbols.length > 0)) && (
                <>
                  <dt>{t("Universe")}</dt>
                  <dd>
                    {data?.list ?? data?.index?.symbol ?? (Array.isArray(data?.symbols) ? data.symbols.join(", ") : "")}
                  </dd>
                </>
              )}
              {data?.timeframe && (
                <>
                  <dt>{t("Bar period")}</dt>
                  <dd>{data.timeframe}</dd>
                </>
              )}
              {(data?.start || data?.end) && (
                <>
                  <dt>{t("Period")}</dt>
                  <dd>
                    {day(data?.start, t("start"))} – {day(data?.end, t("latest"))}
                  </dd>
                </>
              )}
              {preview.libraryReads.length > 0 && (
                <>
                  <dt>{t("Library inputs")}</dt>
                  <dd>
                    {preview.libraryReads.map((item, index) => (
                      <span key={`${item.key}-${index}`}>
                        {index > 0 && ", "}
                        {item.name ?? item.versionId ?? item.key}
                        {item.version !== null && (
                          <>
                            {" "}
                            <b>{`v${item.version}`}</b>
                          </>
                        )}
                      </span>
                    ))}
                  </dd>
                </>
              )}
              {preview.runs.length > 0 && (
                <>
                  <dt>{t("Runs")}</dt>
                  <dd>
                    {preview.runs.map((item, index) => (
                      <span key={index}>
                        {index > 0 && "; "}
                        {item.strategy ?? item.runId ?? ""}
                      </span>
                    ))}
                  </dd>
                </>
              )}
              {preview.data.adjustment && <><dt>{t("Adjustment")}</dt><dd>{preview.data.adjustment}</dd></>}
              {Boolean(preview.data.extras?.length) && <><dt>{t("Additional fields")}</dt><dd>{preview.data.extras!.join(", ")}</dd></>}
            </dl>
          ) : (
            <p className="qv-notebook-dim">{t("None found in these cells")}</p>
          )}

          <h4 className="qv-notebook-sheeth">{t("Not taken")}</h4>
          <p className="qv-notebook-dim">
            {t("Outputs, the other {total} cells and kernel variables stay here. Dynamic dependencies have not been run.", {
              total: Math.max(0, total - count),
            })}
          </p>
          {preview.notTaken.length > 0 && (
            <ul className="qv-notebook-nottaken">
              {preview.notTaken.map(line => (
                <li key={line}>{line}</li>
              ))}
            </ul>
          )}
        </>
      )}
    </TxSheet>
  );
}
