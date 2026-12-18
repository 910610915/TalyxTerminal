import {EventList} from "./Events22";
import { useState, type ReactNode } from "react";
import { TxButton, TxInput } from "@talyx/sdk";
import type { IntelligenceRow as Row, IntelligenceSection as Section } from "../public/ts/types";

export const moment = (ms: number) => new Date(ms).toLocaleString("zh-CN", {timeZone:"Asia/Shanghai", hour12:false});
export const tone = (n?: number | null) => n == null || n === 0 ? undefined : n > 0 ? "pos" : "neg";
export const money = (n?: number | null) => n == null ? "—" : (n > 0 ? "+" : "") +
  (Math.abs(n) < 0.005 ? (n===0?"0 元":n<0?"−不足 0.01 元":"不足 0.01 元") :
   Math.abs(n) < 10000 ? n.toFixed(2)+" 元" :
   Math.abs(n) >= 1e8 ? (n / 1e8).toFixed(2)+" 亿" : (n / 1e4).toFixed(2)+" 万");
const pct = (n?: number | null) => n == null ? "—" : (n > 0 ? "+" : "") + n.toFixed(2) + "%";

function Block({section:s,title,children}: {section:Section;title:string;children:ReactNode}) {
  return <section className="mi-block"><header><h3>{title}</h3><small>{s.source}{s.asAt ? " · "+moment(s.asAt) : ""}</small></header>
    {s.note && <p className="mi-notice" role="status">{s.note}{s.rows.length ? " · 显示已缓存记录" : ""}</p>}
    {s.rows.length ? children : !s.note && <p className="mi-muted">暂无记录</p>}</section>;
}

function Entry({r,onStock}: {r:Row;onStock?:(s:string)=>void}) {
  if (r.url) return <a href={r.url} target="_blank" rel="noopener noreferrer">{r.title}</a>;
  if (r.symbol && onStock) return <TxButton variant="quiet" type="button" className="mi-stock-link" onClick={()=>onStock(r.symbol!)}>{r.title}</TxButton>;
  return <span>{r.title}</span>;
}

function More({rows,limit,render}: {rows:Row[];limit:number;render:(r:Row,i:number)=>ReactNode}) {
  const [all,setAll] = useState(false);
  return <>{(all?rows:rows.slice(0,limit)).map(render)}
    {rows.length>limit && <TxButton size="sm" variant="quiet" onClick={()=>setAll(!all)}>{all?"收起":"展开全部 "+rows.length+" 条"}</TxButton>}</>;
}

export function SectorBoard({section:s}: {section:Section}) {
  const maximum = Math.max(.01,...s.rows.map(r=>Math.abs(r.percent??0)));
  return <Block section={s} title="行业涨幅榜"><div className="mi-rank-row mi-legend"><span>排名</span><span>行业</span><span>涨跌幅</span><span>行业广度</span></div>
    <More rows={s.rows} limit={12} render={(r,i)=><div className="mi-rank-row" key={r.title}>
      <small>{String(i+1).padStart(2,"0")}</small><strong>{r.title}</strong>
      <div className="mi-percent" data-tone={tone(r.percent)}><i style={{width:Math.abs(r.percent??0)/maximum*100+"%"}}/><b>{pct(r.percent)}</b></div>
      <small>{r.up!=null && r.down!=null ? r.up+" 涨 / "+r.down+" 跌" : r.detail?.split(" · ").at(-1) || "—"}</small>
    </div>}/></Block>;
}

export function FeedHeading({title,meta}:{title:string;meta?:string}) {
  return <header className="mf-heading"><h1>{title}</h1>{meta && <small>{meta}</small>}</header>;
}

function source(s:Section) {return s.source+(s.asAt?" · "+moment(s.asAt):"");}
const netSum=(rows:Row[])=>rows.reduce((v,r)=>v+(r.amount??0),0);

