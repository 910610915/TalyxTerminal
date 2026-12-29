/* Universe selector dialog (Symbols, Research list, Historical index, Python code rule) and Research list dialogs. */
import { useEffect, useMemo, useState } from "react";
import {
  ContractError, TxButton, TxDialog, TxIcon, TxIconButton, TxInput, TxMenu, TxSelect, TxSkeleton, TxTabs, TxTextarea,
  type ModuleContext,
} from "@talyx/sdk";
import { createClient as marketClient, type ContractTypes as MarketTypes } from "../../../market/public/ts/types";
import { t } from "../i18n";
import {
  lastFullDay, monthsBack, symbolEntryDisplay, symbolEntryId, symbolEntryVenue, universeText, untilDay, useEvent,
  type Api, type DataSettings, type IndexMaterial, type Instrument, type ResearchList, type ResearchListSummary, type Timeframe,
} from "../objects";
import { useProjection } from "../shared/projection";
import { fetchStrategyCapabilities, type EventMode, type IntrabarMode } from "../strategy/capabilities";
import {
  SHOWN,
  alignRunUpdatesForCapabilities,
  chooseUniverse,
  clearStaleUniverseFields,
  commonIntervals,
  errorMessage,
  importMarketWatchlist,
  intervalName,
  nextListName,
  resolveNames,
  sameIndex,
  selectionOf,
  universeOf,
  useIndexMaterials,
  withSymbol,
  type EditorProps,
  type Universe,
} from "./dataHelpers";
import { QuantSymbolSearch } from "./QuantSymbolSearch";

type UniverseProps = EditorProps & {
  lists: ResearchListSummary[] | null;
  indexes: ReturnType<typeof useIndexMaterials>;
  busy: boolean;
  error: string | null;
  multiple: boolean;
  eventMode?: EventMode;
  intrabar?: IntrabarMode;
  onClose(): void;
  onApply(data: DataSettings, code?: string, runUpdates?: Record<string, unknown>): Promise<boolean> | void;
};

