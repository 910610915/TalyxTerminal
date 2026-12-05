/* Markets · Global: 2 editable tables (Equity indices; Rates/FX/Metals/Crypto) + live sparklines + yield bp changes + Detail column/drawer. */
import { useCallback, useContext, useEffect, useRef, useState, type MutableRefObject } from "react";
import { ModuleContextProvider, TxButton, TxEmpty, TxIconButton } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { t } from "../i18n";
import { errorText, panelCall } from "../panel/data";
import { Spark } from "./charts";
import { formatDisplayCode, InstCell } from "./cells";
import { bp, Detail, openInstrumentInChart } from "./Detail";
import { dir, num, pct } from "./format";
import { instrumentToBoardItem } from "./LeftColumn";
import type { Keys } from "./nav";
import { useBoardPoll } from "./polling";
import { QuoteTable, nextSort, type Column, type Group, type Sort } from "./QuoteTable";
import { isAbortError } from "./screenerModel";
import type { BoardInstrument } from "./types";

export interface GlobalEditHandle {
  start: () => void;
  add: (inst: Instrument) => void;
  save: () => Promise<void>;
  cancel: () => void;
}

interface GlobalGroupPayload {
  name: string;
  table: number;
  rows: BoardInstrument[];
}

interface GlobalPayload {
  groups: GlobalGroupPayload[];
  marketOpen?: boolean;
  errors?: Record<string, string>;
}

const rowKey = (r: BoardInstrument) => r.instrumentId || `${r.name}|${r.code}`;