export function BuyersBoard({section:s,onStock}: {section:Section;onStock:(s:string)=>void}) {
  const [filter,setFilter]=useState(0);
  const positive=s.rows.filter(r=>(r.amount??0)>0);
  const groups=[{name:"全部上榜",rows:s.rows},{name:"上涨且净流入",rows:positive.filter(r=>(r.percent??0)>0)},{name:"下跌仍净流入",rows:positive.filter(r=>(r.percent??0)<0)}];
  const rows=groups[filter].rows;
  const measured=rows.filter(r=>r.amount!=null);
  const inflows=measured.filter(r=>r.amount!>0).sort((a,b)=>b.amount!-a.amount!);
  const total=netSum(inflows), top=netSum(inflows.slice(0,3));
  const peak=Math.max(1,...measured.map(r=>Math.abs(r.amount!)));
  return <div className="mf-page"><FeedHeading title="主力买什么" meta={source(s)}/>
    {s.note && <p className="mi-notice" role="status">{s.note}{s.rows.length?" · 显示已缓存记录":""}</p>}
    <div className="mf-filters">{groups.map((g,i)=><TxButton variant="quiet" type="button" aria-pressed={filter===i} key={g.name} onClick={()=>setFilter(i)}>
      <span>{g.name}</span><b>{g.rows.length}<small> 只</small></b><i style={{width:100*g.rows.length/Math.max(1,s.rows.length)+"%"}}/></TxButton>)}</div>
    <div className="mf-buy-grid"><section className="mf-card mf-focus"><small>{s.source.includes("样本")?"热门股样本":"当前上榜股票"}</small><h2>资金动向聚合</h2>
      <div className="mf-capital">{measured.slice(0,5).map((r,i)=><TxButton variant="quiet" type="button" key={r.symbol??r.title}
        disabled={!r.symbol} onClick={()=>onStock(r.symbol!)}>
        <small>{String(i+1).padStart(2,"0")}</small><strong>{r.title}</strong>
        <i><u data-tone={tone(r.amount)} style={{width:100*Math.abs(r.amount!)/peak+"%"}}/></i>
        <b data-tone={tone(r.amount)}>{money(r.amount)}</b></TxButton>)}</div>
      {!measured.length && <p className="mf-muted">当前筛选暂无资金记录</p>}</section>
      <section className="mf-card"><small>按当前筛选统计</small><h2>净流入集中度</h2>
      <div className="mf-distribution"><div className="mf-ring" style={{background:"conic-gradient(var(--tx-ember) "+(total?100*top/total:0)+"%, var(--tx-line) 0)"}}>
        <b>{total?(top/total*100).toFixed(1)+"%":"—"}<small>前三占比</small></b></div>
        <div className="mf-legend">{inflows.slice(0,3).map(r=><div key={r.symbol??r.title}><span>{r.title}</span>
          <b>{(100*r.amount!/total).toFixed(1)}%</b></div>)}</div></div>
      <p>净流入前三只合计 <b>{total?money(top):"—"}</b>，当前筛选中 {inflows.length} 只净流入股票合计 <b>{total?money(total):"—"}</b>。</p></section></div>
    <section className="mf-card"><small>{groups[filter].name}</small><h2>{s.source.includes("样本")?"热门股样本资金明细":"上榜股票资金明细"}</h2>
      <div className="mi-rank-row mi-legend"><span>排名</span><span>股票</span><span>主力净流入</span><span>涨跌幅</span></div>
      <More key={filter} rows={rows} limit={10} render={(r,i)=><div className="mi-rank-row" key={r.symbol??r.title}>
        <small>{String(i+1).padStart(2,"0")}</small><div><Entry r={r} onStock={onStock}/><small className="mi-code">{r.symbol}</small>{r.detail && <small>{r.detail}</small>}</div>
        <div className="mi-percent" data-tone={tone(r.amount)}><i style={{width:100*Math.abs(r.amount??0)/peak+"%"}}/><b>{money(r.amount)}</b></div><span data-tone={tone(r.percent)}>{pct(r.percent)}</span></div>}/>
      {!rows.length && <p className="mf-muted">暂无符合条件的股票</p>}</section></div>;
}