export function UniverseEditor({
  objectId,
  draft,
  ctx,
  api,
  kind,
  data,
  lists,
  indexes,
  busy,
  error,
  multiple,
  strategyCapabilities,
  eventMode,
  intrabar,
  onClose,
  onApply,
}: UniverseProps) {
  const [source, setSource] = useState(() => universeOf(data));
  const [batch, setBatch] = useState(multiple || (data.symbols?.length ?? 0) > 1 || universeOf(data) !== "symbols");
  const [selection, setSelection] = useState<DataSettings>(() => ({ ...data, symbols: data.symbols ?? data.candidates?.symbols ?? [] }));
  const [candidateSource, setCandidateSource] = useState<DataSettings>(data.candidates ?? data);
  const [listId, setListId] = useState(data.list ?? data.listId);
  const [chosenIndex, setChosenIndex] = useState(data.index);
  const [issue, setIssue] = useState<string | null>(null);
  const [listDialog, setListDialog] = useState<"create" | "import" | "rename" | "delete" | null>(null);
  const [members, setMembers] = useState<ResearchList["members"] | null>(null);
  const [rule, setRule] = useState<string | null>(null);
  const [checking, setChecking] = useState(false);
  const { detail: list, error: listError } = useListDetail(ctx, api, listId);
  const index = indexes.items?.find(item => sameIndex(item, chosenIndex));
  const requested = selection.symbols ?? [];
  const names = requested.filter(item => typeof item === "string").map(symbolEntryId);
  const resolved = useProjection(batch && source === "symbols" && names.length ? JSON.stringify(names) : "", () => resolveNames(ctx, names));
  const symbols = requested.map(item => {
    const exact = resolved.value?.get(symbolEntryId(item));
    return exact ? { instrument: exact } : item;
  });
  const working = busy || checking || resolved.busy;
  const added = useMemo(() => new Set(symbols.map(symbolEntryId)), [symbols]);
  const [confirmPeriod, setConfirmPeriod] = useState<DataSettings | null>(null);
  const options: { value: Universe; label: string }[] = [
    { value: "symbols", label: t("Symbols") },
    { value: "list", label: t("Research list") },
    { value: "index", label: t("Index") },
    { value: "code", label: t("Rule in the code") },
  ];
  const proposal = source === "list"
    ? chooseUniverse(data, "list", listId)
    : source === "index"
      ? { ...chooseUniverse(data, "index", undefined, chosenIndex), timeframe: "1d" as const }
      : source === "symbols"
        ? { ...chooseUniverse(selection, "symbols"), symbols }
        : data;
  const previous = universeOf(data);
  const candidates = candidateSource.index
    ? { index: candidateSource.index }
    : candidateSource.list || candidateSource.listId
      ? { list: candidateSource.list ?? candidateSource.listId }
      : { symbols: candidateSource.symbols };
  const canApply = source === "symbols"
    ? symbols.length > 0
    : source === "list"
      ? Boolean(list && list.members.length > 0)
      : source === "index"
        ? !!index
        : !!rule?.trim() && !!(candidates?.index || candidates?.list || candidates?.symbols?.length);

  const chooseSource = (next: Universe) => {
    if (working || source === next) return;
    setIssue(null);
    setConfirmPeriod(null);
    if (source !== "code" && canApply) setCandidateSource(proposal);
    setSource(next);
    setBatch(true);
  };
  useEffect(() => {
    if (source !== "code" || rule !== null) return;
    let live = true;
    setChecking(true);
    void draft.flush().then(base => api.universe(base)).then(existing => {
      if (live) setRule(existing ?? "def select_universe(as_of, candidates):\n    return [item[\"instrumentId\"] for item in candidates]\n"); // i18n-ignore
    }, reason => { if (live) setIssue(errorMessage(reason)); }).finally(() => { if (live) setChecking(false); });
    return () => { live = false; };
  }, [source, rule, draft, api]);

  const apply = async (next: DataSettings) => {
    if (working) return;
    setIssue(null);
    if (source === "code") {
      if (!rule || !canApply) return;
      setChecking(true);
      try {
        await api.validateUniverse(objectId, rule);
        const codeProposal: DataSettings = {
          ...chooseUniverse(candidateSource, "code"),
          since: data.since ?? candidateSource.since ?? monthsBack(24),
          until: data.until ?? candidateSource.until ?? "latest",
          timeframe: candidates.index ? "1d" : data.timeframe ?? "1d",
          adjustment: data.adjustment,
          candidates,
          ...(data.extras !== undefined ? { extras: data.extras } : {}),
        };
        onApply(clearStaleUniverseFields(data, codeProposal), rule);
      } catch (reason) { setIssue(errorMessage(reason)); } finally { setChecking(false); }
      return;
    }
    if (source === "symbols" && next.timeframe && kind !== "allocation" && !confirmPeriod) {
      const changed = next.symbols?.filter(item => !(data.symbols ?? []).some(old => symbolEntryId(old) === symbolEntryId(item))) ?? [];
      if (changed.length) {
        setChecking(true);
        try {
          const supported = await commonIntervals(ctx, next.symbols!.map(symbolEntryId), kind === "strategy");
          if (!supported.includes(next.timeframe)) {
            if (!supported.length) { setIssue(t("No shared interval is available.")); return; }
            setBatch(true);
            setSelection(next);
            setConfirmPeriod({ ...next, timeframe: (supported.includes("1d") ? "1d" : supported[0]) as Timeframe });
            return;
          }
        } catch (reason) { setIssue(errorMessage(reason)); return; } finally { setChecking(false); }
      }
    }
    let finalNext = clearStaleUniverseFields(data, confirmPeriod ?? next);
    let runUpdates: Record<string, unknown> | undefined;
    if (kind === "strategy" && (source === "symbols" || source === "list")) {
      const nextSyms = source === "symbols" ? (finalNext.symbols ?? []).map(symbolEntryId).filter(Boolean) : [];
      const nextListId = source === "list" ? (finalNext.list || finalNext.listId || null) : null;
      const nextCaps = await fetchStrategyCapabilities(ctx, {
        symbols: nextSyms.length ? nextSyms : null,
        listId: nextListId,
        objectId,
        timeframe: finalNext.timeframe ?? null,
      }).catch((reason: unknown) => {
        console.warn("Unable to preview capabilities for new universe; delegating pruning to backend:", reason);
        return null;
      });
      if (nextCaps) {
        finalNext = clearStaleUniverseFields(data, finalNext, nextCaps);
        runUpdates = alignRunUpdatesForCapabilities(eventMode ?? "bars", nextCaps, intrabar ?? "ohlc");
      }
    }
    const applied = await onApply(finalNext, undefined, runUpdates);
    if (applied !== false) setSelection(finalNext);
  };

  const toggle = (inst: Instrument) => {
    if (working) return;
    setIssue(null);
    setConfirmPeriod(null);
    if (!batch) {
      const next = withSymbol({ ...selection, symbols: [] }, inst);
      void apply(next);
    } else if (added.has(inst.instrumentId)) {
      setSelection({ ...selection, symbols: symbols.filter(s => symbolEntryId(s) !== inst.instrumentId) });
    } else setSelection(withSymbol({ ...selection, symbols }, inst));
  };

  const listCreated = (created: ResearchList) => { setListId(created.id); setListDialog(null); };
  const saveMembers = async () => {
    if (!list || !members) return;
    setChecking(true);
    try {
      await api.updateList(list.id, { members: members.map(({ instrument }) => ({ instrument })) });
      setMembers(null);
      setIssue(null);
    } catch (reason) { setIssue(errorMessage(reason)); } finally { setChecking(false); }
  };
  const fault = issue ?? error ?? resolved.error ?? (source === "list" ? listError : source === "index" ? indexes.error : null);
  const title = members
    ? t("Edit shared list")
    : !batch && symbols.length
      ? t("Replace {symbol}", { symbol: symbolEntryDisplay(symbols[0]) })
      : batch
        ? t("Universe")
        : t("Choose symbol");
  return (
    <>
      <TxDialog
        open
        onOpenChange={value => { if (!value && !working) { if (members) setMembers(null); else onClose(); } }}
        title={title}
        size="standard"
        footer={
          <>
            {fault && <span role="alert" className="qx-error">{fault}</span>}
            <span className="tx-spacer" />
            <TxButton size="sm" disabled={working} onClick={() => (members ? setMembers(null) : onClose())}>{t("Cancel")}</TxButton>
            {members
              ? <TxButton size="sm" variant="primary" loading={working} onClick={() => void saveMembers()}>{t("Save shared list")}</TxButton>
              : batch && (
                <TxButton size="sm" variant="primary" loading={working} disabled={!canApply} onClick={() => void apply(proposal)}>
                  {t("Apply")}
                </TxButton>
              )}
          </>
        }
      >
        <div className="qd-chooser">
          {!members && <TxTabs label={t("Universe")} value={source} options={options} onChange={chooseSource} />}
          {source !== previous && (
            <span className="qx-data-note">
              {t("Applying replaces {source} for this research.", { source: universeText(data, lists, indexes.items) ?? t("Universe") })}
            </span>
          )}
          {confirmPeriod && (
            <span className="fx-attn">
              {t("The new selection requires a different interval. Apply {interval}?", { interval: intervalName(confirmPeriod.timeframe!) })}
            </span>
          )}
          {source === "symbols" && (
            <>
              {batch && !!symbols.length && (
                <div className="qx-data-symbols qd-selection">
                  {symbols.map(item => (
                    <span className="qx-symbol" key={symbolEntryId(item)}>
                      <span>{symbolEntryDisplay(item)}</span>
                      <span className="qx-muted">{symbolEntryVenue(item)}</span>
                      <TxIconButton
                        size="sm"
                        icon="close"
                        label={t("Remove {displaySymbol}", { displaySymbol: symbolEntryDisplay(item) })}
                        onClick={() => {
                          setConfirmPeriod(null);
                          setSelection({ ...selection, symbols: symbols.filter(other => symbolEntryId(other) !== symbolEntryId(item)) });
                        }}
                      />
                    </span>
                  ))}
                </div>
              )}
              <div className="qd-search-host">
                <QuantSymbolSearch
                  ctx={ctx}
                  kind={kind}
                  capabilities={strategyCapabilities}
                  selected={batch ? added : undefined}
                  onSelected={toggle}
                  onClosed={() => { if (!working) onClose(); }}
                />
              </div>
            </>
          )}
          {source === "list" && !members && (
            <>
              <div className="qx-data-list">
                <TxSelect aria-label={t("Research list")} value={listId ?? ""} onChange={event => setListId(event.target.value)}>
                  <option disabled value="">{t("Choose a list")}</option>
                  {(lists ?? []).map(item => <option key={item.id} value={item.id}>{item.name} · {item.count}</option>)}
                </TxSelect>
                <TxButton size="sm" onClick={() => setListDialog("create")}><TxIcon name="plus" />{t("New list")}</TxButton>
                <TxMenu
                  label={t("List actions")}
                  align="end"
                  items={[
                    { id: "import", label: t("Import from watchlist…"), icon: "download", onSelect: () => setListDialog("import") },
                    { id: "rename", label: t("Rename…"), icon: "edit", disabled: !list, onSelect: () => setListDialog("rename") },
                    {
                      id: "delete",
                      label: t("Delete…"),
                      icon: "trash",
                      disabled: !list || listId === (data.list ?? data.listId),
                      detail: listId === (data.list ?? data.listId) ? t("Switch to another source before deleting this list.") : undefined,
                      onSelect: () => setListDialog("delete"),
                    },
                  ]}
                  trigger={<TxIconButton size="sm" label={t("List actions")} icon="more" />}
                />
              </div>
              {list && (
                <>
                  {list.members.length === 0
                    ? <span className="qx-data-note">{t("Add at least one symbol to this list before applying.")}</span>
                    : <ListMembers list={list} />}
                  <TxButton size="sm" onClick={() => setMembers(list.members)}>{t("Edit shared list")}</TxButton>
                </>
              )}
            </>
          )}
          {members && list && (
            <>
              <span className="qx-data-note">{t("Saving changes this list for all research that uses it.")}</span>
              <ListMembers list={{ ...list, members }} onRemove={id => setMembers(members.filter(m => m.instrument.instrumentId !== id))} />
              <div className="qd-search-host">
                <QuantSymbolSearch
                  ctx={ctx}
                  kind={kind}
                  capabilities={strategyCapabilities}
                  onClosed={() => { if (!working) setMembers(null); }}
                  onSelected={instrument => {
                    if (!members.some(m => m.instrument.instrumentId === instrument.instrumentId)) {
                      setMembers([...members, { instrument, displaySymbol: instrument.displaySymbol, venue: instrument.venueId }]);
                    }
                  }}
                />
              </div>
            </>
          )}
          {source === "index" && (
            <>
              <TxSelect
                aria-label={t("Historical index")}
                value={chosenIndex?.instrument.instrumentId ?? ""}
                onChange={event => {
                  const next = indexes.items?.find(item => item.index.instrumentId === event.target.value);
                  if (next) setChosenIndex(selectionOf(next));
                }}
              >
                <option value="" disabled>
                  {indexes.items === null ? t("Loading…") : indexes.items.length ? t("Choose an index") : t("Market keeps historical members for no index.")}
                </option>
                {(indexes.items ?? []).map(item => (
                  <option key={item.index.instrumentId} value={item.index.instrumentId}>{indexLabel(item)}</option>
                ))}
              </TxSelect>
              {data.timeframe && data.timeframe !== "1d" && <span className="fx-attn">{t("Index members use daily bars.")}</span>}
              {index && <IndexFacts ctx={ctx} item={index} at={untilDay(data) ?? lastFullDay()} asOf={chosenIndex?.asOf} />}
            </>
          )}
          {source === "code" && (
            <>
              <span className="qx-data-note">
                {t("Candidates")} · {universeText(candidates ?? {}, lists, indexes.items) ?? t("Choose symbols, a list or an index as the code's candidates.")}
              </span>
              <TxTextarea
                rows={12}
                aria-label={t("Edit universe.py")}
                value={rule ?? ""}
                disabled={working || rule === null}
                onChange={event => setRule(event.target.value)}
              />
            </>
          )}
        </div>
      </TxDialog>
      {listDialog === "import" && (
        <ImportWatchlistDialog
          ctx={ctx}
          api={api}
          names={(lists ?? []).map(item => item.name)}
          onClose={() => setListDialog(null)}
          onCreated={listCreated}
        />
      )}
      {listDialog !== null && listDialog !== "import" && (
        <ListDialog
          action={listDialog}
          api={api}
          list={list}
          names={(lists ?? []).map(item => item.name)}
          onImport={() => setListDialog("import")}
          onClose={() => setListDialog(null)}
          onCreated={listCreated}
          onDelete={async () => { await api.deleteList(list!.id); setListId(undefined); setListDialog(null); }}
        />
      )}
    </>
  );
}

