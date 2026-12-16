import { TxButton, TxSelect, TxInput } from "@talyx/sdk";
import { useEffect, useId, useRef, useState } from "react";
import { TxIcon, type ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";

type Stocks = Record<string, string>;
type List = {name: string; symbols: string[]};
type Search = {matches: Stocks; missing: string[]; error?: string};
const split = (text: string) => text.trim().split(/[\s,，、;；]+/).filter(Boolean);

export function StockPicker({ctx, existing, candidates, choose, disabled, setImporting}: {
  ctx: ModuleContext; existing: string[]; candidates: Stocks; choose: (next: Stocks) => void;
  disabled: boolean; setImporting: (busy: boolean) => void;
}) {
  const input = useRef<HTMLInputElement>(null);
  const listId = useId();
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<[string, string][]>([]);
  const [current, highlight] = useState(0);
  const [lists, setLists] = useState<List[]>([]);
  const [notice, inform] = useState("");
  const [composing, compose] = useState(false);
  const selected = Object.entries(candidates);
  const remaining = 100 - existing.length - selected.length;
  const batch = split(query).length > 1;
  const unavailable = (s: string) => existing.includes(s) ? "已在盯盘" : candidates[s] ? "已选" : "";
  function search(value: string) {
    setQuery(value); setResults([]); highlight(0); inform("");
  }
  useEffect(() => {
    const controller = new AbortController();
    panelCall<{lists: List[]}>(ctx, "monitor", {action: "lists"}, controller.signal)
      .then(r => setLists(r.lists)).catch(() => { if (!controller.signal.aborted) inform("自选列表暂不可用"); });
    return () => controller.abort();
  }, [ctx]);
  useEffect(() => {
    if (!query.trim() || batch || composing) return;
    const ctrl = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const data = await panelCall<Search>(ctx, "monitor", {action: "search", query: query.trim()}, ctrl.signal);
        if (ctrl.signal.aborted) return;
        const rows = Object.entries(data.matches);
        setResults(rows);
        if (!rows.length) inform("未找到匹配的 A 股，请核对代码或名称");
      } catch { if (!ctrl.signal.aborted) inform("搜索失败，请稍后重试"); }
    }, 150);
    return () => { window.clearTimeout(timer); ctrl.abort(); };
  }, [ctx, query, batch, composing]);
  function add(matches: Stocks, missing: string[] = []) {
    const fresh = Object.entries(matches).filter(([s]) => !unavailable(s));
    const messages = [];
    if (fresh.length > remaining) messages.push("已达到 100 只上限，超出的股票未加入");
    if (missing.length) messages.push("未匹配或重名：" + missing.slice(0, 5).join("、"));
    if (!fresh.length && !missing.length) messages.push("这些股票已在候选区或盯盘列表中");
    choose({...candidates, ...Object.fromEntries(fresh.slice(0, Math.max(0, remaining)))});
    search(""); inform(messages.join("。"));
    input.current?.focus();
  }
  async function importText(value: string) {
    if (disabled) return;
    search(""); setImporting(true);
    try {
      const data = await panelCall<Search>(ctx, "monitor", {action: "search", exact: true, query: split(value).join(" ")});
      if (data.error) inform(data.error);
      else add(data.matches, data.missing);
    } catch { inform("导入失败，请稍后重试"); }
    finally { setImporting(false); input.current?.focus(); }
  }
  function move(step: number) {
    const index = (current + step + results.length) % results.length;
    highlight(index);
    input.current?.closest(".mn-picker")?.querySelectorAll('[role="option"]')[index]?.scrollIntoView({block:"nearest"});
  }
  return <div className="mn-picker">
    <div className="mn-line"><b>A 股</b><span className="mn-spacer"/>
      <TxSelect aria-label="从自选导入" value="" disabled={disabled || !lists.length} onChange={e => {
        const list = lists[Number(e.target.value)]; if (list) void importText(list.symbols.join(" "));
      }}><option disabled value="">{lists.length ? "从自选导入" : "暂无可导入的自选"}</option>
        {lists.map((l, i) => <option key={i} value={i}>{l.name} · {l.symbols.length} 只</option>)}
      </TxSelect>
    </div>
    <div className="mn-search"><TxIcon name="search"/>
      <TxInput autoFocus ref={input} role="combobox" aria-label="搜索股票" autoComplete="off" aria-autocomplete="list"
        aria-controls={listId} aria-expanded={!!results.length} aria-activedescendant={results.length ? listId + current : undefined}
        placeholder="搜索股票代码、名称或拼音首字母" readOnly={disabled} value={query}
        onChange={e => search(e.target.value)} onCompositionStart={() => compose(true)} onCompositionEnd={() => compose(false)}
        onPaste={e => {
          const text = e.clipboardData.getData("text");
          if (split(text).length > 1) { e.preventDefault(); void importText(text); }
        }}
        onKeyDown={e => {
          if (e.nativeEvent.isComposing || composing) { e.stopPropagation(); return; }
          if (e.key === "Escape" && query) { e.stopPropagation(); search(""); }
          if (e.key === "Enter") {
            e.preventDefault();
            if (disabled) return;
            if (batch) void importText(query);
            else if (results[current]) {
              const [s, name] = results[current];
              if (!unavailable(s) && remaining > 0) add({[s]: name});
            }
          }
          if (results.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
            e.preventDefault(); move(e.key === "ArrowDown" ? 1 : -1);
          }
        }}/>
      {batch && <TxButton variant="quiet" type="button" disabled={disabled} onClick={() => importText(query)}>加入候选</TxButton>}
      {query && <TxButton variant="quiet" type="button" aria-label="清空搜索" onClick={() => {search(""); input.current?.focus();}}><TxIcon name="close"/></TxButton>}
    </div>
    {results.length > 0 && <div id={listId} role="listbox" aria-label="搜索结果" className="mn-match">
      {results.map(([s, name], i) => <TxButton variant="quiet" type="button" role="option" aria-selected={!!candidates[s]} tabIndex={-1}
        id={listId + i} key={s} data-current={i === current} onMouseMove={() => highlight(i)}
        disabled={disabled || !!unavailable(s) || remaining <= 0} onClick={() => add({[s]: name})}>
        <b>{name}</b><small>{s}</small><span className="mn-spacer"/><small>{unavailable(s) || "＋ 加入候选"}</small>
      </TxButton>)}
    </div>}
    <div className="mn-line mn-count"><b>候选股票</b><small aria-live="polite">{selected.length} 只 · 还可添加 {Math.max(0, remaining)} 只</small>
      <span className="mn-spacer"/>
      {!!selected.length && <TxButton variant="quiet" type="button" disabled={disabled} onClick={() => {choose({}); inform(""); input.current?.focus();}}>清空</TxButton>}
    </div>
    <div className="mn-chips">
      {selected.length ? selected.map(([s, name]) => <span key={s}>{name}<small>{s}</small>
        <TxButton variant="quiet" type="button" disabled={disabled} aria-label={"移除" + name} onClick={() => {
          const next = {...candidates}; delete next[s]; choose(next); inform(""); input.current?.focus();
        }}><TxIcon name="close"/></TxButton></span>) : <small>点击结果或按回车加入候选，也可一次粘贴多只股票。</small>}
    </div>
    {(notice || remaining <= 0) && <em role="status">{notice || "已达到 100 只盯盘上限"}</em>}
  </div>;
}