export function NewsBoard({sections,onStock}: {sections:Section[];onStock:(s:string)=>void}) {
  const news=sections.find(s=>s.kind==="headlines"), trends=sections.find(s=>s.kind==="trends"), hot=sections.find(s=>s.kind==="hot");
  const [selected,setSelected]=useState("");
  const policy=sections.find(s=>s.kind==="policy");
  const [ticker,setTicker]=useState("");
  const [invalid,setInvalid]=useState(false);
  const topics=trends?.rows??[];
  const peak=Math.max(1,...topics.map(r=>r.score??0));
  const active=topics.find(r=>r.title===selected)??topics[0];
  const stories=[...(news?.rows??[])].sort((a,b)=>(b.at??0)-(a.at??0));
  return <div className="mf-page mf-reader"><FeedHeading title="全网聊什么" meta={trends && source(trends)}/>
    <form className="mi-query22" onSubmit={e=>{e.preventDefault();let c=ticker.trim().toUpperCase();
      if (/^[0-9]{6}$/.test(c)) c+=/^(92|4|8)/.test(c)?".BJ":/^[569]/.test(c)?".SH":".SZ";
      if(!/^[0-9]{6}\.(SH|SZ|BJ)$/.test(c)){setInvalid(true);return;}
      setInvalid(false);onStock(c);}}>
      <label>个股事件 <TxInput placeholder="输入 A 股代码" value={ticker} onChange={e=>setTicker(e.target.value)}/></label>
      <TxButton type="submit" size="sm">查看新闻和公告</TxButton>
      {invalid && <small role="alert">请输入六位 A 股代码，如 000425</small>}
    </form>
    {trends && <section className="mf-card mf-focus mf-topics"><small>{trends.source}</small><h2>热议话题</h2>
      {trends.note && <p className="mi-notice">{trends.note}{topics.length?" · 显示已缓存记录":""}</p>}
      <div className="mf-heat">{topics.map((r,i)=><TxButton variant="quiet" type="button" aria-pressed={active===r}
          key={r.url??r.title} onClick={()=>setSelected(r.title)}>
          <b>{String(i+1).padStart(2,"0")}</b><span>{r.title}</span>
          <small>{r.score==null?"—":r.score>=10000?(r.score/10000).toFixed(1)+"万":r.score.toLocaleString("zh-CN")}</small>
          <i aria-hidden="true"><u style={{width:100*Math.max(0,r.score??0)/peak+"%"}}/></i>
        </TxButton>)}</div>
      {active?<div className="mf-topic-detail"><small>来源热度 · {active.score?.toLocaleString("zh-CN")??"—"}</small>
        <h3>{active.title}</h3>{active.detail && <p>{active.detail}</p>}
        {active.url && <a href={active.url} target="_blank" rel="noopener noreferrer">查看话题原文 ↗</a>}</div>:<p>暂无财经相关热搜</p>}</section>}
    {policy && <EventList section={policy} heading="政策动态"/>}
    <div className="mf-news-grid">{news && <Block section={news} title="财经快讯时间线"><More rows={stories} limit={8} render={r=>
    <article className="mi-story" key={r.url??r.title}><time className="mi-time" title={r.at?moment(r.at):undefined}>{r.at?new Date(r.at+28800000).toISOString().slice(5,16).replace("T"," "):"时间未提供"}</time>
      <strong><Entry r={r}/></strong>{r.detail && <p>{r.detail}</p>}</article>}/></Block>}
      {hot && <Block section={hot} title="个股关注榜"><More rows={hot.rows} limit={6} render={(r,i)=><div className="mi-topic" key={r.symbol??r.title}>
        <small>{String(i+1).padStart(2,"0")}</small><div><Entry r={r} onStock={onStock}/><small className="mi-code">{r.symbol}{r.score!=null?" · 热度 "+r.score.toLocaleString("zh-CN"):""}</small>
        {r.detail && <details><summary>热度解读</summary>{r.detail}</details>}</div></div>}/></Block>}</div></div>;
}

function FlowPlot({rows,intraday}: {rows:Row[];intraday:boolean}) {
  const points=rows.filter(r=>r.amount!=null && r.at!=null).slice().reverse();
  if (!points.length) return null;
  const max=Math.max(0,...points.map(r=>r.amount!)),min=Math.min(0,...points.map(r=>r.amount!));
  const y=(v:number)=> 9+ (max-v)/(max-min||1)*100;
  const n=points.length, zero=y(0);
  const minute=(r:Row)=>{const [h,m]=r.title.slice(11,16).split(":").map(Number);return h*60+m;};
  const x=(r:Row,i:number)=>intraday?8+484*Math.min(240,Math.max(0,minute(r)-570-(minute(r)>=780?90:0)))/240:8+(i+.5)*484/n;
  const path=points.map((r,i)=>{
    const move=i===0 || r.at!-points[i-1].at!>5*60000;
    return (move?"M":"L")+x(r,i)+" "+y(r.amount!);
  }).join(" ");
  return <figure className="mi-plot"><div className="mi-axis"><small>{money(max)}</small><small>{money(min)}</small></div>
    <svg viewBox="0 0 500 118" preserveAspectRatio="none" role="img" aria-label={intraday?"盘中累计主力净流入曲线":"最近交易日主力净流入柱状图"}>
      <path className="mi-grid" d={`M0 9H500 M0 59H500 M0 109H500`}/><path className="mi-zero" d={`M0 ${zero}H500`}/>
      {intraday?<><path className="mi-line" d={path}/>{points.map((r,i)=><circle cx={x(r,i)} cy={y(r.amount!)} r="1.5" key={r.at} fill="var(--tx-ember)"><title>{r.title} · {money(r.amount)}</title></circle>)}</>
        :points.map((r,i)=><rect key={r.at} x={x(r,i)-155/n} y={Math.min(zero,y(r.amount!))} width={310/n} height={Math.max(1,Math.abs(zero-y(r.amount!)))} fill={r.amount!>=0?"var(--tx-up)":"var(--tx-down)"}><title>{r.title} · {money(r.amount)}</title></rect>)}
    </svg><figcaption><span>{intraday?"09:30":points[0].title}</span>{intraday && <span>11:30 / 13:00</span>}<span>{intraday?"15:00":points[n-1].title}</span></figcaption></figure>;
}