function indexLabel(item: IndexMaterial) {
  const range = item.start === null ? "" : " · " + item.start.slice(0, 7) + " – " + (item.end === null ? "latest" : item.end.slice(0, 7));
  return (item.index.name ?? item.index.displaySymbol) + " · " + item.source.name + range;
}

function IndexFacts({ ctx, item, at, asOf }: { ctx: ModuleContext; item: IndexMaterial; at: string; asOf?: number }) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [counts, setCounts] = useState<{ mapped: number; unmapped: number } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setCounts(null);
    setError(null);
    void (async () => {
      const time = Date.parse(at + "T23:59:59.999Z");
      const cutoff = new Date(asOf ?? time).toISOString();
      const mapped = new Set<string>();
      let unmapped = 0;
      let cursor: string | null = null;
      do {
        const page = await market.read_research({ data: "members", index: { symbol: item.index.instrumentId, at }, asOf: cutoff, limit: 5000, cursor, format: "rows" });
        if (!("rows" in page)) break;
        const column = page.columns.findIndex(c => c.name === "instrumentId");
        for (const row of page.rows) if (typeof row[column] === "string") mapped.add(row[column] as string);
        unmapped = page.unmapped;
        cursor = page.nextCursor;
      } while (cursor !== null);
      if (live) setCounts({ mapped: mapped.size, unmapped });
    })().catch(reason => { if (live) setError(errorMessage(reason)); });
    return () => { live = false; };
  }, [market, item.index.instrumentId, at, asOf]);
  return (
    <span className="qx-data-defaults">
      {error !== null ? error : counts === null ? <TxSkeleton width="12em" /> : <>{t("{mapped} of {mapped2} members have Market symbols", { mapped: counts.mapped, mapped2: counts.mapped + counts.unmapped })}</>}
    </span>
  );
}

