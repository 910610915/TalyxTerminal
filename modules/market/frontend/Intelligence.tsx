import {useEffect, useState} from "react";
import {TxButton, TxInput, TxTabs, type Json, type ModuleContext} from "@talyx/sdk";
import {createClient, type IntelligenceResult, type IntelligenceSection, type IntelligenceRow} from "../public/ts/types";

import { BuyersBoard, FeedHeading, FlowBoard, NewsBoard, moment, money, tone } from "./IntelligenceBoard";
import { FundingOverview, Purchases, fundingStyles } from "./FundingOverview";
import { MarketPulse } from "./MarketPulse";
import { intelligenceBoardStyles } from "./intelligenceBoardStyles";

const tabs = ["市场涨什么", "全网聊什么", "主力买什么", "资金跟踪"];
const groups: Record<string, string> = {sectors:"行业涨幅榜", hot:"热门股票", trends:"财经相关热搜", headlines:"财经新闻", buyers:"当日主力净流入榜",
  filings:"公司公告", news:"关联新闻", intraday:"分时主力资金", daily:"历史主力净流入"};
const css = `
.mi {color:var(--tx-text);font:inherit;min-width:0}
.mi-board {height:100%;overflow:auto}
.mi-toolbar {position:sticky;top:0;background:var(--tx-bg);z-index:1}
.mi section,.mi header,.mi form,.mi .mi-hint {padding:10px 14px}
.mi section {border-top:1px solid var(--tx-line)}
.mi h3 {font:inherit;font-weight:600;margin:0}.mi small,.mi .mi-hint {color:var(--tx-text-2);font-size:.92em}
.mi .mi-item {display:grid;grid-template-columns:minmax(0,1fr) auto;gap:4px 12px;border-bottom:1px solid var(--tx-line);padding:7px 0;align-items:baseline}
.mi .mi-detail {grid-column:1/-1;color:var(--tx-text-2);line-height:1.5}
.mi a,.mi button.mi-link {color:inherit;text-align:left;background:none;border:0;padding:0;font:inherit;cursor:pointer;text-decoration:none}
.mi a:hover,.mi button.mi-link:hover {text-decoration:underline}
.mi .mi-num {font-variant-numeric:tabular-nums}.mi [data-tone=pos]{color:var(--tx-up)}.mi [data-tone=neg]{color:var(--tx-down)}
.mi form,.mi .mi-periods {display:flex;gap:8px;align-items:center;flex-wrap:wrap}.mi input{font:inherit;color:inherit;background:transparent;border:1px solid var(--tx-line);padding:5px 8px}
.mi .mi-periods {padding:8px 0}.mi .mi-periods span {padding-right:8px}
`;

function useFeed(ctx: ModuleContext, symbol?: string, asOf?: string, marketFunds = false): {data?:IntelligenceResult; error?:string} {
  const key = [symbol,asOf,marketFunds].join("|");
  const [state,setState] = useState<{key:string; data?:IntelligenceResult; error?:string}>({key:""});
  useEffect(() => {
    let live = true, timer:ReturnType<typeof setTimeout>;
    const fetch = async () => {
      try {
        const data = await createClient(ctx).read_intelligence({...(marketFunds && {marketFunds}), ...(symbol && {symbol}), ...(asOf && {asOf})});
        if (live) setState({key,data});
      } catch (e) {
        if (live) setState({key,error:e instanceof Error ? e.message : String(e)});
      } finally {
        if (live && !asOf) timer = setTimeout(fetch, 65_000);
      }
    };
    void fetch();
    return () => {live=false;clearTimeout(timer);};
  },[ctx,key,symbol,asOf,marketFunds]);
  return state.key === key ? state : {};
}

