/* Snapshot Values inspector wired to `read_library_values`:
   supports point-in-time `asOf` (anti-lookahead), single `date` filter, `order` (default / top / bottom / missing),
   symbol search, and cursor pagination on a solid surface table. */
import { t } from "../i18n";
import { useEffect, useRef, useState } from "react";
import { TxButton, TxInput, TxSearch, TxSegmented, TxSkeleton, TxTable, TxTd, TxTh } from "@talyx/sdk";
import type { LibraryPage as LibraryValuesPage } from "../../public/ts/types";
import { nf } from "./format";
import type { LibraryApi, SnapshotVersion, ValuesQuery } from "./api";

export type ValuesOrder = "" | "top" | "bottom" | "missing";

export function buildValuesQuery(args: {
  date: string;
  asOf: string;
  order: ValuesOrder;
  symbolText: string;
  cursor: string | null;
  limit?: number;
}): ValuesQuery {
  const out: ValuesQuery = { limit: args.limit ?? 50 };
  const date = args.date.trim();
  const asOf = args.asOf.trim();
  if (date) out.date = date;
  if (asOf) out.asOf = asOf;
  if (args.order) out.order = args.order;
  const symbols = args.symbolText
    .split(/[,\s]+/)
    .map(s => s.trim())
    .filter(Boolean);
  if (symbols.length > 0) out.symbols = symbols;
  if (args.cursor) out.cursor = args.cursor;
  return out;
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "number") {
    if (!Number.isFinite(value)) return "";
    return Number.isInteger(value) ? nf(value, 0) : nf(value, 4);
  }
  return String(value);
}

export function ItemValues({
  api,
  version,
}: {
  api: LibraryApi;
  version: SnapshotVersion;
}) {
  const [date, setDate] = useState("");
  const [asOf, setAsOf] = useState("");
  const [order, setOrder] = useState<ValuesOrder>("");
  const [symbolText, setSymbolText] = useState("");
  const [cursorState, setCursorState] = useState<{ versionId: string; stack: (string | null)[] }>({
    versionId: version.versionId,
    stack: [null],
  });
  const cursorStack = cursorState.versionId === version.versionId ? cursorState.stack : [null];
  const setCursorStack = (next: (string | null)[] | ((curr: (string | null)[]) => (string | null)[])) => {
    setCursorState(prev => {
      const base = prev.versionId === version.versionId ? prev.stack : [null];
      return {
        versionId: version.versionId,
        stack: typeof next === "function" ? next(base) : next,
      };
    });
  };
  const [page, setPage] = useState<LibraryValuesPage | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reqId = useRef(0);

  const activeCursor = cursorStack[cursorStack.length - 1] ?? null;

  useEffect(() => {
    const mine = ++reqId.current;
    setLoading(true);
    setPage(null);
    const query = buildValuesQuery({ date, asOf, order, symbolText, cursor: activeCursor });
    void api.values(version.versionId, query).then(
      res => {
        if (mine !== reqId.current) return;
        setPage(res);
        setError(null);
        setLoading(false);
      },
      reason => {
        if (mine !== reqId.current) return;
        setError(reason instanceof Error ? reason.message : String(reason));
        setLoading(false);
      },
    );
  }, [api, version.versionId, date, asOf, order, symbolText, activeCursor]);

  const numericCol = (name: string) => name === "value" || name === "weight" || name === "return";

  return (
    <div className="lb-values">
      <div className="lb-vbar">
        <label className="lb-vfield">
          <span className="lb-t3">{t("Date")}</span>
          <TxInput
            className="lb-dayinput"
            aria-label={t("Date")}
            placeholder="YYYY-MM-DD"
            value={date}
            onChange={e => { setCursorStack([null]); setDate(e.target.value); }}
          />
        </label>
        <label className="lb-vfield">
          <span className="lb-t3">{t("As of (UTC)")}</span>
          <TxInput
            className="lb-asofinput"
            aria-label={t("As of (UTC)")}
            placeholder="2024-06-14T07:00:00Z"
            value={asOf}
            onChange={e => { setCursorStack([null]); setAsOf(e.target.value); }}
          />
        </label>
        <TxSegmented
          label={t.c("sorting", "Order")}
          value={order}
          onChange={value => { setCursorStack([null]); setOrder(value as ValuesOrder); }}
          options={[
            { value: "", label: t("Default") },
            { value: "top", label: t("Highest") },
            { value: "bottom", label: t("Lowest") },
            { value: "missing", label: t("Missing") },
          ]}
        />
        <TxSearch
          value={symbolText}
          onValueChange={next => { setCursorStack([null]); setSymbolText(next); }}
          placeholder={t("Symbol")}
          aria-label={t("Symbol")}
        />
        <span className="lb-sp" />
        {page && (
          <span className="lb-pager">
            <span className="lb-num lb-t3">
              {t("{shown} of {total}", { shown: page.rows.length, total: page.total })}
            </span>
            <TxButton
              size="sm"
              variant="quiet"
              disabled={cursorStack.length <= 1 || loading}
              onClick={() => setCursorStack(stack => stack.slice(0, -1))}
            >
              {t("Previous")}
            </TxButton>
            <TxButton
              size="sm"
              variant="quiet"
              disabled={!page.nextCursor || loading}
              onClick={() => {
                if (page.nextCursor) setCursorStack(stack => [...stack, page.nextCursor]);
              }}
            >
              {t("Next")}
            </TxButton>
          </span>
        )}
      </div>

      {error && (
        <div className="lb-calm lb-block" role="alert">
          {t("No values to show: {error}", { error })}
        </div>
      )}

      {!error && page === null && (
        <div className="lb-pad">
          <TxSkeleton width="45%" />
        </div>
      )}

      {!error && page !== null && page.rows.length === 0 && (
        <div className="lb-calm">{t("No values match the current filters.")}</div>
      )}

      {!error && page !== null && page.rows.length > 0 && (
        <div className="lb-pad lb-vtab">
          <div className="lb-panel lb-vscroll">
            <TxTable className="lb-vtable">
              <thead>
                <tr>
                  {page.columns.map(col => (
                    <TxTh key={col.name} align={numericCol(col.name) ? "right" : "left"}>
                      {col.name}
                    </TxTh>
                  ))}
                </tr>
              </thead>
              <tbody>
                {page.rows.map((row, rowIndex) => (
                  <tr key={rowIndex}>
                    {page.columns.map((col, colIndex) => (
                      <TxTd
                        key={col.name}
                        align={numericCol(col.name) ? "right" : "left"}
                        className="lb-num"
                      >
                        {formatCell(row[colIndex])}
                      </TxTd>
                    ))}
                  </tr>
                ))}
              </tbody>
            </TxTable>
          </div>
        </div>
      )}
    </div>
  );
}
