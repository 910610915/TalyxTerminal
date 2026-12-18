import { ModuleContextProvider, TxButton, usePanelBack } from "@talyx/sdk";
import {useContext, useState} from "react";
import type {IntelligenceRow, IntelligenceSection} from "../public/ts/types";
import {money, moment} from "./IntelligenceBoard";

const day = (at: number) => new Date(at).toLocaleDateString("sv-SE", {timeZone:"Asia/Shanghai"});
const filters = ["全部", "公司回购", "大股东增持", "管理层增持", "其他增持"];

function categories(kind: string, title: string) {
  if (kind === "buybacks") return [filters[1]];
  const tags: string[] = [];
  if (/控股股东|实际控制人|大股东|第一大股东|持股(?:百分之五|5[%％])以上/.test(title)) tags.push(filters[2]);
  if (/董事(?!会)|监事(?!会)|高管|董监高|管理层|高级管理人员|总经理/.test(title)) tags.push(filters[3]);
  return tags.length ? tags : [filters[4]];
}

function Rank({section, onStock}: {section:IntelligenceSection; onStock:(code:string,name:string)=>void}) {
  const [expanded,setExpanded] = useState(false);
  const financing = section.kind === "financing";
  const rows = section.rows.filter(r => r.symbol && (r.amount ?? 0) > 0);
  const peak = Math.max(1,...rows.map(r => r.amount!));
  const date = rows[0]?.at;
  return <section className="mf-card fund-rank"><h2>{financing ? "融资净买入榜" : "主力净流入榜"}</h2>
    <small>{section.source} · {date ? "交易日 "+day(date) : section.asAt ? "采集于 "+moment(section.asAt) : "尚无快照"}</small>
    {rows.length>0 && <div className="fund-total">
      <div><small>榜内净流入合计 · {rows.length} 只</small><strong data-tone="pos">{money(rows.reduce((sum,r)=>sum+r.amount!,0))}</strong></div>
      <div aria-label="榜单前十名金额对比">{rows.slice(0,10).map(r=><i key={r.symbol} title={r.title+" "+money(r.amount)}
        style={{height:100*r.amount!/peak+"%"}}/>)}</div>
    </div>}
    {section.note && <p role="status">{section.note}{rows.length ? " · 显示缓存" : ""}</p>}
    {rows.slice(0,expanded ? rows.length : 5).map((r,i)=><TxButton variant="quiet" type="button" className="fund-stock" key={r.symbol} onClick={()=>onStock(r.symbol!,r.title)}>
      <small>{i+1}</small><span><strong>{r.title}</strong><small>{r.symbol}</small></span>
      <span className="fund-bar" aria-hidden="true"><i style={{width:100*r.amount!/peak+"%"}}/></span><b data-tone="pos">{money(r.amount)}</b>
    </TxButton>)}
    {!rows.length && !section.note && <p>暂无净流入记录</p>}
    {rows.length>5 && <TxButton variant="quiet" className="mi-stock-link" type="button" aria-expanded={expanded} onClick={()=>setExpanded(!expanded)}>{expanded ? "收起" : "查看全部 "+rows.length+" 只"}</TxButton>}
  </section>;
}

const purchaseFeeds = [["holder_purchases","重要股东"], ["insider_purchases","董监高及相关人员"]] as const;

