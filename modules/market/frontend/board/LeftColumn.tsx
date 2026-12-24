/* Left column of a market overview: editable benchmarks (with real symbol search & Save/Cancel draft),
   chosen benchmark's intraday chart with header, and breadth distribution with title. */
import { useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { ModuleContextProvider, TxButton, TxEmpty, TxIcon, TxIconButton, TxInput } from "@talyx/sdk";
import type { Instrument } from "@talyx/vocab";
import { createClient } from "../../public/ts/types";
import { t } from "../i18n";
import { errorText } from "../panel/data";
import { Intraday, Spread } from "./charts";
import { sessionOf } from "./day";
import { bp, price } from "./Detail";
import { dir, num, pct } from "./format";
import type { BoardInstrument, Bucket, InstrumentKind, MarketCode } from "./types";

export function instrumentToBoardItem(inst: Instrument): BoardInstrument {
  const venue = inst.venueId || "";
  const isCnHkUsTw = venue === "CN" || venue === "HK" || venue === "US" || venue === "TW";
  const isFx = venue === "FX" || venue.startsWith("mt5:");
  const market: MarketCode = isCnHkUsTw ? venue : isFx ? "FX" : "CR";
  const rawSym = inst.symbol || inst.displaySymbol || "";
  const symbol = isCnHkUsTw ? rawSym : (rawSym.includes(":") ? rawSym : `${venue}:${rawSym}`);
  const rawMt = (inst.marketType || "").toLowerCase();
  const kind: InstrumentKind = inst.assetClass === "index"
    ? "index"
    : isFx
      ? "fx"
      : market === "CR"
        ? (rawMt === "swap" || rawMt === "perpetual" ? "perp" : "spot")
        : "equity";
  return {
    instrumentId: inst.instrumentId,
    symbol,
    code: symbol,
    name: inst.name || inst.displaySymbol || rawSym,
    market,
    venue,
    kind,
    dp: market === "FX" ? 4 : 2,
    last: null,
    pct: null,
    crypto: market === "CR",
    sym: market === "US" || market === "CR",
  };
}

export function SymbolPicker({
  placeholder,
  onSelect,
  onEscape,
  align = "left",
}: {
  placeholder: string;
  onSelect: (inst: Instrument) => void;
  onEscape?: () => void;
  align?: "left" | "right";
}) {
  const ctx = useContext(ModuleContextProvider);
  const [query, setQuery] = useState("");
  const [hits, setHits] = useState<Instrument[]>([]);
  const [searching, setSearching] = useState(false);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const wrapRef = useRef<HTMLDivElement>(null);
  const reqId = useRef(0);

  useEffect(() => {
    const q = query.trim();
    if (!ctx || !q) {
      setHits([]);
      setSearching(false);
      setOpen(false);
      return;
    }
    const seq = ++reqId.current;
    setSearching(true);
    setOpen(true);
    const timer = window.setTimeout(() => {
      void createClient(ctx)["instruments.search"]({ query: q, limit: 8 }).then(page => {
        if (reqId.current !== seq) return;
        setHits(page.results.map(r => r.instrument as Instrument));
        setActive(0);
        setSearching(false);
      }).catch(() => {
        if (reqId.current !== seq) return;
        setHits([]);
        setSearching(false);
      });
    }, 120);
    return () => { window.clearTimeout(timer); };
  }, [ctx, query]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (event: PointerEvent) => {
      if (!wrapRef.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("pointerdown", onPointerDown, true);
    return () => document.removeEventListener("pointerdown", onPointerDown, true);
  }, [open]);

  const choose = (inst: Instrument) => {
    onSelect(inst);
    setQuery("");
    setHits([]);
    setOpen(false);
    setActive(0);
  };

  return <div className="mkb-sym-pick" ref={wrapRef}>
    <TxInput
      value={query}
      placeholder={placeholder}
      onChange={e => setQuery(e.target.value)}
      onFocus={() => { if (query.trim()) setOpen(true); }}
      onKeyDown={e => {
        if (e.key === "ArrowDown" && hits.length > 0) {
          e.preventDefault();
          setOpen(true);
          setActive(i => (i + 1) % hits.length);
          return;
        }
        if (e.key === "ArrowUp" && hits.length > 0) {
          e.preventDefault();
          setOpen(true);
          setActive(i => (i - 1 + hits.length) % hits.length);
          return;
        }
        if (e.key === "Enter") {
          e.preventDefault();
          const chosen = hits[active] ?? hits[0];
          if (chosen) choose(chosen);
          return;
        }
        if (e.key === "Escape") {
          e.preventDefault();
          e.stopPropagation();
          if (open || query) {
            setQuery("");
            setHits([]);
            setOpen(false);
          } else {
            onEscape?.();
          }
        }
      }}
    />
    {open && query.trim().length > 0 && (
      <div className="tx-menu tx-glass mkb-sym-menu" data-align={align} role="listbox" aria-label={t("Search instruments")}>
        {searching && hits.length === 0 ? (
          <div className="mkb-sym-empty">{t("Loading…")}</div>
        ) : hits.length === 0 ? (
          <div className="mkb-sym-empty">{t("No matches")}</div>
        ) : hits.map((inst, i) => (
          <div
            key={inst.instrumentId}
            className="tx-menu-item"
            role="option"
            aria-selected={i === active}
            data-highlighted={i === active ? "" : undefined}
            onMouseEnter={() => setActive(i)}
            onMouseDown={e => e.preventDefault()}
            onClick={() => choose(inst)}
          >
            <span className="tx-menu-text">
              <b>{inst.displaySymbol || inst.symbol}</b>
              <span className="mkb-num">{inst.name || inst.symbol}</span>
            </span>
            <span className="w">{inst.venueId}</span>
          </div>
        ))}
      </div>
    )}
  </div>;
}

function benchDisplay(x: BoardInstrument): { label: string; full: string } {
  const sym = (x.symbol || x.code || "").toUpperCase();
  const bySym: Record<string, () => { label: string; full: string }> = {
    "000001.SH": () => ({ label: t.c("bench", "SSE"), full: t("SSE Composite") }),
    "399001.SZ": () => ({ label: t.c("bench", "SZSE"), full: t("SZSE Component") }),
    "399006.SZ": () => ({ label: t.c("bench", "ChiNext"), full: t("ChiNext") }),
    "000300.SH": () => ({ label: t.c("bench", "CSI 300"), full: t("CSI 300") }),
    "000852.SH": () => ({ label: t.c("bench", "CSI 1000"), full: t("CSI 1000") }),
    "899050.BJ": () => ({ label: t.c("bench", "BSE 50"), full: t("BSE 50") }),
    "^GSPC": () => ({ label: t.c("bench", "S&P 500"), full: t("S&P 500") }),
    "^IXIC": () => ({ label: t.c("bench", "Nasdaq"), full: t("Nasdaq") }),
    "^DJI": () => ({ label: t.c("bench", "Dow"), full: t("Dow Jones") }),
    "^RUT": () => ({ label: t.c("bench", "RUT"), full: t("Russell 2000") }),
    "^HSI": () => ({ label: t.c("bench", "HSI"), full: t("Hang Seng") }),
    "^HSTECH": () => ({ label: t.c("bench", "HSTECH"), full: t("Hang Seng Tech") }),
    "^HSCE": () => ({ label: t.c("bench", "HSCEI"), full: t("HSCEI") }),
    "^TWII": () => ({ label: t.c("bench", "TAIEX"), full: t("TAIEX") }),
    "^TPEX": () => ({ label: t.c("bench", "TPEx"), full: t("TPEx Index") }),
    "0050.TW": () => ({ label: t.c("bench", "0050"), full: t("Yuanta Taiwan 50") }),
  };
  const mapped = bySym[sym]?.();
  if (x.shortName) return { label: x.shortName, full: mapped?.full ?? x.name };
  if (mapped) return mapped;
  const byName: Record<string, () => { label: string; full: string }> = {
    "SSE Composite": () => ({ label: t.c("bench", "SSE"), full: t("SSE Composite") }),
    "SZSE Component": () => ({ label: t.c("bench", "SZSE"), full: t("SZSE Component") }),
    "Dow Jones": () => ({ label: t.c("bench", "Dow"), full: t("Dow Jones") }),
    "Russell 2000": () => ({ label: t.c("bench", "RUT"), full: t("Russell 2000") }),
    "Hang Seng": () => ({ label: t.c("bench", "HSI"), full: t("Hang Seng") }),
    "Hang Seng Tech": () => ({ label: t.c("bench", "HSTECH"), full: t("Hang Seng Tech") }),
    "TAIEX": () => ({ label: t.c("bench", "TAIEX"), full: t("TAIEX") }),
    "TPEx Index": () => ({ label: t.c("bench", "TPEx"), full: t("TPEx Index") }),
    "Yuanta Taiwan 50": () => ({ label: t.c("bench", "0050"), full: t("Yuanta Taiwan 50") }),
  };
  return byName[x.name]?.() ?? { label: x.name, full: x.name };
}

export function LeftColumn({
  bench, chartH, current, onCurrent, chart, top, dist, children, detail,
  benchTitle, breadthTotal, onSaveBenchmarks, loading = false,
}: {
  bench: BoardInstrument[];
  chartH: number;
  current: number;
  onCurrent: (index: number) => void;
  chart?: ReactNode;
  top?: ReactNode;
  dist?: { buckets: Bucket[]; edges: string[]; ends?: [string, string]; flat?: string };
  children?: ReactNode;
  detail?: ReactNode;
  benchTitle?: string;
  breadthTotal?: number;
  onSaveBenchmarks?: (items: BoardInstrument[]) => Promise<void>;
  loading?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState<BoardInstrument[]>([]);
  const [saving, setSaving] = useState(false);
  const [saveErr, setSaveErr] = useState<string | null>(null);

  useEffect(() => {
    if (!editing) return;
    const onKey = (event: globalThis.KeyboardEvent) => {
      if (event.key !== "Escape") return;
      const target = event.target as HTMLElement | null;
      if (target && (/INPUT|TEXTAREA|SELECT/.test(target.tagName) || target.isContentEditable)) return;
      setEditing(false);
      setDraft([]);
      setSaveErr(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [editing]);

  if (detail) return <>{detail}</>;

  const startEdit = () => {
    setDraft(bench.map(b => ({ ...b })));
    setSaveErr(null);
    setEditing(true);
  };

  const cancelEdit = () => {
    setEditing(false);
    setDraft([]);
    setSaveErr(null);
  };

  const addDraftSymbol = (inst: Instrument) => {
    const nextItem = instrumentToBoardItem(inst);
    const keyU = (nextItem.symbol || nextItem.code).toUpperCase();
    setDraft(prev => prev.some(b => (b.symbol || b.code).toUpperCase() === keyU) ? prev : [...prev, nextItem]);
  };

  const removeDraftSymbol = (sym: string) => {
    const keyU = sym.trim().toUpperCase();
    setDraft(prev => prev.length <= 1 ? prev : prev.filter(b => (b.symbol || b.code).toUpperCase() !== keyU));
  };

  const saveEdit = async () => {
    if (!onSaveBenchmarks || draft.length === 0) return;
    setSaving(true);
    setSaveErr(null);
    try {
      await onSaveBenchmarks(draft);
      setEditing(false);
      setDraft([]);
    } catch (err) {
      setSaveErr(errorText(err));
    } finally {
      setSaving(false);
    }
  };

  const shownBench = editing ? draft : bench;
  const activeBench = current >= 0 ? (shownBench[current] ?? shownBench[0] ?? null) : null;
  const activeDisp = activeBench ? benchDisplay(activeBench) : null;

  return <div className="mkb-home">
    {onSaveBenchmarks && (
      <div className="mkb-bench-bar">
        <h3>{benchTitle ?? t("Indices")}</h3>
        <div className="mkb-end">
          {editing ? <>
            <TxButton size="sm" variant="primary" disabled={saving || draft.length === 0} onClick={() => void saveEdit()}>
              <span>{t("Save")}</span>
            </TxButton>
            <TxButton size="sm" variant="quiet" disabled={saving} onClick={cancelEdit}>
              <span>{t("Cancel")}</span>
            </TxButton>
          </> : (
            <TxButton size="sm" variant="quiet" onClick={startEdit}>
              <TxIcon name="edit" /><span>{t("Edit")}</span>
            </TxButton>
          )}
        </div>
      </div>
    )}
    <div className="mkb-idx">{shownBench.map((x, i) => {
      const disp = benchDisplay(x);
      return <div key={`${x.symbol || x.code || x.name}-${i}`} className="mkb-idx-cell" data-on={i === current ? "" : undefined}>
        <TxButton variant="row" className="mkb-idx-b" title={disp.full} onClick={() => onCurrent(i)}>
          <b>{disp.label}</b>
          <span className="mkb-num">{price(x)}</span>
          <span className={`mkb-num ${dir(x.pct)}`}>{x.bp != null ? bp(x.bp) : pct(x.pct)}</span>
        </TxButton>
        {editing && shownBench.length > 1 && (
          <TxIconButton size="sm" icon="close" label={t("Remove")} onClick={() => removeDraftSymbol(x.symbol || x.code)} />
        )}
      </div>;
    })}</div>
    {editing && (
      <div className="mkb-bench-add">
        <SymbolPicker placeholder={t("Add symbol…")} onSelect={addDraftSymbol} onEscape={cancelEdit} />
      </div>
    )}
    {saveErr && (
      <div className="mkb-err-bar">
        <span title={saveErr}>{saveErr}</span>
        <TxButton size="sm" variant="quiet" onClick={() => setSaveErr(null)}><span>{t.c("action", "Close")}</span></TxButton>
      </div>
    )}
    <div className="mkb-chart">
      {current >= 0 && activeBench && activeDisp && (
        <div className="mkb-chart-head">
          <span className="mkb-chart-title" title={activeDisp.full}>{activeDisp.full}</span>
          <span className="mkb-chart-tag">{sessionOf(activeBench).roll ? t("24h") : t("Intraday")}</span>
          <span className="mkb-chart-val mkb-num">
            <span>{price(activeBench)}</span>
            <span className={dir(activeBench.pct)}>{activeBench.bp != null ? bp(activeBench.bp) : pct(activeBench.pct)}</span>
          </span>
        </div>
      )}
      {loading && !shownBench.length && current >= 0
        ? <TxEmpty title={t("Loading…")} />
        : current < 0 ? chart : activeBench ? <Intraday r={activeBench} points={activeBench.intraday} w={384} h={chartH} fill /> : null}
    </div>
    <div className="mkb-breadth">
      <div className="mkb-breadth-head">
        <h3>{t("Market breadth")}</h3>
        {breadthTotal != null && breadthTotal > 0 && <span className="mkb-num">{num(breadthTotal, 0)}</span>}
      </div>
      {top && <div className="mkb-line">{top}</div>}
      {dist && <Spread buckets={dist.buckets} w={384} edges={dist.edges} ends={dist.ends} flat={dist.flat} />}
      {children}
    </div>
  </div>;
}
