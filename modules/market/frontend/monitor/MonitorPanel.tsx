import { useEffect, useRef, useState } from "react";
import { TxIcon, type ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";
import { Editor } from "./Editor";
import { Sheets, stale } from "./Sheets";
import { grid, group, leaves, mapGroups, reconcile, type Layout } from "./layout";
import { pct, stamp, tone, type Config, type Snapshot } from "./types";
import { styles } from "./styles";

export function MonitorPanel({ctx}: {ctx: ModuleContext}) {
  const [snap, show] = useState<Snapshot>();
  const [tree, setTree] = useState<Layout>(group([]));
  const [selected, select] = useState<string[]>([]);
  const [editing, edit] = useState<string[] | null>(null);
  const [removing, remove] = useState(false);
  const [busy, wait] = useState(false);
  const [error, warn] = useState("");
  const [offline, disconnected] = useState(false);
  const [history, toggleHistory] = useState(true);
  const [sidebar, toggleSidebar] = useState(true);
  const [refresh, reload] = useState(0);
  const revision = useRef(-1);
  const symbols = Object.keys(snap?.config.stocks ?? {});
  const visible = leaves(tree).map(g => g.active).filter(Boolean);
  const key = visible.join(",");
  const latest = useRef(tree);
  function change(next: Layout) { latest.current = next; setTree(next); }
  useEffect(() => {
    let gone = false, timer = 0;
    async function poll() {
      try {
        const data = await panelCall<Snapshot>(ctx, "monitor", {visible: key ? key.split(",") : []});
        if (gone || data.config.revision < revision.current) return;
        if (revision.current !== data.config.revision) {
          change(reconcile(data.layout ?? latest.current, Object.keys(data.config.stocks)));
          revision.current = data.config.revision;
          select(prev => prev.filter(s => !!data.config.stocks[s]));
        }
        show(data); disconnected(false);
      } catch { if (!gone) disconnected(true); }
      finally { if (!gone) timer = window.setTimeout(poll, document.hidden ? 10000 : 2000); }
    }
    void poll();
    return () => { gone = true; window.clearTimeout(timer); };
  }, [ctx, key, refresh]);
  useEffect(() => {
    if (!leaves(tree)[0].active) return;
    const id = window.setTimeout(() => {
      panelCall(ctx, "monitor", {action: "layout", layout: tree}).catch(() => warn("分屏布局保存失败"));
    }, 180);
    return () => window.clearTimeout(id);
  }, [tree, ctx]);

  async function mutate(action: string, args: Record<string, unknown>) {
    if (!snap || busy) return;
    wait(true); warn("");
    try {
      const result = await panelCall<{config: Config; targets: string[]; error?: string}>(ctx, "monitor",
        {action, revision: snap.config.revision, ...args});
      if (result.error) { warn(result.error); return; }
      revision.current = result.config.revision;
      const next = reconcile(latest.current, Object.keys(result.config.stocks));
      const focus = action === "add" ? result.targets[0] : "";
      change(focus ? mapGroups(next, g => g.tabs.includes(focus) ? {...g, active: focus} : g) : next);
      show(prev => prev && {...prev, config: result.config});
      select([]); edit(null); remove(false); reload(i => i + 1);
    } catch { warn("操作未完成，请检查行情服务后重试"); }
    finally { wait(false); }
  }
  if (!snap) return <div>{offline ? "行情服务连接失败，正在重试…" : "正在加载盯盘…"}</div>;
  const {config: {stocks}, quotes, events} = snap;
  const enabled = symbols.filter(s => stocks[s].enabled).length;
  function openEditor(ids: string[]) { warn(""); edit(ids); }
  function focus(s: string) { change(mapGroups(tree, g => g.tabs.includes(s) ? {...g, active: s} : g)); }
  const add = <button className="primary" onClick={() => openEditor([])}>＋ 添加股票</button>;
  return <div className="mn">
    <style>{styles}</style>
    <header>
      <TxIcon name="bell"/><b>盯盘</b>
      <small>腾讯财经 · {snap.session}　已开启 {enabled} / {symbols.length}</small>
      {symbols.length > 0 && <>
        <button aria-pressed={sidebar} onClick={() => toggleSidebar(!sidebar)}>列表</button>
        <select aria-label="图表布局" value="" onChange={e => change(grid(symbols, +e.target.value))}>
          <option value="" disabled>布局 · {visible.length} 屏</option>
          {[1,2,4,8].map(n => <option key={n} value={n} disabled={n > symbols.length}>{n === 1 ? "合并为标签页" : n + " 屏"}</option>)}
        </select>
      </>}
      <span className="mn-spacer"/>
      <button aria-pressed={history} onClick={() => toggleHistory(!history)}>提醒记录 · {events.length}</button>
      {add}
    </header>
    {(offline || snap.error || (error && !editing)) && <em role="alert" className="mn-warning">{offline ? "行情服务断开，正在重试" : (!editing && error) || snap.error}</em>}
    <div className="mn-main">
      {sidebar && !!symbols.length && <aside>
        <div className="mn-tools">
          <label><input type="checkbox" checked={selected.length === symbols.length}
            onChange={e => select(e.target.checked ? symbols : [])}/> {selected.length ? selected.length + " 只" : "全选"}</label>
          <span className="mn-spacer"/>
          {selected.length ? <>
            <button onClick={() => openEditor(selected)}>设置</button>
            <button disabled={busy} onClick={() => mutate("enable", {symbols: selected, enabled: !selected.every(s => stocks[s]?.enabled)})}>
              {selected.every(s => stocks[s]?.enabled) ? "暂停" : "开启"}</button>
            <button onClick={() => remove(true)}>移除</button>
          </> : <small>现价 / 涨跌幅</small>}
        </div>
        <div className="mn-list">{symbols.map(s => {
          const q = quotes[s], stock = stocks[s];
          return <div key={s} className="mn-stock" data-active={visible.includes(s)}>
            <input type="checkbox" aria-label={"选择" + stock.name} checked={selected.includes(s)}
              onChange={e => select(e.target.checked ? [...selected,s] : selected.filter(id => id !== s))}/>
            <button onClick={() => focus(s)} className="mn-open">
              <span><b>{stock.name}</b><small>{s}</small></span>
              <span style={{color: tone(q)}}>{q?.price.toFixed(2) ?? "—"}<small>{!stock.enabled ? "已暂停" : stale(snap,s) ? "延迟" : pct(q)}</small></span>
            </button>
            <button title={"设置提醒 · " + stock.name} onClick={() => openEditor([s])}><TxIcon name="bell"/>{stock.rules.length}</button>
          </div>;
        })}</div>
        <small className="mn-hint">交易时段约 3 秒取一次报价。切换页面后继续监控，完全退出 TALYX 后停止。</small>
      </aside>}
      <div className="mn-stage">
        {symbols.length ? <Sheets tree={tree} snap={snap} change={change} edit={s => openEditor([s])}/> :
          <div className="mn-center"><TxIcon name="bell"/><b>添加第一组盯盘股票</b>
            <small>输入多只 A 股或导入自选，设置提醒后自动打开分钟图。</small>{add}</div>}
      </div>
    </div>
    {history && <section className="mn-log">
      <div className="mn-tools"><b>提醒记录</b><small>最近 100 条 · 北京时间</small><span className="mn-spacer"/>
        <small>拖动标签到图表边缘分屏，拖到中央合并</small></div>
      <div className="mn-list">{events.length ? events.map((evt,i) =>
        <button key={i} onClick={() => focus(evt.symbol)} disabled={!stocks[evt.symbol]}>
          <small>{stamp(evt.time)}</small><b>{evt.name}</b><small>{evt.symbol}</small><span>{evt.rule}</span>
          <strong>{evt.price.toFixed(2)}</strong>{evt.failed && <em>系统通知失败</em>}
        </button>) : <small className="mn-hint">暂无触发记录</small>}</div>
    </section>}
    {editing && <Editor title={!editing.length ? "添加盯盘股票" : editing.length === 1 ? stocks[editing[0]]?.name + " · 提醒设置" :
        "批量覆盖 " + editing.length + " 只股票的提醒设置"}
      ctx={ctx} stocks={stocks} ids={editing} busy={busy} error={error} close={() => {warn(""); edit(null);}}
      submit={(query, settings, resetStart) => mutate(editing.length ? "save" : "add", {symbols: editing, query, settings, resetStart})}/>}
    {removing && <div className="mn-cover"><div className="mn-dialog" role="dialog">
      <header>停止监控并移除选中的 {selected.length} 只股票？已触发的记录会保留。</header>
      <footer><span className="mn-spacer"/><button onClick={() => remove(false)}>取消</button>
        <button className="primary" disabled={busy} onClick={() => mutate("remove", {symbols: selected})}>确认移除</button></footer>
    </div></div>}
  </div>;
}
