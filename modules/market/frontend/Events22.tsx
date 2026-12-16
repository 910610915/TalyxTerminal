import {useState} from "react";
import {TxButton} from "@talyx/sdk";
import type {IntelligenceSection} from "../public/ts/types";

const styles = `
.mi .ev22{min-width:0;container-type:inline-size}
.mi .ev22 h3{display:flex;align-items:center;gap:8px;font-size:14px}
.mi .ev22 small,.mi .ev22 time{color:var(--tx-text-2);font-size:11px}
.mi .ev22 nav,.mi .ev22 .line{display:flex;align-items:center;flex-wrap:wrap;gap:6px}
.mi .ev22 nav{margin:12px 0 6px}
.mi .ev22 nav button{background:none;border:1px solid transparent;border-radius:7px;font:inherit;font-size:12px;color:var(--tx-text-2);padding:3px 8px;cursor:pointer}
.mi .ev22 nav button:hover,.mi .ev22 nav button[aria-pressed=true]{border-color:var(--tx-line);background:var(--tx-panel);color:inherit}
.mi .ev22 article{padding:12px 0;border-top:1px solid var(--tx-line);display:grid;gap:6px;overflow-wrap:anywhere}
.mi .ev22 .line{font-size:11px;color:var(--tx-text-2)}
.mi .ev22 .rank{font-weight:600}
.mi .ev22 .rank[data-level=重点]{color:var(--tx-ember)}
.mi .ev22 time{margin-left:auto;font-variant-numeric:tabular-nums}
.mi .ev22 a{line-height:1.55;text-decoration:none;color:inherit}
.mi .ev22 a:hover{text-decoration:underline}
.mi .ev22 p{margin:0;font-size:12px;line-height:1.65;white-space:pre-line;color:var(--tx-text-2)}
.mi .ev22 .fact{padding:7px 10px;border-left:2px solid var(--tx-ember);background:var(--tx-panel);color:inherit}
.mi .ev22 summary{cursor:pointer;font-size:12px;color:var(--tx-text-2)}
.mi .ev22 details[open] summary{margin-bottom:5px}
.mi .ev22 details a{display:block;font-size:12px}
.mi .ev22 details p+p{margin-top:5px}
.mi .mi-query22 label{display:flex;align-items:center;gap:10px}
.mi .mi-query22 input{width:145px}
.mi .mf-page .ev22{padding:16px 20px;border-radius:12px;border:1px solid var(--tx-line);background:var(--tx-panel)}
`;

export function EventList({section,heading}:{section:IntelligenceSection;heading:string}){
  const [filter,select]=useState("全部"), [all,expand]=useState(false);
  const items=section.rows.map(row=>{
    const lines=(row.detail??"").split("\n");
    const fields=lines[0].split(" · ");
    const level=["重点","关注","行情","背景"].includes(fields[0])?fields[0]:"";
    if(level) lines.shift();
    return {row,level,fields,lines};
  });
  const options=["重点","关注","行情","背景"].filter(k=>items.some(x=>x.level===k));
  const active=options.includes(filter)?filter:"全部";
  const ranked=section.kind==="news" && active==="全部";
  const order=["重点","关注","行情","背景",""];
  const result=items.filter(x=>active==="全部"||x.level===active);
  if(ranked) result.sort((a,b)=>order.indexOf(a.level)-order.indexOf(b.level)||(b.row.at??0)-(a.row.at??0));
  return <section className="ev22"><style>{styles}</style>
    <h3>{heading}<small>{items.length} 条</small></h3>
    <small>{section.source} · {section.kind==="policy"?"市场背景":ranked?"分级优先，同级按发布时间排列":"按发布时间排列"}</small>
    {section.note && <p role="status">{section.note}</p>}
    {options.length>1 && <nav aria-label={heading+"阅读分级"}>{["全部",...options].map(k=><TxButton variant="quiet" type="button" key={k} aria-pressed={active===k} onClick={()=>{select(k);expand(false);}}>{k} {k==="全部"?items.length:items.filter(x=>x.level===k).length}</TxButton>)}</nav>}
    {(all?result:result.slice(0,3)).map(({row:r,fields,level,lines})=>{
      const facts=lines.filter(s=>s.startsWith("数据 · "));
      const notes=lines.filter(s=>s&&!s.startsWith("数据 · "));
      return <article key={r.url??r.title}>
        <div className="line">{level && <><span className="rank" data-level={level}>{level}</span><span>{fields.slice(1).join(" · ")}</span></>}
          {r.at!=null && <time>{new Date(r.at).toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",month:"2-digit",day:"2-digit",year:"numeric",...(section.kind==="news"?{hour:"2-digit",minute:"2-digit",hour12:false}:{})})}</time>}</div>
        {r.url?<a href={r.url} target="_blank" rel="noopener noreferrer">{r.title} ↗</a>:<strong>{r.title}</strong>}
        {facts.length>0 && <p className="fact">{facts.map(s=>s.slice(5)).join("\n")}</p>}
        {notes.length>0 && <details><summary>{notes.some(s=>s.startsWith("摘录"))?"正文摘录与来源":"分级依据与来源"}</summary>
          {notes.map((s,i)=>{const source=s.match(/^原文 · (.+?) · (https?:\/\/[^\s]+)$/);return source?<a key={i} href={source[2]} target="_blank" rel="noopener noreferrer">{source[1]} ↗</a>:<p key={i}>{s}</p>})}</details>}
      </article>;
    })}
    {result.length>3 && <TxButton size="sm" variant="quiet" onClick={()=>expand(!all)}>{all?"收起":"展开全部 "+result.length+" 条"}</TxButton>}
  </section>;
}