function Section({section, onStock, compact=false}: {section:IntelligenceSection;onStock?:(s:string)=>void;compact?:boolean}) {
  const {kind,rows} = section;
  const [expanded,setExpanded] = useState(false);
  const intervals = kind==="intraday" ? rows.filter(r => r.title.endsWith("0") || r.title.endsWith("5")) : rows;
  const visible = expanded ? intervals : intervals.slice(0,compact ? 3 : 12);
  function value(r:IntelligenceRow) {
    switch (kind) {
      case "intraday": return <span>五分钟 <b data-tone={tone(r.five)}>{money(r.five)}</b> · 累计 {money(r.amount)}</span>;
      case "daily": case "buyers": return <b data-tone={tone(r.amount)}>{money(r.amount)}</b>;
      case "sectors": return <span><b data-tone={tone(r.percent)}>{r.percent == null ? "—" : r.percent.toFixed(2)+"%"}</b>{r.up!=null && <> · {r.up} 涨 / {r.down} 跌</>}</span>;
      case "hot": case "trends": return <small>热度 {r.score ?? "—"}</small>;
      default: return r.at ? <small>{kind==="filings" ? moment(r.at).split(" ")[0] : moment(r.at)}</small> : null;
    }
  }
  return <section><h3>{kind==="buyers" && section.source.includes("样本") ? "热门股样本 · 当日主力净流入" : groups[kind]}</h3><small>{section.source}{section.asAt ? " · "+moment(section.asAt) : ""}</small>
    {section.note && <p role="status">{section.note}{rows.length ? " · 显示已缓存记录" : ""}</p>}
    {kind==="intraday" && section.source.includes("估算") && <p className="mi-detail">按新浪公布的主力净流入占比和成交额估算累计金额。五分钟金额取相邻两端之差，缺少端点时显示「—」。</p>}
    {kind==="daily" && rows.length>0 && <div className="mi-periods">{[3,5,10,20].map(n => {
      const slice=rows.slice(0,n);
      return <span key={n}>{n} 日 {slice.length===n && slice.every(r=>r.amount!=null) ? money(slice.reduce((s,r)=>s+r.amount!,0)) : "—"}</span>;
    })}</div>}
    {visible.map(row=><div className="mi-item" key={row.url ?? row.symbol ?? row.title}>
      {row.url ? <a href={row.url} target="_blank" rel="noopener noreferrer">{row.title} ↗</a> :
        row.symbol && onStock ? <TxButton size="sm" variant="quiet" className="mi-link" onClick={()=>onStock(row.symbol!)}>{row.title} · {row.symbol}</TxButton> :
        <span>{row.title}</span>}
      <span className="mi-num">{value(row)}</span>{row.detail && <small className="mi-detail">{row.detail}</small>}
    </div>)}
    {!rows.length && !section.note && <div>暂无记录</div>}
    {intervals.length>(compact?3:12) && <TxButton size="sm" variant="quiet" onClick={()=>setExpanded(!expanded)}>
      {expanded?"收起":"展开全部 "+intervals.length+" 条"}</TxButton>}
  </section>;
}

export function StockIntelligence({ctx,symbol,asOf,view="all",stockName}: {ctx:ModuleContext;symbol:string;asOf?:string;view?:"all"|"flows"|"news";stockName?:string}) {
  const {data,error} = useFeed(ctx,symbol,asOf,view!=="news");
  const sections = data?.sections.filter(s=>view!=="news" || s.kind==="news" || s.kind==="filings");
  return <div className={view==="news" ? "mi mi-news-detail" : "mi"}>{view==="all" && <style>{css+fundingStyles}</style>}<header className="mi-stock-head"><b>{stockName ? stockName+" · " : ""}{symbol}{view==="all" ? " · 信息差" : ""}</b>
    {asOf && <div><small>仅显示截至 {moment(Date.parse(asOf))} 已知的信息</small></div>}</header>
    {error && <div role="alert">{error}</div>}{!error && !data && <div className="mi-hint">正在读取{view==="flows"?"资金数据":view==="news"?"新闻和公告":"公告、新闻和资金"}…</div>}
    {sections && view!=="news" && <Purchases key={symbol} sections={sections}/>}
    {sections && (view==="flows" ? <FlowBoard key={symbol} sections={sections}/> : sections.filter(s=>s.kind!=="holder_purchases" && s.kind!=="insider_purchases").map(s=><Section key={symbol+s.kind} section={s} compact/>))}
  </div>;
}

