import {useEffect, useState} from "react";
import {TxButton, TxInput, TxTabs, type Json, type ModuleContext} from "@talyx/sdk";
import {createClient, type IntelligenceResult, type IntelligenceSection, type IntelligenceRow} from "../public/ts/types";

const tabs = ["市场涨什么", "全网聊什么", "主力买什么", "资金跟踪"];
const groups: Record<string, string> = {sectors:"行业涨幅榜", hot:"热门股票", trends:"财经相关热搜", headlines:"财经新闻", buyers:"当日主力净流入榜",
  filings:"公司公告", news:"关联新闻", intraday:"分时主力资金", daily:"历史主力净流入"};
const moment = (ms: number) => new Date(ms).toLocaleString("zh-CN", {timeZone:"Asia/Shanghai", hour12:false});
const money = (n?: number | null) => n == null ? "—" : (n > 0 ? "+" : "") +
  (Math.abs(n) >= 1e8 ? (n / 1e8).toFixed(2)+" 亿" : (n / 1e4).toFixed(2)+" 万");
const tone = (n?: number | null) => n == null || n === 0 ? undefined : n > 0 ? "pos" : "neg";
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

function useFeed(ctx: ModuleContext, symbol?: string, asOf?: string): {data?:IntelligenceResult; error?:string} {
  const key = [symbol,asOf].join("|");
  const [state,setState] = useState<{key:string; data?:IntelligenceResult; error?:string}>({key:""});
  useEffect(() => {
    let live = true, timer:ReturnType<typeof setTimeout>;
    const fetch = async () => {
      try {
        const data = await createClient(ctx).read_intelligence({...(symbol && {symbol}), ...(asOf && {asOf})});
        if (live) setState({key,data});
      } catch (e) {
        if (live) setState({key,error:e instanceof Error ? e.message : String(e)});
      } finally {
        if (live && !asOf) timer = setTimeout(fetch, 65_000);
      }
    };
    void fetch();
    return () => {live=false;clearTimeout(timer);};
  },[ctx,key,symbol,asOf]);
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

export function StockIntelligence({ctx,symbol,asOf,flowsOnly=false}: {ctx:ModuleContext;symbol:string;asOf?:string;flowsOnly?:boolean}) {
  const {data,error} = useFeed(ctx,symbol,asOf);
  return <div className="mi"><style>{css}</style><header><b>{symbol} · 信息差</b>
    {asOf && <div><small>仅显示截至 {moment(Date.parse(asOf))} 已知的信息</small></div>}</header>
    {error && <div role="alert">{error}</div>}{!error && !data && <div className="mi-hint">正在读取公告、新闻和资金…</div>}
    {data?.sections.filter(s=>!flowsOnly || ["intraday","daily"].includes(s.kind)).map(s=><Section key={symbol+s.kind} section={s} compact={!flowsOnly}/>)}
  </div>;
}

export function IntelligencePanel({ctx, initial, onChange}: {ctx:ModuleContext; initial:Json; onChange:(state:Json)=>void}) {
  const saved = initial && typeof initial === "object" && !Array.isArray(initial) ? initial : {};
  const [tab,setTab] = useState(typeof saved.tab === "string" && tabs.includes(saved.tab) ? saved.tab : tabs[0]);
  const [symbol,setSymbol] = useState(typeof saved.symbol === "string" ? saved.symbol : "");
  const [draft,setDraft] = useState(symbol), [issue,setIssue]=useState("");
  useEffect(() => { onChange({tab, symbol}); }, [onChange, tab, symbol]);
  const {data,error} = useFeed(ctx);
  const follow=(s:string)=>{setSymbol(s);setDraft(s);setIssue("");setTab(tabs[3]);};
  const current = tab===tabs[0]?["sectors"]:tab===tabs[1]?["hot","trends","headlines"]:["buyers"];
  return <div className="mi mi-board"><style>{css}</style><div className="mi-toolbar">
    <TxTabs label="信息差" value={tab} onChange={setTab} options={tabs.map(value=>({value,label:value}))}/></div>
    {tab===tabs[3] ? <>
      <form onSubmit={e=>{e.preventDefault();const s=draft.trim().toUpperCase();
        const code=/^\d{6}$/.test(s) ? s+(/^(92|4|8)/.test(s)?".BJ":/^[569]/.test(s)?".SH":".SZ") : s;
        if (/^\d{6}\.(SH|SZ|BJ)$/.test(code)) follow(code);else setIssue("请输入六位 A 股代码，如 000425");}}>
        <label>股票代码 <TxInput value={draft} placeholder="000425.SZ" onChange={e=>setDraft(e.target.value)}/></label><TxButton type="submit" size="sm">查看资金</TxButton></form>
      {issue && <p role="alert">{issue}</p>}
      {symbol ? <StockIntelligence ctx={ctx} symbol={symbol} flowsOnly/> : <div className="mi-hint">输入股票代码，或从主力净流入榜选择股票。</div>}
    </> : <>
      {error && <p role="alert">{error}</p>}{!data && !error && <div className="mi-hint">正在读取市场数据…</div>}
      {data?.sections.filter(s=>current.includes(s.kind)).map(s=><Section key={s.kind} section={s} onStock={follow}/>)}
    </>}
  </div>;
}
