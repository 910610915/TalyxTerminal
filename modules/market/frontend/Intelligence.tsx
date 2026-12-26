import {StatementBrief} from "./StatementBrief";
import {usePageBack} from "./usePageBack";
import {EventList} from "./Events22";
import {useEffect, useState} from "react";
import {TxButton, TxSearch, TxTabs, type Json, type ModuleContext} from "@talyx/sdk";
import {createClient, type IntelligenceResult, type IntelligenceSection, type IntelligenceRow} from "../public/ts/types";

import { BuyersBoard, FeedHeading, FlowBoard, NewsBoard, moment, money, tone } from "./IntelligenceBoard";
import { FundingOverview, Purchases, fundingStyles } from "./FundingOverview";
import { FundTracker, restoreFunds, type FundPick } from "./FundTracker";
import { MarketPulse } from "./MarketPulse";
import { intelligenceBoardStyles } from "./intelligenceBoardStyles";

const tabs = ["市场涨什么", "全网聊什么", "主力买什么", "资金跟踪"];
const groups: Record<string, string> = {sectors:"行业涨幅榜", hot:"热门股票", trends:"财经相关热搜", headlines:"财经新闻", buyers:"当日主力净流入榜",
  filings:"公司公告", news:"关联新闻", intraday:"分时主力资金", daily:"历史主力净流入",
  fy_up:"涨停池", fy_burst:"炸板池", fy_reasons:"异动解读 · 线索待核实", fy_indices:"行业概念",
  fy_hot:"日热榜", fy_hour:"小时热榜", fy_surge:"小时飙升榜"};