export function IntelligencePanel({ctx, initial, onChange}: {ctx:ModuleContext; initial:Json; onChange:(state:Json)=>void}) {
  const saved = initial && typeof initial === "object" && !Array.isArray(initial) ? initial : {};
  const [tab,setTab] = useState(typeof saved.tab === "string" && tabs.includes(saved.tab) ? saved.tab : tabs[0]);
  const [symbol,setSymbol] = useState(typeof saved.symbol === "string" ? saved.symbol : "");
  const [detail,setDetail] = useState(typeof saved.detail === "string" && (tab===tabs[1] || tab===tabs[2]) ? saved.detail : "");
  const [draft,setDraft] = useState(""), [issue,setIssue]=useState("");
  useEffect(() => { onChange({tab, symbol, detail}); }, [onChange, tab, symbol, detail]);
  const {data,error} = useFeed(ctx,undefined,undefined,tab===tabs[3]);
  const [tracking,setTracking] = useState(false);
  const [stockName,setStockName] = useState("");
  const selectTab=(next:string)=>{setDetail("");setTracking(false);setDraft("");setIssue("");setTab(next);};
  const selectTrackedStock=(s:string,name="")=>{setTracking(true);setStockName(name);setSymbol(s);setDraft(s);setIssue("");};
  const sections=data?.sections ?? [];
  const buyers=sections.find(s=>s.kind==="buyers"), sectors=sections.find(s=>s.kind==="sectors");
  const stocks=[...(buyers?.rows??[]),...(sections.find(s=>s.kind==="hot")?.rows??[])];
  return <div className="mi mi-board"><style>{css+intelligenceBoardStyles+fundingStyles}</style><div className="mi-toolbar">
    <TxTabs label="信息差" value={tab} onChange={selectTab} options={tabs.map(value=>({value,label:value}))}/></div>
    <main className={tab===tabs[0]?"mi-content mp-content":"mi-content mf-content"}>{tab===tabs[3] ? <>
      <FeedHeading title="资金跟踪"/>
      <form onSubmit={e=>{e.preventDefault();const s=draft.trim().toUpperCase();
        const code=/^\d{6}$/.test(s) ? s+(/^(92|4|8)/.test(s)?".BJ":/^[569]/.test(s)?".SH":".SZ") : s;
        if (/^\d{6}\.(SH|SZ|BJ)$/.test(code)) selectTrackedStock(code);else setIssue("请输入六位 A 股代码，如 000425");}}>
        <label>股票代码 <TxInput value={draft} placeholder="000425.SZ" onChange={e=>setDraft(e.target.value)}/></label><TxButton type="submit" size="sm">查看资金</TxButton></form>
      {issue && <p role="alert">{issue}</p>}
      {tracking && symbol ? <><TxButton size="sm" variant="quiet" onClick={()=>{setTracking(false);setDraft("");setIssue("");}}>← 返回资金总览</TxButton>
        <StockIntelligence ctx={ctx} symbol={symbol} stockName={stockName || stocks.find(r=>r.symbol===symbol)?.title} view="flows"/></>
        : error ? <p role="alert">{error}</p> : data ? <FundingOverview sections={sections} onStock={selectTrackedStock}/> : <p role="status">正在读取市场资金…</p>}
    </> : <>
      {detail && <><div className="mi-detail-actions">
        <TxButton size="sm" variant="quiet" onClick={()=>setDetail("")}>← 返回{tab===tabs[1]?"热点列表":"主力净流入榜"}</TxButton>
        <TxButton size="sm" onClick={()=>{selectTab(tabs[3]);selectTrackedStock(detail,stocks.find(r=>r.symbol===detail)?.title);}}>在资金跟踪中打开</TxButton>
      </div><StockIntelligence ctx={ctx} symbol={detail} stockName={stocks.find(r=>r.symbol===detail)?.title} view={tab===tabs[1]?"news":"flows"}/></>}
      <div hidden={Boolean(detail)}>
      {error && <p role="alert">{error}</p>}{!data && !error && <div className="mi-hint">正在读取市场数据…</div>}
      {tab===tabs[0] && sectors && <MarketPulse ctx={ctx} sectors={sectors} sections={sections}/>}
      {tab===tabs[1] && data && <NewsBoard sections={sections} onStock={setDetail}/>}
      {tab===tabs[2] && buyers && <BuyersBoard section={buyers} onStock={setDetail}/>}
      </div>
    </>}</main>
  </div>;
}