export function GlobalPage({ width, keys, refreshNonce = 0, editing = false, editRef, onCancelEdit }: {
  width?: number;
  keys: Keys;
  refreshNonce?: number;
  editing?: boolean;
  editRef?: MutableRefObject<GlobalEditHandle | null>;
  onCancelEdit?: () => void;
}) {
  const ctx = useContext(ModuleContextProvider);
  const narrow = width != null && width > 0 && width <= 1149;
  const [groups, setGroups] = useState<GlobalGroupPayload[]>([]);
  const [draft, setDraft] = useState<GlobalGroupPayload[] | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [marketOpen, setMarketOpen] = useState(true);
  const [errMsg, setErrMsg] = useState<string | null>(null);
  const [picked, setPicked] = useState<string | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [sorts, setSorts] = useState<(Sort | null)[]>([null, null]);
  const reqId = useRef(0);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const draftRef = useRef<GlobalGroupPayload[] | null>(null);
  draftRef.current = draft;

  useEffect(() => {
    if (narrow) setDrawerOpen(false);
  }, [narrow]);

  const load = useCallback((force = false, background = false) => {
    if (!ctx) return;
    if (background && inFlightRef.current) return;
    abortRef.current?.abort();
    const ac = new AbortController();
    abortRef.current = ac;
    inFlightRef.current = true;
    const seq = ++reqId.current;
    void panelCall<GlobalPayload>(ctx, "board_global", force ? { force: true } : {}, ac.signal).then(res => {
      if (reqId.current !== seq) return;
      const seen = new Set<string>();
      const list = (res.groups ?? []).map(g => ({
        ...g,
        rows: (g.rows ?? []).filter(r => {
          const k = rowKey(r);
          if (seen.has(k)) return false;
          seen.add(k);
          return true;
        }),
      }));
      setGroups(list);
      setLoaded(true);
      setMarketOpen(res.marketOpen ?? true);
      const all = list.flatMap(g => g.rows);
      setErrMsg(Object.values(res.errors ?? {})[0] || null);
      setPicked(prev => (prev && all.some(r => rowKey(r) === prev)) ? prev : (all[0] ? rowKey(all[0]) : null));
    }).catch(err => {
      if (isAbortError(err)) return;
      if (reqId.current === seq) {
        setLoaded(true);
        setErrMsg(errorText(err));
      }
    }).finally(() => {
      if (reqId.current === seq) inFlightRef.current = false;
    });
  }, [ctx]);

  useEffect(() => {
    load(false);
    return () => {
      abortRef.current?.abort();
      inFlightRef.current = false;
    };
  }, [load, refreshNonce]);
  useBoardPoll(() => load(false, true), 12000, Boolean(ctx && marketOpen && !editing));

  useEffect(() => {
    if (editing && draftRef.current === null && groups.length > 0) {
      setDraft(groups.map(g => ({ ...g, rows: [...g.rows] })));
    } else if (!editing && draftRef.current !== null) {
      setDraft(null);
    }
  }, [editing, groups]);

  useEffect(() => {
    if (!editRef) return;
    editRef.current = {
      start: () => {
        setDraft(groups.map(g => ({ ...g, rows: [...g.rows] })));
      },
      add: (inst: Instrument) => {
        const nextRow = instrumentToBoardItem(inst);
        const keyU = (nextRow.symbol || nextRow.code).toUpperCase();
        setDraft(prev => {
          const base = (prev ?? groups).map(g => ({ ...g, rows: [...g.rows] }));
          if (base.some(g => g.rows.some(r => (r.symbol || r.code).toUpperCase() === keyU))) return base;
          if (base.length === 0) {
            return [{ name: t("Markets"), table: 0, rows: [nextRow] }];
          }
          const matched = base.find(g => g.rows.some(r => r.market === nextRow.market)) ?? base[0]!;
          matched.rows.push(nextRow);
          return base;
        });
      },
      cancel: () => {
        setDraft(null);
      },
      save: async () => {
        if (!ctx) return;
        const activeDraft = draftRef.current ?? groups;
        const payloadGroups = activeDraft.map(g => ({
          name: g.name,
          table: g.table,
          items: g.rows.map(r => ({
            symbol: r.symbol || r.code,
            name: r.name,
            market: r.market,
            dp: r.dp,
            ...(r.kind ? { kind: r.kind } : {}),
            ...(r.unit ? { unit: r.unit } : {}),
            ...(r.isYield ? { isYield: r.isYield } : {}),
          })),
        }));
        await panelCall(ctx, "board_set_global", { groups: payloadGroups });
        setDraft(null);
        load(false);
      },
    };
    return () => { editRef.current = null; };
  }, [ctx, editRef, groups, load]);

  const removeFromDraft = (sym: string) => {
    const target = sym.trim().toUpperCase();
    if (!target) return;
    setDraft(prev => {
      const base = (prev ?? groups).map(g => ({ ...g, rows: [...g.rows] }));
      return base.map(g => ({
        ...g,
        rows: g.rows.filter(r => (r.symbol || r.code).toUpperCase() !== target),
      }));
    });
  };

  const shownGroups = editing && draft ? draft : groups;
  const all = shownGroups.flatMap(g => g.rows);
  const current = all.find(r => rowKey(r) === picked) ?? all[0] ?? null;

  keys.current = event => {
    if (event.key === "Escape" && editing) { setDraft(null); onCancelEdit?.(); return true; }
    if (event.key === "Escape" && drawerOpen) { setDrawerOpen(false); return true; }
    if (event.key === "Enter" && current) { openInstrumentInChart(ctx, current); return true; }
    return false;
  };

  const columns: Column<BoardInstrument>[] = [
    {
      key: "name",
      label: t("Name"),
      w: 0,
      cell: r => (
        <InstCell
          r={{
            ...r,
            sym: false,
            crypto: false,
            code: formatDisplayCode(r.symbol || r.code, r.market),
          }}
        />
      ),
    },
    { key: "spark", label: t("Trend"), w: narrow ? 56 : 68, cell: r => <Spark r={r} w={narrow ? 40 : 52} />, cls: "spark", thCls: "spark" },
    { key: "last", label: t("Last"), w: narrow ? 76 : 86, numeric: true, cell: r => r.last == null ? "—" : num(r.last, r.dp) + (r.unit || ""), cls: "last", sort: r => r.last },
    { key: "pct", label: t("Chg"), w: narrow ? 66 : 74, numeric: true, cell: r => r.bp != null ? bp(r.bp) : pct(r.pct), cls: r => dir(r.pct), sort: r => r.pct },
    ...(editing ? [{
      key: "remove",
      label: "",
      w: 32,
      cell: (r: BoardInstrument) => (
        <span onClick={e => e.stopPropagation()}>
          <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => removeFromDraft(r.symbol || r.code)} />
        </span>
      ),
    }] : []),
  ];

  const tables: Group<BoardInstrument>[][] = [
    shownGroups.filter(g => g.table === 0).map(g => ({ name: g.name, rows: g.rows })),
    shownGroups.filter(g => g.table !== 0).map(g => ({ name: g.name, rows: g.rows })),
  ];

  return <div className="mkb-pg3">
    {tables.map((tGroups, i) => <section key={i}>
      {i === 0 && errMsg && <div className="mkb-err-bar">
        <span title={errMsg}>{errMsg}</span>
        <TxButton size="sm" variant="quiet" onClick={() => load(true)}><span>{t("Retry")}</span></TxButton>
      </div>}
      <div className="mkb-scroll mkb-gl">
        {tGroups.length === 0 ? <TxEmpty title={loaded ? t("No instruments") : t("Loading…")} /> : (
          <QuoteTable className="mkb-world" columns={columns} groups={tGroups} rowKey={rowKey} width={null}
            selected={tGroups.some(g => g.rows.some(r => rowKey(r) === picked)) ? picked : null}
            onPick={r => { setPicked(rowKey(r)); if (narrow) setDrawerOpen(true); }}
            sort={sorts[i]} onSort={k => setSorts(s => s.map((x, j) => j === i ? nextSort(x, k) : x))} />
        )}
      </div>
    </section>)}
    {!narrow ? (
      current ? (
        <Detail place="column" r={current} w={412} />
      ) : (
        <aside className="mkb-focus" data-place="column"><TxEmpty title={loaded ? t("Select an instrument") : t("Loading…")} /></aside>
      )
    ) : drawerOpen && current ? (
      <>
        <div className="mkb-drawer-scrim" onClick={() => setDrawerOpen(false)} />
        <Detail place="drawer" r={current} w={332} onClose={() => setDrawerOpen(false)} />
      </>
    ) : null}
  </div>;
}