import {insightLayout} from "./insightLayout";
const css = `
.mi {color:var(--tx-text);font:inherit;min-width:0}
.mi-board {height:100%;overflow:auto}
.mi .fy-tabs {display:flex;flex-wrap:wrap;gap:8px;padding:6px 12px 12px;align-items:flex-start}
.mi .fy-tabs details {flex:1 1 185px;min-width:0;background:var(--tx-panel);border:1px solid var(--tx-line);border-radius:10px}
.mi .fy-tabs summary {cursor:pointer;padding:10px 14px;font-weight:600}
.mi .fy-action{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:6px}
.mi .fy-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(240px,100%),1fr));column-gap:24px;margin-top:8px}
.mi .fy-grid>div{display:flex;justify-content:space-between;gap:10px;align-items:center;padding:8px 0;border-top:1px solid var(--tx-line);font-variant-numeric:tabular-nums}
.mi .fy-grid small{display:block;margin-top:2px}
.mi .fy-grid span:last-child{text-align:right;white-space:nowrap}
.mi .fy-tabs summary:hover {color:var(--tx-text);text-decoration:underline;text-underline-offset:3px}
.mi .fy-tabs details[open] {flex-basis:100%;order:1}
.mi .fy-tabs section {max-height:55vh;overflow:auto}
.mi .fy-tabs .mi-detail {white-space:normal;overflow-wrap:anywhere}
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
      let delay = 65_000;
      try {
        const data = await createClient(ctx).read_intelligence({...(marketFunds && {marketFunds}), ...(symbol && {symbol}), ...(asOf && {asOf})});
        if (symbol && data.symbol?.toUpperCase()!==symbol.toUpperCase()) throw new Error("返回代码与查询不一致，请重新查询");
        if (data.sections.some(s=>s.kind==="fy_status" && s.note?.includes("同步中"))) delay=15_000;
        if (live) setState({key,data});
      } catch (e) {
        if (live) setState({key,error:e instanceof Error ? e.message : String(e)});
      } finally {
        if (live && !asOf) timer = setTimeout(fetch, delay);
      }
    };
    void fetch();
    return () => {live=false;clearTimeout(timer);};
  },[ctx,key,symbol,asOf,marketFunds]);
  return state.key === key ? state : {};
}

function SectorList({section}:{section:IntelligenceSection}) {
  const [term,setTerm]=useState("");
  const [filter,setFilter]=useState("全部");
  const [ascending,setAscending]=useState(false);
  const [size,setSize]=useState(30);
  const rows=section.rows.filter(r=>(filter==="全部" || r.detail?.startsWith(filter+" · ")) &&
    (r.title+" "+r.detail).toUpperCase().includes(term.trim().toUpperCase()))
    .sort((a,b)=>((a.percent??0)-(b.percent??0))*(ascending?1:-1));
  return <section className="fy-sectors">
    <div className="fy-action">
      <TxTabs label="板块类别" value={filter} onChange={v=>{setFilter(v);setSize(30);}}
        options={["全部","行业","概念"].map(value=>({value,label:value}))}/>
      <TxSearch aria-label="搜索板块" placeholder="搜索板块名称或代码" value={term}
        onValueChange={value=>{setTerm(value);setSize(30);}}/>
      <TxButton size="sm" variant="quiet" onClick={()=>setAscending(!ascending)}>涨跌幅 {ascending?"↑":"↓"}</TxButton>
      <small>{rows.length} 个 · {section.source}</small>
    </div>
    <small>{section.note}</small>
    <div className="fy-grid">
      {rows.slice(0,size).map(r=><div key={r.detail?.split(" · ")[1] ?? r.title}>
        <span>{r.title}<small>{r.detail?.split(" · ").slice(0,2).join(" · ")}</small></span>
        <span><b data-tone={tone(r.percent)}>{r.percent==null?"—":(r.percent>0?"+":"")+r.percent.toFixed(2)+"%"}</b>
          <small>{r.at?moment(r.at).split(" ").pop():""}</small></span>
      </div>)}
    </div>
    {!rows.length && <p>未找到匹配的板块</p>}
    {rows.length>size && <TxButton size="sm" variant="quiet" onClick={()=>setSize(size+60)}>查看更多 · 已显示 {size} / {rows.length}</TxButton>}
  </section>;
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
  if (kind==="news" || kind==="filings") return <EventList section={section} heading={kind==="news"?"新闻事件":"公司公告"}/>;
  return <section><h3>{kind==="buyers" && section.source.includes("样本") ? "热门股样本 · 当日主力净流入" : groups[kind]}</h3><small>{section.source}{section.asAt ? " · "+moment(section.asAt) : ""}</small>
    {section.note && <p role="status">{section.note}{rows.length ? " · 显示已缓存记录" : ""}</p>}
    {kind==="intraday" && section.source.includes("估算") && <p className="mi-detail">按新浪公布的主力净流入占比和成交额估算累计金额。五分钟金额取相邻两端之差，缺少端点时显示「—」。</p>}
    {kind==="daily" && rows.length>0 && <div className="mi-periods">{[3,5,10,20].map(n => {
      const slice=rows.slice(0,n);
      return <span key={n}>{n} 日 {slice.length===n && slice.every(r=>r.amount!=null) ? money(slice.reduce((s,r)=>s+r.amount!,0)) : "—"}</span>;
    })}</div>}
    {visible.map(row=><div className="mi-item" key={kind==="fy_indices" ? row.title : row.url ?? row.symbol ?? row.title}>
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
  const sections = data?.sections.filter(s=>view!=="news" || s.kind==="news" || s.kind==="filings" || s.kind.startsWith("fy_")).map(s=>{
    if (s.kind!=="holder_purchases" && s.kind!=="insider_purchases") return s;
    const rows=s.rows.filter(r=>r.symbol===symbol && r.increase);
    return rows.length===s.rows.length ? s : {...s,rows,note:"已忽略与当前股票不匹配的明细"};
  });
  return <div key={[symbol,asOf,view].join("|")} className={view==="news" ? "mi mi-news-detail" : "mi"}>{view==="all" && <style>{css+fundingStyles}</style>}<header className="mi-stock-head"><b>{stockName ? stockName+" · " : ""}{symbol}{view==="all" ? " · 信息差" : ""}</b>
    {asOf && <div><small>仅显示截至 {moment(Date.parse(asOf))} 已知的信息</small></div>}</header>
    <StatementBrief ctx={ctx} symbol={symbol} asOf={asOf}/>
    {error && <div role="alert">{error}</div>}{!error && !data && <div className="mi-hint">正在读取{view==="flows"?"资金数据":view==="news"?"新闻和公告":"公告、新闻和资金"}…</div>}
    {sections && (view==="flows" ? <FlowBoard key={"flows-"+symbol} sections={sections}/> : sections.filter(s=>s.kind!=="holder_purchases" && s.kind!=="insider_purchases").map(s=><Section key={symbol+s.kind} section={s} compact/>))}
    {sections && view!=="news" && <details className="mi-ledger" key={"purchases-"+symbol}>
      <summary style={{padding:"12px 14px",cursor:"pointer"}}>增持明细 · 重要股东 / 董监高及相关人员</summary>
      <div className="mi-hint">按披露的历史交易逐笔列出。最新价和涨跌幅为该股最近报价，各笔相同，不计入盘中资金流向。</div>
      <Purchases sections={sections}/>
    </details>}
  </div>;
}

export function IntelligencePanel({ctx, initial, onChange}: {ctx:ModuleContext; initial:Json; onChange:(state:Json)=>void}) {
  const saved = initial && typeof initial === "object" && !Array.isArray(initial) ? initial : {};
  const [tab,setTab] = useState(typeof saved.tab === "string" && tabs.includes(saved.tab) ? saved.tab : tabs[0]);
  const [symbol,setSymbol] = useState(typeof saved.symbol === "string" ? saved.symbol : "");
  const [detail,setDetail] = useState(typeof saved.detail === "string" && (tab===tabs[1] || tab===tabs[2]) ? saved.detail : "");
  const [picks,setPicks] = useState<FundPick[]>(()=>restoreFunds(saved.fundPicks));
  const [tracking,setTracking] = useState(saved.tracking===true && picks.length>0);
  useEffect(() => { onChange({tab, symbol, detail, fundPicks:picks, tracking}); }, [onChange, tab, symbol, detail, picks, tracking]);
  const {data,error} = useFeed(ctx,undefined,undefined,tab===tabs[3]);
  const selectTab=(next:string)=>{setDetail("");setTab(next);};
  const back = usePageBack(ctx, JSON.stringify([tab, detail, tab === tabs[3] && tracking]), {tab, detail, tracking, symbol}, previous => {
    setTab(previous.tab); setDetail(previous.detail);
    if (previous.tracking && picks.some(item => item.symbol === previous.symbol)) setSymbol(previous.symbol);
    setTracking(previous.tracking && picks.length > 0);
  }, () => {
    if (detail) {setDetail(""); return true;}
    if (tab === tabs[3] && tracking) {setTracking(false); return true;}
    return false;
  });
  const selectTrackedStock=(s:string,name="")=>{
    setPicks(prev=>prev.some(p=>p.symbol===s)?prev:[...prev,{symbol:s,name}]);
    setSymbol(s);
    setTracking(true);
  };
  const sections=data?.sections ?? [];
  const buyers=sections.find(s=>s.kind==="buyers"), sectors=sections.find(s=>s.kind==="sectors");
  const extra=sections.filter(s=>s.kind.startsWith("fy_") && s.kind!=="fy_status");
  const fyStatus=sections.find(s=>s.kind==="fy_status");
  const stocks=[...(buyers?.rows??[]),...(sections.find(s=>s.kind==="hot")?.rows??[]),...extra.flatMap(s=>s.rows)];
  return <div className="mi mi-board"><style>{css+intelligenceBoardStyles+fundingStyles+insightLayout}</style><div className="mi-toolbar">
    <TxTabs label="信息差" value={tab} onChange={selectTab} options={tabs.map(value=>({value,label:value}))}/></div>
    <main className={tab===tabs[0]?"mi-content mp-content":"mi-content mf-content"}>{tab===tabs[3] ? <>
      <FeedHeading title="资金跟踪"/>
      <FundTracker ctx={ctx} picks={picks} selected={symbol} tracking={tracking}
        choose={selectTrackedStock} toggle={setTracking} update={(list,active)=>{
          setPicks(list);setSymbol(active);setTracking(list.length>0);
        }}/>
      {!tracking && (error ? <p role="alert">{error}</p> : data ? <FundingOverview sections={sections} onStock={selectTrackedStock}/> : <p role="status">正在读取市场资金…</p>)}
    </> : <>
      {detail && <><div className="mi-detail-actions">
        <TxButton size="sm" variant="quiet" onClick={back}>← 返回{tab===tabs[1]?"热点列表":"主力净流入榜"}</TxButton>
        <TxButton size="sm" onClick={()=>{selectTab(tabs[3]);selectTrackedStock(detail,stocks.find(r=>r.symbol===detail)?.title);}}>在资金跟踪中打开</TxButton>
      </div><StockIntelligence ctx={ctx} symbol={detail} stockName={stocks.find(r=>r.symbol===detail)?.title} view={tab===tabs[1]?"news":"flows"}/></>}
      <div hidden={Boolean(detail)}>
      {error && <p role="alert">{error}</p>}{!data && !error && <div className="mi-hint">正在读取市场数据…</div>}
      {fyStatus && (tab===tabs[0] || tab===tabs[1]) && <small role="status" className="mi-hint">{fyStatus.note}</small>}
      {extra.length>0 && (tab===tabs[0] || tab===tabs[1]) && <div className="fy-tabs">
        {extra.filter(s=>(tab===tabs[0]?["fy_indices","fy_up","fy_burst"]:["fy_hour","fy_hot","fy_surge","fy_reasons"]).includes(s.kind)).map(s=>
          <details key={s.kind}>
            <summary><span>{groups[s.kind]}</span><strong>{s.rows.length}</strong>
              <small>{s.kind==="fy_indices"?"板块":s.kind==="fy_reasons"?"条线索":"只股票"}</small></summary>
            {s.kind==="fy_indices"?<SectorList section={s}/>:<Section section={s} compact onStock={code=>{setTab(tabs[1]);setDetail(code);}}/>}
          </details>)}
      </div>}
      {tab===tabs[0] && sectors && <MarketPulse ctx={ctx} sectors={sectors} sections={sections}/>}
      {tab===tabs[1] && data && <NewsBoard sections={sections} onStock={setDetail}/>}
      {tab===tabs[2] && buyers && <BuyersBoard section={buyers} onStock={setDetail}/>}
      </div>
    </>}</main>
  </div>;
}