export function FlowBoard({sections}: {sections:Section[]}) {
  const [period,setPeriod]=useState(20);
  const daily=sections.find(s=>s.kind==="daily"), intra=sections.find(s=>s.kind==="intraday");
  const sample=(daily?.rows??[]).slice(0,period).filter(r=>r.amount!=null);
  const up=sample.filter(r=>r.amount!>0).length,down=sample.filter(r=>r.amount!<0).length;
  const denom=sample.length||1;
  const date=intra?.rows[0]?.title.slice(0,10);
  const intervals=(intra?.rows??[]).filter(r=>r.title.startsWith(date??"") && /[05]$/.test(r.title) && r.five!=null);
  const moves=[...intervals].sort((a,b)=>Math.abs(b.five!)-Math.abs(a.five!)).slice(0,4);
  return <div className="mf-page"><div className="mf-flow-summary"><section className="mf-card mf-focus"><small>历史每日主力净额 · 按天计数</small><h2>近期资金倾向</h2>
    <div className="mf-period">{[5,10,20].map(n=><TxButton variant="quiet" type="button" aria-pressed={period===n} onClick={()=>setPeriod(n)} key={n}>近 {n} 日</TxButton>)}</div>
    <div className="mf-distribution"><div className="mf-ring" role="img" aria-label={`净流入 ${up} 天，净流出 ${down} 天，持平 ${sample.length-up-down} 天`} style={{background:`conic-gradient(var(--tx-up) 0 ${100*up/denom}%,var(--tx-down) 0 ${100*(up+down)/denom}%,var(--tx-line) 0)`}}><b>{sample.length}<small>有数据天数</small></b></div>
      <div><span className="mf-tag" data-tone="pos">净流入 {up} 天</span><span className="mf-tag" data-tone="neg">净流出 {down} 天</span><small>持平 {sample.length-up-down} 天</small>
      <p>样本累计 <b data-tone={sample.length?tone(netSum(sample)):undefined}>{sample.length?money(netSum(sample)):"—"}</b></p></div></div>
    <small>{daily && source(daily)}</small></section>
    <section className="mf-card"><small>{date??"盘中资金"} · 五分钟净额</small><h2>资金变动较大的时段</h2>
      {moves.map(r=><div className="mf-move" key={r.at}><time>{r.title.slice(11,16)}</time><span>{r.five!>0?"净流入":r.five!<0?"净流出":"持平"}</span><b data-tone={tone(r.five)}>{money(r.five)}</b></div>)}
      {moves.length?<small>按五分钟净额的绝对值排序 · {intra?.source}</small>:<p className="mf-muted">暂无可计算的五分钟区间</p>}</section></div>
    <div className="mi-flow-layout">{["intraday","daily"].map(kind=>{
    const s=sections.find(x=>x.kind===kind); if(!s)return null;
    const intraday=kind==="intraday",latest=s.rows[0];
    const rows=intraday?s.rows.filter(r=>r.title.slice(0,10)===latest?.title.slice(0,10)):s.rows.slice(0,period);
    return <Block key={kind} section={s} title={intraday?"盘中累计主力净流入":"近 "+period+" 个交易日主力净流入"}>
      {intraday?<div className="mi-flow-stat"><b data-tone={tone(latest?.amount)}>{money(latest?.amount)}</b><small>{latest?.title}</small></div>
        :<div className="mi-horizons">{[3,5,10,20].map(n=>{
          const a=s.rows.slice(0,n); const total=a.length===n && a.every(r=>r.amount!=null)?netSum(a):null;
          return <div key={n}><small>{n} 日累计</small><b data-tone={tone(total)}>{money(total)}</b></div>;
        })}</div>}
      <FlowPlot rows={rows} intraday={intraday}/>
      {intraday && s.source.includes("估算") && <p className="mi-muted">按披露的净流入占比与成交额估算；五分钟净额取相邻端点之差。</p>}
      <details className="mi-ledger"><summary>{intraday?"五分钟明细":"历史每日明细"}</summary>
        <div className="mi-ledger-row mi-legend"><span>时间</span>{intraday && <span>五分钟净额</span>}<span>{intraday?"累计净额":"当日净额"}</span></div>
        <More rows={intraday?rows.filter(r=>/[05]$/.test(r.title)):s.rows} limit={10} render={r=><div className="mi-ledger-row" key={r.title}>
          <span>{r.title}</span>{intraday && <b data-tone={tone(r.five)}>{money(r.five)}</b>}<b data-tone={tone(r.amount)}>{money(r.amount)}</b></div>}/>
      </details></Block>;
  })}</div></div>;
}
