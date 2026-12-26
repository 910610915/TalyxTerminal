import {useEffect, useState} from "react";
import type {ModuleContext} from "@talyx/sdk";
import {createClient, type FundamentalView} from "../public/ts/types";

type Props = {ctx: ModuleContext; symbol: string; asOf?: string};
const columns = [
  ["累计营收", "cn.revenue_ytd", "YTD"],
  ["累计归母", "cn.net_income_ytd", "YTD"],
  ["累计经营净现金", "cn.ocf_ytd", "YTD"],
  ["单季营收", "revenue_q", "FQ"],
  ["单季归母", "net_income_q", "FQ"],
  ["单季经营净现金", "cn.ocf_q", "FQ"],
  ["单季扣非归母", "cn.core_income_q", "FQ"],
  ["近四季归母", "net_income_ttm", "TTM"],
  ["近四季经营净现金", "ocf_ttm", "TTM"],
] as const;

export function statementRows(view: FundamentalView, symbol: string, asOf?: string) {
  if (view.symbol !== symbol || !view.periodEnd || !view.asOfNs) return [];
  const cutoff = BigInt(view.asOfNs);
  if (asOf && (cutoff > BigInt(Date.parse(asOf)) * 1000000n ||
    (view.firstSeenMs != null && view.firstSeenMs > Date.parse(asOf)))) return [];
  if (view.checks.some(c => !c.match)) return [];
  const metrics = [...view.standard, ...view.extensions];
  return columns.flatMap(([label, key, kind]) => {
    const candidates = metrics.filter(m => m.metric === key && m.periodKind === kind &&
      m.unit === "CNY" && m.currency === "CNY" && m.value.trim() && Number.isFinite(Number(m.value)) &&
      BigInt(m.knownAt) <= cutoff && (m.metric.startsWith("cn.") ? m.scope==="extension" : m.scope==="standard") &&
      new Date(Number(BigInt(m.periodEnd)/1000000n)+28800000).toISOString().slice(0,10)===view.periodEnd);
    if (candidates.length !== 1) return [];
    const n = Number(candidates[0].value)/1e8;
    return [{label, amount: n && Math.abs(n)<0.0001 ? (n<0 ? "−" : "")+"<0.0001" :
      n.toLocaleString("zh-CN",{minimumFractionDigits:2,maximumFractionDigits:4})}];
  });
}

function Statement({ctx,symbol,asOf}: Props) {
  const [state,set] = useState<{view?: FundamentalView; rows?: ReturnType<typeof statementRows>; error?: string}>({});
  useEffect(()=>{
    let alive = true;
    const timer = setTimeout(()=>{alive=false;set({error:"财报读取超时"});},15000);
    async function load() {
      try {
        const view = await createClient(ctx).read_fundamental_view({symbol,...(asOf?
          {asOf,fill:"none" as const,pitMode:"strict" as const}:{fill:"await" as const})});
        const rows = statementRows(view,symbol,asOf);
        if (alive) set(rows.length ? {view,rows} : {error: view.checks.some(c=>!c.match) ?
          "来源数值冲突，暂不展示" : asOf ? "该时点没有可核验的本地财报" : "暂无可核验财报"});
      } catch {if (alive) set({error:"财报暂不可用"});}
      finally {clearTimeout(timer);}
    }
    void load();
    return ()=>{alive=false;clearTimeout(timer);};
  },[ctx,symbol,asOf]);
  const v=state.view;
  if (!v) return <small>{state.error ?? "读取财报中…"}</small>;
  return <div style={{lineHeight:1.75,fontVariantNumeric:"tabular-nums"}}>
    <small>{v.periodEnd} {v.reportedDate && " · 公告 "+v.reportedDate} · 亿元</small>
    <div style={{display:"grid",gridTemplateColumns:"repeat(auto-fit,minmax(min(100%,200px),1fr))",gap:"2px 18px"}}>
      {state.rows?.map(item=><div key={item.label} style={{display:"flex",justifyContent:"space-between",gap:8,flexWrap:"wrap"}}>
        <span>{item.label}</span><b>{item.amount}</b></div>)}
    </div>
    <small>{[v.standardSource,v.summarySource].filter(Boolean).join(" · ")}
      {v.issues.length ? " · 部分数据缺失或尚未交叉核验" : v.checks.length ? " · 已核对可比字段" : " · 缺少可比字段"}
      {v.filingDateMode==="statutory_lag" && " · 标准项按披露时滞估算"}</small>
  </div>;
}

export function StatementBrief(props: Props) {
  const [open,setOpen]=useState(false);
  if (!/^\d{6}\.(SH|SZ|BJ)$/.test(props.symbol)) return null;
  return <details onToggle={ev=>setOpen(ev.currentTarget.open)}
    style={{padding:props.asOf?"6px 0":"10px 14px",textAlign:"left",fontSize:"12px"}}>
    <summary style={{cursor:"pointer",fontWeight:600}}>{props.asOf?"基本面 · 当时可见":"基本面 · 最新财报"}</summary>
    {open && <Statement key={props.symbol+"|"+(props.asOf??"")} {...props}/>}
  </details>;
}
