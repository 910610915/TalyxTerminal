import { usePanelBack } from "@talyx/sdk";
import { TxButton, TxSelect, TxInput, TxSplit } from "@talyx/sdk";
import { useEffect, useRef, useState } from "react";
import { TxIcon, TxPopover, TxSwitch, type ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";
import { PushSettings } from "./PushSettings";
import { Editor } from "./Editor";
import { Sheets, stale } from "./Sheets";
import { grid, group, leaves, mapGroups, reconcile, type Layout } from "./layout";
import { AlertHistory } from "./AlertHistory";
import { pct, tone, type Config, type Snapshot } from "./types";
import { styles } from "./styles";
import { restoreViews, setPeriod, syncOptions, type LayoutSyncOptions, type Views, type SavedLayout } from "./views";

const switches: [keyof LayoutSyncOptions, string, string][] = [
  ["symbol", "代码", "开启同股多周期，切换股票时所有分屏一起切换。关闭后恢复多股布局。"],
  ["interval", "间隔", "切换周期时，其他可见图表也切换到相同周期。"],
  ["crosshair", "十字光标", "移动鼠标，在其他图表标出对应时刻。"],
  ["time", "时间", "单击 K 线，让其他图表定位到对应时刻。"],
  ["dateRange", "日期范围", "拖动或缩放时，其他图表跟随显示相同的交易时段。"],
];

export function MonitorPanel({ctx}: {ctx: ModuleContext}) {
  const [snap, show] = useState<Snapshot>();
  const [tree, setTree] = useState<Layout>(group([]));
  const [views, setViews] = useState<Views>(() => restoreViews(group([])));
  const [selected, select] = useState<string[]>([]);
  const [editing, edit] = useState<string[] | null>(null);
  const [pushing, push] = useState(false);
  const [removing, remove] = useState(false);
  const [busy, wait] = useState(false);
  const [error, warn] = useState("");
  const [offline, disconnected] = useState(false);
  const [history, toggleHistory] = useState(true);
  const [sidebar, toggleSidebar] = useState(true);
  const [panelWidth, setPanelWidth] = useState(335);
  const [width, setWidth] = useState(0);
  const root = useRef<HTMLDivElement>(null);
  const loaded = !!snap;
  useEffect(() => {
    const node = root.current;
    if (!node) return;
    const measure = () => setWidth(node.clientWidth);
    const observer = new ResizeObserver(measure);
    observer.observe(node);
    measure();
    return () => observer.disconnect();
  }, [loaded]);
  const showList = sidebar && (!history || width >= 1200);
  const [menu, setMenu] = useState(false);
  const [refresh, reload] = useState(0);
  const revision = useRef(-1);
  const symbols = Object.keys(snap?.config.stocks ?? {});
  const visible = views.single ? [views.symbol] : leaves(tree).map(g => g.active).filter(Boolean);
  const key = visible.join(",");
  const latest = useRef(tree);
  function change(next: Layout, focus?: string) {
    latest.current = next; setTree(next);
    setViews(prev => restoreViews(next, focus ? {...prev, symbol: focus} : prev));
  }
  useEffect(() => {
    let gone = false, timer = 0;
    async function poll() {
      try {
        const data = await panelCall<Snapshot>(ctx, "monitor", {visible: key ? key.split(",") : []});
        if (gone || data.config.revision < revision.current) return;
        if (revision.current !== data.config.revision) {
          const {views: saved, ...layout}: SavedLayout = data.layout ?? latest.current;
          const next = reconcile(layout, Object.keys(data.config.stocks));
          latest.current = next; setTree(next);
          setViews(restoreViews(next, saved));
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
      panelCall(ctx, "monitor", {action: "layout", layout: {...tree, views}}).catch(() => warn("分屏布局保存失败"));
    }, 180);
    return () => window.clearTimeout(id);
  }, [tree, views, ctx]);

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
      change(focus && !views.single ? mapGroups(next, g => g.tabs.includes(focus) ? {...g, active: focus} : g) : next, focus);
      show(prev => prev && {...prev, config: result.config});
      select([]); edit(null); remove(false); reload(i => i + 1);
    } catch { warn("操作未完成，请检查行情服务后重试"); }
    finally { wait(false); }
  }
  // Remember an explicit jump from a notification, never a quote refresh or a layout resize.
  const [jump, setJump] = useState<{from:string; to:string; single:boolean} | null>(null);
  const canReturn = jump && jump.single === views.single && (views.single
    ? jump.to === views.symbol && symbols.includes(jump.from)
    : leaves(tree).some(leaf => leaf.active === jump.to && leaf.tabs.includes(jump.from)));
  useEffect(() => { if (jump && !canReturn) setJump(null); }, [jump, canReturn]);
  const returnToAlerts = () => {
    if (!jump || !canReturn) return false;
    focus(jump.from);
    toggleHistory(true);
    return true;
  };
  usePanelBack(ctx, () => {
    if (pushing) { push(false); return true; }
    if (editing || removing || menu) return true;
    if (returnToAlerts()) return true;
    if (views.single) { sync("symbol", false); return true; }
    return false;
  });
  if (!snap) return <div>{offline ? "行情服务连接失败，正在重试…" : "正在加载盯盘…"}</div>;
  const {config: {stocks}, quotes, events} = snap;
  const enabled = symbols.filter(s => stocks[s].enabled).length;
  function openEditor(ids: string[]) { warn(""); edit(ids); }
  function focus(s: string) {
    setJump(null);
    if (views.single) setViews(prev => ({...prev, symbol:s}));
    else change(mapGroups(tree, g => g.tabs.includes(s) ? {...g, active: s} : g), s);
  }
  function sync(key: keyof LayoutSyncOptions, enabled: boolean) {
    setViews(prev => {
      if (key === "symbol") return restoreViews(tree, {...prev, single:enabled});
      const mode = prev.single ? "together" : "separate";
      return {...prev, [mode]: {...prev[mode], [key]:enabled}};
    });
  }
  const add = <TxButton variant="quiet" className="primary" onClick={() => openEditor([])}>＋ 添加股票</TxButton>;
  return <div className="mn" ref={root}>
    <style>{styles}</style>
    <header>
      <div className="mn-line">
        <TxIcon name="bell"/><b>盯盘</b>
        <small>腾讯财经 · {snap.session}　已开启 {enabled} / {symbols.length}</small>
        {symbols.length > 0 && <>
          <TxButton variant="quiet" aria-pressed={showList} onClick={() => {
            if (width < 1200 && history) toggleHistory(false);
            toggleSidebar(!showList);
          }}>列表</TxButton>
          <TxButton variant="quiet" aria-pressed={views.single} className="mn-mode" onClick={() => sync("symbol", !views.single)}
            title={views.single ? "恢复之前的多股标签和分屏" : "用当前股票同时查看多个周期，共用原提醒"}>
            {views.single ? "返回多股" : "同股多周期"}
          </TxButton>
          <TxSelect aria-label="图表布局" value="" onChange={e => {
            const count = Number(e.target.value);
            if (views.single) setViews(prev => ({...prev, count}));
            else change(grid(symbols, count));
          }}>
            <option value="" disabled>布局 · {views.single ? views.count : visible.length} 屏</option>
            {(views.single ? [2,4,6] : [1,2,4,8]).map(n => <option key={n} value={n} disabled={!views.single && n > symbols.length}>{n === 1 ? "合并为标签页" : n + " 屏"}</option>)}
          </TxSelect>
          <TxPopover label="图表联动" open={menu} onOpenChange={setMenu} className="mn-sync" trigger={<TxButton variant="quiet">图表联动</TxButton>}>
            <b>在布局中同步</b>
            {switches.map(([key, label, hint]) => <div key={key}>
              <TxSwitch label={label} checked={syncOptions(views)[key]} onCheckedChange={checked => sync(key,checked)}/>
              <small>{hint}</small>
            </div>)}
            {views.single && <div>
              <TxSwitch label="同步画线" checked={views.syncDrawings} onCheckedChange={checked=>setViews(v=>({...v,syncDrawings:checked}))}/>
              <small>新画线同步到同一股票的各周期。选中已有画线，可单独设置同步。</small>
            </div>}
          </TxPopover>
        </>}
      </div>
      <div className="mn-line">
        {snap.smart && <>
          <TxSelect aria-label="智能预警" title="独立于自定义条件。智能预警按已收盘分钟计算，使用前 3 个完整交易日作为基准。重要异动合并弹窗，方向提醒可选静默合并弹窗，普通放量只记入面板。开启后为已启用的沪深股票读取腾讯和新浪分钟线。异动解读按需对比沪深 300，同行不足时自动补充行业样本。参照股不触发提醒。临近分钟收盘的同股同向自定义提醒最多等 5 秒合并，原始记录分别保留。"
            disabled={busy} value={snap.smart.mode} onChange={async e => {
              const mode=e.target.value;
              wait(true); warn("");
              try {
                const smart=await panelCall<NonNullable<Snapshot["smart"]>>(ctx,"monitor",{action:"smart",mode});
                show(prev=>prev && {...prev, smart}); reload(n=>n+1);
              } catch {warn("智能预警设置未保存");} finally {wait(false);}
            }}>
            <option value="off">智能预警 · 关</option>
            <option value="important">智能预警 · 仅重要弹窗</option>
            <option value="direction">智能预警 · 含方向弹窗</option>
          </TxSelect>
          {snap.smart.mode!=="off" && <small title="已收盘分钟独立识别。主源腾讯，备用新浪。切换后不混算两家行情。">{snap.smart.status}</small>}
        </>}
        <TxButton variant="quiet" aria-pressed={!!snap.pushEnabled} title={snap.pushPending ? "偏好已保存，选择通知渠道后才能发送" : "推送智能预警和自定义提醒到已配置的通知渠道"}
          onClick={() => push(true)}>消息推送{snap.pushPending ? " · 待配置" : snap.pushEnabled ? " · 开" : ""}</TxButton>
        {canReturn && <TxButton variant="quiet" onClick={returnToAlerts}>← 返回{jump && stocks[jump.from]?.name || "提醒记录"}</TxButton>}
        <TxButton variant="quiet" className="mn-mode" aria-pressed={history} onClick={() => toggleHistory(!history)}>提醒记录 · {events.length}</TxButton>
        {add}
      </div>
    </header>
    {(offline || snap.error || (error && !editing)) && <em role="alert" className="mn-warning">{offline ? "行情服务断开，正在重试" : (!editing && error) || snap.error}</em>}
    <TxSplit sideLabel="提醒记录" sidePosition="end" min={300} max={535}
      mainMin={showList ? 880 : 650} width={panelWidth} onWidth={setPanelWidth} sideHidden={!history}
      side={<AlertHistory ctx={ctx} events={events} stocks={stocks} visible={visible} close={() => toggleHistory(false)}
        focus={symbol => {
          const from = views.single ? views.symbol : leaves(tree).find(leaf => leaf.tabs.includes(symbol))?.active;
          focus(symbol);
          if (from && (from !== symbol || width <= 760)) setJump({from, to:symbol, single:views.single});
          if (width <= 760) toggleHistory(false);
        }}/>}>
      <div className="mn-main">
        {showList && !!symbols.length && <aside>
          <div className="mn-tools">
            <label><TxInput type="checkbox" checked={selected.length === symbols.length}
              onChange={e => select(e.target.checked ? symbols : [])}/> {selected.length ? selected.length + " 只" : "全选"}</label>
            <span className="mn-spacer"/>
            {selected.length ? <>
              <TxButton variant="quiet" onClick={() => openEditor(selected)}>设置</TxButton>
              <TxButton variant="quiet" disabled={busy} onClick={() => mutate("enable", {symbols: selected, enabled: !selected.every(s => stocks[s]?.enabled)})}>
                {selected.every(s => stocks[s]?.enabled) ? "暂停" : "开启"}</TxButton>
              <TxButton variant="quiet" onClick={() => remove(true)}>移除</TxButton>
            </> : <small>现价 / 涨跌幅</small>}
          </div>
          <div className="mn-list">{symbols.map(s => {
            const q = quotes[s], stock = stocks[s];
            return <div key={s} className="mn-stock" data-active={visible.includes(s)}>
              <TxInput type="checkbox" aria-label={"选择" + stock.name} checked={selected.includes(s)}
                onChange={e => select(e.target.checked ? [...selected,s] : selected.filter(id => id !== s))}/>
              <TxButton variant="quiet" onClick={() => focus(s)} className="mn-open">
                <span><b>{stock.name}</b><small>{s}</small></span>
                <span style={{color: tone(q)}}>{q?.price.toFixed(2) ?? "—"}<small>{!stock.enabled ? "已暂停" : stale(snap,s) ? "延迟" : pct(q)}</small></span>
              </TxButton>
              <TxButton variant="quiet" title={"设置提醒 · " + stock.name} onClick={() => openEditor([s])}><TxIcon name="bell"/>{stock.rules.length}</TxButton>
            </div>;
          })}</div>
          <small className="mn-hint">交易时段约 3 秒取一次报价。切换页面后继续监控，完全退出 TALYX 后停止。</small>
          {snap.smart && snap.smart.mode!=="off" && <small className="mn-hint" title="补充样本只用于解读，不加入盯盘。两类触发记录分别保留。">解读参考沪深 300 和同业样本。同股同分钟同向提醒最多等 5 秒合并。</small>}
        </aside>}
        <div className="mn-stage">
          {symbols.length ? <Sheets tree={tree} snap={snap} change={change} edit={s => openEditor([s])}
            views={views} update={setViews} focus={focus}
            onPeriod={(id,p) => setViews(prev => setPeriod(prev,id,p,tree))}/> :
            <div className="mn-center"><TxIcon name="bell"/><b>添加第一组盯盘股票</b>
              <small>输入多只 A 股或导入自选，设置提醒后自动打开分钟图。</small>{add}</div>}
        </div>
      </div>
    </TxSplit>
    {pushing && <PushSettings ctx={ctx} close={() => push(false)} saved={(enabled, pending) => {
      show(prev => prev && {...prev, pushEnabled: enabled && !pending, pushPending: pending}); push(false); reload(n => n + 1);
    }}/>}
    {editing && <Editor title={!editing.length ? "添加盯盘股票" : editing.length === 1 ? stocks[editing[0]]?.name + " · 提醒设置" :
        "批量覆盖 " + editing.length + " 只股票的提醒设置"}
      ctx={ctx} stocks={stocks} ids={editing} busy={busy} error={error} close={() => {warn(""); edit(null);}}
      submit={(query, settings, resetStart) => mutate(editing.length ? "save" : "add", {symbols: editing, query, settings, resetStart})}/>}
    {removing && <div className="mn-cover"><div className="mn-dialog" role="dialog">
      <header>停止监控并移除选中的 {selected.length} 只股票？已触发的记录会保留。</header>
      <footer><span className="mn-spacer"/><TxButton variant="quiet" onClick={() => remove(false)}>取消</TxButton>
        <TxButton variant="quiet" className="primary" disabled={busy} onClick={() => mutate("remove", {symbols: selected})}>确认移除</TxButton></footer>
    </div></div>}
  </div>;
}