/** The selected list's members, read again whenever any list changes. */
function useListDetail(ctx: ModuleContext, api: Api, listId: string | undefined) {
  const [detail, setDetail] = useState<ResearchList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = (id: string) => api.readList(id).then(value => { setDetail(value); setError(null); }, reason => setError(errorMessage(reason)));
  useEffect(() => { setDetail(null); setError(null); if (listId) void load(listId); }, [listId]);
  useEvent(ctx, "quant.research_lists_changed", payload => { if (listId && (payload as { listId: string }).listId === listId) void load(listId); });
  return { detail: detail !== null && detail.id === listId ? detail : null, error };
}

function ListMembers({ list, onRemove }: { list: ResearchList; onRemove?(instrumentId: string): void }) {
  const [all, setAll] = useState(false);
  const shown = all ? list.members : list.members.slice(0, SHOWN);
  return (
    <div className="qx-data-symbols">
      {shown.map(member => (
        <span key={member.instrument.instrumentId} className="qx-symbol">
          <span>{member.displaySymbol}</span>
          <span className="qx-muted">{member.venue}</span>
          {onRemove && (
            <TxIconButton
              size="sm"
              label={t("Remove {displaySymbol} from {name}", { displaySymbol: member.displaySymbol, name: list.name })}
              icon="close"
              onClick={() => onRemove(member.instrument.instrumentId)}
            />
          )}
        </span>
      ))}
      {list.members.length > SHOWN && (
        <TxButton size="sm" variant="quiet" onClick={() => setAll(!all)}>
          {all ? t("Show fewer") : t("Show all {membersCount}", { membersCount: list.members.length })}
        </TxButton>
      )}
    </div>
  );
}