export function Purchases({sections,onStock}: {sections:IntelligenceSection[];onStock?:(code:string,name:string)=>void}) {
  const [kind,setKind] = useState<string>("holder_purchases");
  const [limit,setLimit] = useState(8);
  const [records,setRecords] = useState(!onStock);
  const ctx = useContext(ModuleContextProvider);
  usePanelBack(ctx, () => {
    if (!onStock || !records) return false;
    setRecords(false); setLimit(8);
    return true;
  }, "section");
  const section = sections.find(s=>s.kind===kind);
  if (!section) return null;
  const grouped = new Map<string,{row:IntelligenceRow;holders:Set<string>;sum:number;known:number;missing:number;estimated:boolean}>();
  for (const r of section.rows) {
    if (!r.symbol || !r.increase) continue;
    let g = grouped.get(r.symbol);
    if (!g) {
      g = {row:r,holders:new Set(),sum:0,known:0,missing:0,estimated:false};
      grouped.set(r.symbol,g);
    }
    if ((r.at??0)>(g.row.at??0)) g.row=r;
    g.holders.add(r.increase.holder);
    if (r.amount==null) g.missing++;
    else {g.known++;g.sum+=r.amount;g.estimated ||= r.increase.amountBasis==="average";}
  }
  const ranked = [...grouped.values()].sort((a,b)=>Number(Boolean(b.known))-Number(Boolean(a.known)) || b.sum-a.sum || (b.row.at??0)-(a.row.at??0));
  return <section className="mf-card fund-purchases"><h2>{onStock?"近 30 天增持":"增持明细"}</h2>
    <div className="mf-period">{purchaseFeeds.map(([value,label])=><TxButton variant="quiet" key={value} type="button"
      aria-pressed={value===kind} onClick={()=>{setKind(value);setLimit(8);}}>{label}</TxButton>)}
      {onStock && <TxButton variant="quiet" type="button" onClick={()=>{setRecords(!records);setLimit(8);}}>{records?"← 返回金额榜":"查看逐笔明细"}</TxButton>}</div>
    <small>{section.source} · {onStock ? grouped.size+" 只股票，"+section.rows.length+" 笔增持" : "最近 "+section.rows.length+" 笔"} · 行情来自腾讯</small>
    {section.note && <p role="status">{section.note}{section.rows.length ? " · 显示缓存" : ""}</p>}
    {!records && onStock && ranked.length>0 ? <div className="fund-table-scroll"><table><thead><tr>
      <th>股票</th><th>增持股东</th><th>近 30 天增持金额</th><th>最新增持日期</th><th>最新价</th><th>涨跌幅</th></tr></thead><tbody>
      {ranked.slice(0,limit).map(g=><tr key={g.row.symbol}><td><TxButton variant="quiet" type="button" className="mi-stock-link" onClick={()=>onStock(g.row.symbol!,g.row.title)}>{g.row.title}</TxButton><small>{g.row.symbol}</small></td>
        <td>{[...g.holders].join("、")}</td><td>{g.known ? (g.estimated?"约 ":"")+money(g.sum).replace(/^\+/,"") : "未提供"}
          <small>{g.known+g.missing} 笔{g.missing>0 && g.known>0 ? " · 仅含有金额的 "+g.known+" 笔" : ""}</small></td>
        <td>{g.row.at ? day(g.row.at) : "未提供"}</td><td>{g.row.increase?.latestPrice?.toFixed(2)??"—"}{g.row.increase?.quoteAt && <small title={moment(g.row.increase.quoteAt)}>{day(g.row.increase.quoteAt)}</small>}</td>
        <td data-tone={g.row.percent==null || g.row.percent===0?undefined:g.row.percent>0?"pos":"neg"}>{g.row.percent==null?"—":(g.row.percent>0?"+":"")+g.row.percent.toFixed(2)+"%"}</td></tr>)}
    </tbody></table><small>按变动截止日或交易日筛选，按已知金额合计排序。约数按披露均价与股数计算。</small></div> :
    section.rows.length>0 ? <div className="fund-table-scroll"><table><thead><tr>
      <th>股票</th><th>股东／变动人</th><th>增持金额</th><th>增持股数</th><th>增持日期{kind==="holder_purchases"?"（截止）":""}</th><th>最新价</th><th>涨跌幅</th>
    </tr></thead><tbody>{section.rows.slice(0,limit).map((r,i)=>{
      const d=r.increase;
      if (!d) return null;
      return <tr key={[r.symbol,d.holder,r.at,i].join("/")}>
        <td>{onStock && r.symbol ? <TxButton variant="quiet" className="mi-stock-link" type="button" onClick={()=>onStock(r.symbol!,r.title)}>{r.title}</TxButton> : r.title}<small>{r.symbol}</small></td>
        <td>{d.holder}{d.relationship && <small>{d.relationship}</small>}</td>
        <td>{r.amount==null ? "未提供" : r.amount.toLocaleString("zh-CN",{maximumFractionDigits:2})+" 元"}
          {d.amountBasis==="average" && <small>按均价 {d.averagePrice} 元估算</small>}</td>
        <td>{d.shares.toLocaleString("zh-CN")}</td>
        <td>{r.at ? day(r.at) : "未提供"}{d.noticeDate && <small>公告 {d.noticeDate}</small>}</td>
        <td>{d.latestPrice?.toFixed(2)??"—"}{d.quoteAt && <small title={moment(d.quoteAt)}>{day(d.quoteAt)}</small>}</td>
        <td data-tone={r.percent==null ? undefined : r.percent>0?"pos":r.percent<0?"neg":undefined}>{r.percent==null?"—":(r.percent>0?"+":"")+r.percent.toFixed(2)+"%"}</td>
      </tr>;
    })}</tbody></table></div> : !section.note && <p>数据源暂无这类增持记录</p>}
    {limit<(records?section.rows.length:ranked.length) && <TxButton variant="quiet" className="mi-stock-link" type="button" onClick={()=>setLimit(limit+20)}>更多增持记录</TxButton>}
  </section>;
}

