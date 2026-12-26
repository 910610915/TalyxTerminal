import {StatementBrief} from "../StatementBrief";
import { useState } from "react";
import { AlertEvidence } from "./AlertEvidence";
import { type ModuleContext, TxButton, TxInspector, TxSegmented } from "@talyx/sdk";
import { stamp, type Snapshot } from "./types";

type Alert = Snapshot["events"][number];
type Filter = "all" | "stock" | "important";
const options: {value: Filter; label: string}[] = [
  {value: "all", label: "全部"}, {value: "stock", label: "当前股票"}, {value: "important", label: "重要"},
];

function eventId(e: Alert) {
  return [e.symbol, e.time, e.rule].join("|");
}

export function AlertHistory({ctx, events, stocks, visible, close, focus}: {
  ctx: ModuleContext; events: Alert[]; stocks: Snapshot["config"]["stocks"]; visible: string[];
  close(): void; focus(symbol: string): void;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  // Keep the same item open when a new event arrives at the top.
  const [expanded, setExpanded] = useState<string | null>(() => events.length ? eventId(events[0]) : null);
  const rows = events.filter(e => filter === "all" || (filter === "stock" ? visible.includes(e.symbol) : e.level === 2));
  return <TxInspector header={<div className="mn-history-head">
    <div className="mn-history-line"><b>提醒记录</b><small>{rows.length} 条</small><span className="mn-spacer"/>
      <TxButton variant="quiet" aria-label="收起记录" onClick={close}>×</TxButton></div>
    <TxSegmented label="筛选提醒记录" size="sm" value={filter} options={options}
      onChange={next => { setFilter(next); setExpanded(null); }}/>
  </div>} footer={<div className="mn-history-foot">最近 100 条 · 北京时间</div>}>
    {rows.map(e => {
      const id = eventId(e), open = expanded === id;
      const level = e.level == null ? "自定义" : ["记录", "方向", "重要"][e.level];
      const rule = e.rule.startsWith(level + " · ") ? e.rule.slice(level.length + 3) : e.rule;
      const info = e.explanation;
      return <div key={id} className="mn-event" data-active={open}>
        <TxButton className="mn-summary" variant="quiet" aria-expanded={open} onClick={() => setExpanded(open ? null : id)}>
          <span className="mn-history-line"><small>{stamp(e.time)}</small><b>{e.name}</b>
            <span className="mn-spacer"/><strong>{e.price.toFixed(2)}</strong></span>
          <span className="mn-history-line"><span className="mn-level" data-important={e.level === 2}>{level}</span>
            <span>{rule}</span><span className="mn-spacer"/><small>{open ? "收起 ∧" : "详情 ∨"}</small></span>
          {e.failed && <em>系统通知失败</em>}
        </TxButton>
        {open && <div className="mn-detail">
          {e.level != null && <AlertEvidence ctx={ctx} event={e}/>}
          {e.level != null && Number.isFinite(e.time) && e.time>0 && e.time<=Date.now() && <StatementBrief ctx={ctx} symbol={e.symbol} asOf={new Date(e.time).toISOString()}/>}
          {info ? <>
            <small className="mn-context">同期市场与消息</small>
            <b>{info.verdict}</b>
            {info.lines.map((line, i) => <div key={i}>{line}</div>)}
            {info.clues.map((x, i) => <div className="mn-clue" key={i}>
              <small>{x.label}</small><br/>
              {x.url ? <a href={x.url} target="_blank" rel="noopener noreferrer">{x.title} ↗</a> : x.title}
              <div>{x.reason}</div></div>)}
            {info.clues.length > 0 && <small>仅用预警时已收录的线索。关注度不代表涨跌概率，相关性不代表因果。</small>}
          </> : e.level == null && <div>触发价 {e.price.toFixed(2)} 元 · {e.rule}</div>}
          <div className="mn-history-line"><small>{e.symbol}</small><span className="mn-spacer"/>
            {stocks[e.symbol] ? <TxButton variant="quiet" onClick={() => focus(e.symbol)}>切换到该股 ↗</TxButton>
              : <small>已移出盯盘</small>}</div>
        </div>}
      </div>;
    })}
    {!rows.length && <small className="mn-hint">{events.length ? "没有匹配的提醒" : "暂无触发记录"}</small>}
  </TxInspector>;
}