/** Create, rename or delete a research list. */
function ListDialog({
  action,
  api,
  list,
  names,
  onImport,
  onClose,
  onCreated,
  onDelete,
}: {
  action: "create" | "rename" | "delete";
  api: Api;
  list: ResearchList | null;
  names: string[];
  onImport(): void;
  onClose(): void;
  onCreated(list: ResearchList): void;
  onDelete(): Promise<void>;
}) {
  const [name, setName] = useState(action === "rename" && list !== null ? list.name : "");
  const fallback = action === "create" ? nextListName(names) : list?.name ?? "";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    setBusy(true);
    setError(null);
    try {
      if (action === "create") onCreated(await api.createList(name.trim() || fallback));
      else if (action === "rename") { await api.updateList(list!.id, { name: name.trim() || fallback }); onClose(); }
      else await onDelete();
    } catch (reason) {
      setError(reason instanceof ContractError && reason.code === "conflict" ? t("Not deleted. {reason}", { reason: reason.message }) : errorMessage(reason));
    } finally { setBusy(false); }
  };
  const title = action === "create" ? t("New research list") : action === "rename" ? t("Rename research list") : t("Delete research list");
  return (
    <TxDialog
      open
      onOpenChange={value => { if (!value) onClose(); }}
      title={title}
      footer={
        <>
          {action === "create" && <TxButton variant="quiet" onClick={onImport}>{t("Import from watchlist…")}</TxButton>}
          <span className="tx-spacer" />
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" onClick={() => { if (!busy) void submit(); }}>
            {action === "create" ? t("Create") : action === "rename" ? t("Rename") : t("Delete")}
          </TxButton>
        </>
      }
    >
      {action === "delete" ? (
        <p>{t("Delete {value}? This page stops using it; runs that used it keep the members they ran with.", { value: list === null ? t("this list") : list.name })}</p>
      ) : (
        <TxInput
          autoFocus
          aria-label={t("Name")}
          placeholder={fallback}
          value={name}
          onChange={event => setName(event.target.value)}
          onKeyDown={event => { if (event.key === "Enter" && !busy) void submit(); }}
        />
      )}
      {error && <p role="alert" className="qx-error">{error}</p>}
    </TxDialog>
  );
}