export function FundingOverview({sections,onStock}: {sections:IntelligenceSection[];onStock:(code:string,name:string)=>void}) {
  const [filter,setFilter] = useState(filters[0]);
  const [limit,setLimit] = useState(12);
  const events = new Map<string,{row:IntelligenceRow;tags:string[]}>();
  const filings = sections.filter(s=>s.kind==="buybacks" || s.kind==="increases");
  for (const s of filings) for (const row of s.rows) {
    if (!row.url) continue;
    const tags = categories(s.kind,row.title);
    const previous = events.get(row.url);
    events.set(row.url,{row,tags:[...new Set([...(previous?.tags??[]),...tags])]});
  }
  const visible = [...events.values()].filter(e=>filter===filters[0] || e.tags.includes(filter)).sort((a,b)=>(b.row.at??0)-(a.row.at??0));
  return <div className="mf-page fund-overview"><div className="fund-ranks">
    {sections.filter(s=>s.kind==="buyers" || s.kind==="financing").map(s=><Rank key={s.kind} section={s} onStock={onStock}/>)}</div>
    <Purchases sections={sections} onStock={onStock}/>
    <section className="mf-card fund-filings"><h2>回购与增持公告</h2><small>巨潮资讯 · 按公告日期排序，身份按标题归类</small>
      <div className="mf-period">{filters.map(f=><TxButton variant="quiet" type="button" key={f} aria-pressed={f===filter} onClick={()=>{setFilter(f);setLimit(12);}}>{f}</TxButton>)}</div>
      {filings.filter(s=>s.note).map(s=><p key={s.kind} role="status">{s.kind==="buybacks"?"回购":"增持"} · {s.note}</p>)}
      {!visible.length && <p>当前分类暂无已收录公告</p>}
      {visible.slice(0,limit).map(({row,tags})=><article key={row.url}>
        <time>{row.at ? day(row.at) : "—"}</time><div><div className="fund-meta">{row.symbol && <TxButton variant="quiet" type="button" className="mi-stock-link" onClick={()=>onStock(row.symbol!,row.detail??"")}>{row.detail} · {row.symbol}</TxButton>}<small>{tags.join(" / ")}</small></div>
        <a href={row.url!} target="_blank" rel="noopener noreferrer">{row.title} ↗</a></div>
      </article>)}
      {visible.length>limit && <TxButton variant="quiet" type="button" className="mi-stock-link" onClick={()=>setLimit(limit+12)}>更多公告</TxButton>}
    </section></div>;
}

export const fundingStyles = `
.fund-purchases {min-width:0}.fund-purchases .mf-period {margin:10px 0}
.fund-table-scroll {max-width:100%;overflow-x:auto;margin:10px 0}
.fund-purchases table {width:100%;border-collapse:collapse;font-size:inherit;font-variant-numeric:tabular-nums}
.fund-purchases td,.fund-purchases th {text-align:right;padding:8px;white-space:nowrap;border-bottom:1px solid var(--tx-line)}
.fund-purchases td:nth-child(-n+2),.fund-purchases th:nth-child(-n+2){text-align:left;white-space:normal;min-width:6em}
.fund-purchases td small {display:block;margin-top:2px}.fund-purchases th {color:var(--tx-text-2);font-weight:500}
@container intelligence (min-width:1650px){.fund-overview>.fund-purchases {grid-column:1/-1;grid-row:2}}
.fund-ranks {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;align-items:start}
.fund-stock {display:grid;grid-template-columns:1.25em minmax(5em,1fr) minmax(16px,.65fr) auto;width:100%;align-items:center;gap:8px;border:0;border-bottom:1px solid var(--tx-line);background:transparent;color:inherit;font:inherit;text-align:left;cursor:pointer;padding:9px 0}
.fund-stock:hover,.fund-stock:focus-visible,.fund-filings article:hover {background:color-mix(in srgb,var(--tx-text) 4%,var(--tx-panel))}
.fund-stock>span>small {display:block}.fund-bar {display:flex;justify-content:flex-end}.fund-bar i {height:4px;border-radius:3px;background:var(--tx-up);opacity:.5}
.fund-rank>button:last-child {margin-top:5px}.fund-filings .mf-period {margin:14px 0 6px;flex-wrap:wrap}
.fund-filings article {display:grid;grid-template-columns:7em minmax(0,1fr);gap:12px;padding:12px 0;border-top:1px solid var(--tx-line)}.fund-filings time {font-variant-numeric:tabular-nums;color:var(--tx-text-2)}
.fund-meta {display:flex;gap:12px;align-items:baseline;flex-wrap:wrap;margin-bottom:4px}
@container intelligence (min-width:1650px){.fund-overview {grid-template-columns:minmax(0,1.15fr) minmax(0,1fr);align-items:start}}
@container intelligence (max-width:720px){.fund-ranks {grid-template-columns:minmax(0,1fr)}}
@container intelligence (max-width:480px){.fund-filings article {grid-template-columns:minmax(0,1fr);gap:2px}}
`;