function uniqueImportName(base: string, existing: string[]): string {
  const taken = new Set(existing.map(item => item.trim().toLowerCase()));
  const cleaned = base.trim() || "Watchlist";
  if (!taken.has(cleaned.toLowerCase())) return cleaned;
  let suffix = 2;
  while (taken.has(`${cleaned} ${suffix}`.toLowerCase())) suffix += 1;
  return `${cleaned} ${suffix}`;
}

function ImportWatchlistDialog({
  ctx,
  api,
  names,
  onClose,
  onCreated,
}: {
  ctx: ModuleContext;
  api: Api;
  names: string[];
  onClose(): void;
  onCreated(list: ResearchList): void;
}) {
  const market = useMemo(() => marketClient(ctx), [ctx]);
  const [watchlists, setWatchlists] = useState<Extract<MarketTypes["read_watchlist"]["output"], { view: "list" }>["watchlists"][number][] | null>(null);
  const [selectedId, setSelectedId] = useState("");
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    const loadAll = async () => {
      const items: Extract<MarketTypes["read_watchlist"]["output"], { view: "list" }>["watchlists"][number][] = [];
      const seen = new Set<string>();
      let cursor: string | null = null;
      do {
        const res = await market.read_watchlist({ view: "list", limit: 200, cursor });
        if (!live) return;
        if (res.view !== "list") break;
        for (const row of res.watchlists) {
          if (!seen.has(row.id)) {
            seen.add(row.id);
            items.push(row);
          }
        }
        cursor = res.nextCursor ?? null;
      } while (cursor !== null);
      if (!live) return;
      setWatchlists(items);
      if (items.length > 0) {
        setSelectedId(items[0].id);
        setName(uniqueImportName(items[0].name, names));
      }
    };
    void loadAll().catch(reason => { if (live) setError(errorMessage(reason)); });
    return () => { live = false; };
  }, [market]);

  const submit = async () => {
    if (!selectedId) return;
    setBusy(true);
    setError(null);
    try {
      const picked = watchlists?.find(item => item.id === selectedId);
      const targetName = name.trim() || uniqueImportName(picked?.name ?? nextListName(names), names);
      onCreated(await importMarketWatchlist(ctx, api, selectedId, targetName));
    } catch (reason) {
      setError(errorMessage(reason));
    } finally { setBusy(false); }
  };

  return (
    <TxDialog
      open
      onOpenChange={value => { if (!value) onClose(); }}
      title={t("Import from watchlist")}
      footer={
        <>
          <TxButton onClick={onClose}>{t("Cancel")}</TxButton>
          <TxButton variant="primary" disabled={busy || !selectedId} onClick={() => { if (!busy) void submit(); }}>{t("Import")}</TxButton>
        </>
      }
    >
      {watchlists === null ? (
        <TxSkeleton width="70%" />
      ) : watchlists.length === 0 ? (
        <p className="qx-muted">{t("No watchlists in this workspace.")}</p>
      ) : (
        <div className="qx-data-grid">
          <span className="qx-data-key">{t("Watchlist")}</span>
          <TxSelect
            aria-label={t("Watchlist")}
            value={selectedId}
            onChange={event => {
              const id = event.target.value;
              setSelectedId(id);
              const picked = watchlists.find(item => item.id === id);
              if (picked) setName(uniqueImportName(picked.name, names));
            }}
          >
            {watchlists.map(item => <option key={item.id} value={item.id}>{item.name} · {item.memberCount}</option>)}
          </TxSelect>
          <span className="qx-data-key">{t("Name")}</span>
          <TxInput
            aria-label={t("Name")}
            value={name}
            onChange={event => setName(event.target.value)}
            onKeyDown={event => { if (event.key === "Enter" && !busy) void submit(); }}
          />
        </div>
      )}
      {error && <p role="alert" className="qx-error">{error}</p>}
    </TxDialog>
  );
}
