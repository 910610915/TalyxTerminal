import {StatementBrief} from "./StatementBrief";
import { TxInput } from "@talyx/sdk";
import {useEffect,useId,useRef,useState} from "react";
import {TxButton,TxIcon,type Json,type ModuleContext} from "@talyx/sdk";
import type {IntelligenceSection as Section, IntelligenceRow as Row} from "../public/ts/types";
import {panelCall} from "./panel/data";
import {FlowBoard,money,tone} from "./IntelligenceBoard";
import {Purchases} from "./FundingOverview";

export type FundPick={symbol:string;name:string};
type Search={matches:Record<string,string>;missing:string[]};
type Reply={symbol:string;sections:Section[]};
type Snapshot={sections?:Section[];error?:string};
type Props={
  ctx:ModuleContext;picks:FundPick[];selected:string;tracking:boolean;
  choose:(code:string,name:string)=>void;toggle:(v:boolean)=>void;
  update:(picks:FundPick[],selected:string)=>void;
};
const codePattern=/^\d{6}\.(SH|SZ|BJ)$/;
const split=(s:string)=>s.trim().split(/[\s,，、;；]+/).filter(Boolean);
const PAGE=10;
export function restoreFunds(value:Json|undefined){
  const out=new Map<string,FundPick>();
  if(Array.isArray(value)) for(const p of value){
    if(p && typeof p==="object" && !Array.isArray(p) && typeof p.symbol==="string" && codePattern.test(p.symbol))
      out.set(p.symbol,{symbol:p.symbol,name:typeof p.name==="string"?p.name:""});
  }
  return [...out.values()];
}

function FundSearch({ctx,choose,picks,update}:Props){
  const [q,setQ]=useState(""),[composing,compose]=useState(false);
  const [matches,show]=useState<FundPick[]>([]),[index,move]=useState(0);
  const [note,tell]=useState("");
  const box=useRef<HTMLInputElement>(null),seq=useRef(0),id=useId();
  const batch=split(q).length>1;
  function edit(s:string){
    ++seq.current;setQ(s);show([]);move(0);tell("");
  }
  function pick(p:FundPick){
    choose(p.symbol,p.name);edit("");box.current?.focus();
  }
  async function find(submit:boolean){
    const query=q.trim();
    if(!query || composing)return;
    const tag=++seq.current;
    const list=split(query);
    if(list.length>100){tell("一次最多搜索 100 只，请分批添加");return;}
    const fallback=(text:string)=>{
      const match=/^(\d{6})(?:\.(SZ|SH|BJ))?$/.exec(text.toUpperCase());
      if(!match)return;
      const n=match[1],ex=/^(92|4|8)/.test(n)?"BJ":/^6/.test(n)?"SH":/^[03]/.test(n)?"SZ":"";
      if(ex && (!match[2] || match[2]===ex))return {symbol:n+"."+ex,name:""};
    };
    try{
      const result=await panelCall<Search>(ctx,"monitor",{action:"search",query,exact:batch});
      if(tag!==seq.current)return;
      const found=Object.entries(result.matches).map(([symbol,name])=>({symbol,name}));
      const missing:string[]=[];
      for(const s of result.missing){
        const p=fallback(s);
        if(p)found.push(p);else missing.push(s);
      }
      if(batch){
        if(found.length){
          const merged=new Map(picks.map(p=>[p.symbol,p]));
          for(const p of found)if(!merged.has(p.symbol))merged.set(p.symbol,p);
          update([...merged.values()],found[0].symbol);edit("");box.current?.focus();
        }
        if(missing.length)tell("未匹配或名称不唯一 · "+missing.join("、"));
      }else if(submit && found.length===1)pick(found[0]);
      else{
        show(found);move(0);
        tell(!found.length?"未找到股票，请核对名称或代码":submit?"请选择一只股票":"");
      }
    }catch{
      if(tag!==seq.current)return;
      const p=fallback(query);
      if(p && submit)pick(p);else tell("股票目录暂不可用，可输入六位股票代码");
    }
  }
  useEffect(()=>{
    if(!q.trim() || batch || composing)return;
    const handle=setTimeout(()=>void find(false),160);
    return ()=>{clearTimeout(handle);++seq.current;};
  },[q,ctx,batch,composing]);
  return <div className="ft-actions">
    <form onSubmit={e=>{e.preventDefault();if(!composing)void find(true)}}>
      <div className="ft-box" onBlur={e=>{if(!e.currentTarget.contains(e.relatedTarget)){show([]);}}}>
        <TxIcon name="search"/>
        <TxInput ref={box} role="combobox" aria-label="搜索资金跟踪股票" aria-autocomplete="list" aria-controls={id}
          aria-expanded={!!matches.length} aria-activedescendant={matches.length?id+index:undefined}
          autoComplete="off" placeholder="股票名称、代码或拼音首字母" value={q}
          onChange={e=>edit(e.target.value)} onCompositionStart={()=>{compose(true);++seq.current;}}
          onCompositionEnd={e=>{compose(false);edit(e.currentTarget.value)}}
          onFocus={()=>{if(q && !batch && !composing)void find(false)}}
          onKeyDown={e=>{
            if(e.nativeEvent.isComposing || composing){e.stopPropagation();return}
            if(e.key==="Escape"){e.stopPropagation();edit("");return;}
            if(!matches.length)return;
            if(e.key==="ArrowDown" || e.key==="ArrowUp"){
              e.preventDefault();const next=(index+(e.key==="ArrowDown"?1:-1)+matches.length)%matches.length;
              move(next);document.getElementById(id+next)?.scrollIntoView({block:"nearest"});
            }
            if(e.key==="Enter"){e.preventDefault();pick(matches[index])}
          }}/>
        {matches.length>0 && <div role="listbox" id={id} aria-label="匹配股票">
          {matches.map((p,i)=><TxButton variant="quiet" type="button" role="option" key={p.symbol} id={id+i}
            aria-selected={i===index} onMouseDown={e=>e.preventDefault()} onClick={()=>pick(p)}>
            <b>{p.name||p.symbol}</b><small>{p.name?p.symbol:""}</small>
            <small>{picks.some(x=>x.symbol===p.symbol)?"已添加 · 查看":"添加"}</small>
          </TxButton>)}
        </div>}
      </div>
      <TxButton size="sm" type="submit" disabled={!q.trim()}>{batch?"批量添加":"查看资金"}</TxButton>
      <small>可连续选股，多个完整名称或代码用空格、逗号分隔</small>
    </form>
    {note && <div role="status">{note}</div>}
  </div>;
}

function Loader({ctx,symbol,purchases=false,receive}:{ctx:ModuleContext;symbol:string;purchases?:boolean;receive:(s:string,data:Snapshot)=>void}){
  useEffect(()=>{
    const controller=new AbortController();
    let timer:ReturnType<typeof setTimeout>;
    async function refresh(){
      try{
        const reply=await panelCall<Reply>(ctx,"fund_sections",{symbol,purchases},controller.signal);
        if(reply.symbol!==symbol)throw Error("股票代码不匹配");
        if(!controller.signal.aborted)receive(symbol,{sections:reply.sections});
      }catch{
        if(!controller.signal.aborted)receive(symbol,{error:"读取失败，稍后自动重试"});
      }finally{
        if(!controller.signal.aborted)timer=setTimeout(refresh,65000);
      }
    }
    void refresh();
    return ()=>{controller.abort();clearTimeout(timer)};
  },[ctx,symbol,purchases]);
  return null;
}
function Increases({ctx,symbol}:{ctx:ModuleContext;symbol:string}){
  const [open,setOpen]=useState(false),[snap,set]=useState<Snapshot>({});
  return <details className="mi-ledger" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary style={{padding:"12px 14px",cursor:"pointer"}}>增持明细 · 重要股东 / 董监高及相关人员</summary>
    {open && <>
      <Loader ctx={ctx} symbol={symbol} purchases receive={(_,data)=>set(data)}/>
      <div className="mi-hint">按披露的历史交易逐笔列出。最新价和涨跌幅为该股最近报价，各笔相同，不计入盘中资金流向。</div>
      {snap.sections?<Purchases sections={snap.sections.map(s=>({...s,rows:s.rows.filter(r=>r.symbol===symbol && r.increase)}))}/>:<p>{snap.error||"读取增持明细…"}</p>}
    </>}
  </details>;
}
function sum(rows:Row[],n:number){
  const a=rows.slice(0,n);
  return a.length===n && a.every(r=>Number.isFinite(r.amount))?a.reduce((v,r)=>v+r.amount!,0):null;
}
function Trend({rows}:{rows:Row[]}){
  const a=rows.slice(0,20).reverse();
  const max=Math.max(1,...a.map(r=>Math.abs(r.amount??0)));
  return a.length?<svg width="96" height="32" viewBox="0 0 100 32" role="img" aria-label="近二十日主力资金走势">
    <path d="M0 16h100" stroke="var(--tx-line-2)"/>
    {a.map((r,i)=>{
      const n=r.amount??0,h=Math.abs(n)*15/max;
      return <rect key={r.title} x={100-5*(a.length-i)} width="3.5" y={16-(n>0?h:0)} height={h} fill={n>0?"var(--tx-up)":"var(--tx-down)"}><title>{r.title+" · "+money(n)}</title></rect>
    })}
  </svg>:<>—</>;
}

export function FundTracker(props:Props){
  const {ctx,picks,selected,tracking,choose,toggle,update}=props;
  const [snaps,set]=useState<Record<string,Snapshot>>({});
  const page=Math.floor(Math.max(0,picks.findIndex(p=>p.symbol===selected))/PAGE);
  const visible=picks.slice(page*PAGE,(page+1)*PAGE);
  const active=visible.find(p=>p.symbol===selected)??visible[0];
  const snap=active && snaps[active.symbol];
  function remove(code:string){
    const at=picks.findIndex(p=>p.symbol===code),next=picks.filter(p=>p.symbol!==code);
    update(next,selected===code?next[Math.min(at,next.length-1)]?.symbol??"":selected);
    set(old=>{const copy={...old};delete copy[code];return copy;});
  }
  return <>
    <style>{styles}</style>
    <FundSearch {...props}/>
    {!!picks.length && <div className="ft-nav">
      <TxButton size="sm" variant="quiet" onClick={()=>toggle(!tracking)}>{tracking?"← 返回资金总览":"查看已选股票 · "+picks.length}</TxButton>
      {tracking && <><b>资金对比 · {picks.length} 只</b><small>点击股票查看下方明细</small>
        {picks.length>PAGE && <>
          <TxButton size="sm" disabled={!page} onClick={()=>choose(picks[(page-1)*PAGE].symbol,"")}>上一页</TxButton>
          <small>{page+1} / {Math.ceil(picks.length/PAGE)}</small>
          <TxButton size="sm" disabled={(page+1)*PAGE>=picks.length} onClick={()=>choose(picks[(page+1)*PAGE].symbol,"")}>下一页</TxButton>
        </>}
      </>}
    </div>}
    {tracking && active && <>
      {visible.map(p=><Loader key={p.symbol} ctx={ctx} symbol={p.symbol} receive={(s,data)=>set(old=>({...old,[s]:data}))}/>)}
      <div className="ft-scroll"><table aria-label="多股资金对比"><thead><tr>
        {["股票","盘中累计","近 5 分钟","近 3 日","近 5 日","近 10 日","近 20 日","每日净额",""].map(t=><th key={t}>{t}</th>)}
      </tr></thead><tbody>
        {visible.map(p=>{
          const data=snaps[p.symbol],s=data?.sections;
          const intra=s?.find(v=>v.kind==="intraday"),daily=s?.find(v=>v.kind==="daily");
          const last=intra?.rows[0],days=daily?.rows??[];
          const warn=s?.some(r=>r.note);
          return <tr key={p.symbol} data-active={active.symbol===p.symbol} onClick={()=>choose(p.symbol,p.name)}>
            <td><TxButton variant="quiet" type="button" aria-pressed={active.symbol===p.symbol}><b>{p.name||p.symbol}</b><small>{p.name?p.symbol:""}</small></TxButton></td>
            {!s?<td colSpan={7}>{data?.error??"正在读取资金…"}</td>:<>
              <td title={intra?.source}><b data-tone={tone(last?.amount)}>{money(last?.amount)}</b><small>{last?.title.slice(5)??"暂无盘中数据"}</small></td>
              <td data-tone={tone(last?.five)}>{money(last?.five)}</td>
              {[3,5,10,20].map(n=>{const total=sum(days,n);return <td key={n} data-tone={tone(total)}>{money(total)}</td>})}
              <td title={daily?.source}><Trend rows={days}/><small>{warn?"部分数据受限 · ":""}{days[0]?.title??"暂无日数据"}</small></td>
            </>}
            <td><TxButton variant="quiet" type="button" aria-label={"移除 "+(p.name||p.symbol)} onClick={e=>{e.stopPropagation();remove(p.symbol)}}><TxIcon name="close"/></TxButton></td>
          </tr>;
        })}
      </tbody></table></div>
      <small>主力净额按各股所示交易时间统计，新浪盘中数据为估算。每日净额图按单股独立缩放。缺失值显示为 —。</small>
      <div className="mi" key={active.symbol}>
        <header className="mi-stock-head"><b>{active.name?active.name+" · ":""}{active.symbol}</b></header>
        <StatementBrief ctx={ctx} symbol={active.symbol}/>
        {snap?.sections?<FlowBoard sections={snap.sections}/>:<p role="status">{snap?.error??"正在读取资金…"}</p>}
        <Increases ctx={ctx} symbol={active.symbol}/>
      </div>
    </>}
  </>;
}

const styles=`
.mi-board .mf-content{grid-template-columns:minmax(0,1fr)}
.ft-actions,.ft-nav{min-width:0}
.mi-board .ft-actions form{padding:0}
.ft-box,.ft-nav,.ft-box button{display:flex;align-items:center;gap:10px}
.ft-box{height:34px;position:relative;flex:0 1 345px;min-width:0;padding:0 10px;border-radius:8px;border:1px solid var(--tx-line-2);background:var(--tx-panel)}
.ft-box:focus-within{border-color:var(--tx-ember)}
.ft-nav{flex-wrap:wrap}
.mi .ft-box input,.mi .ft-box input:focus-visible{border:none;outline:none!important;box-shadow:none;min-width:0;flex:1;padding:0}
.ft-actions [role=status]{padding-top:8px;color:var(--tx-ember)}
.ft-box [role=listbox]{position:absolute;z-index:1;left:0;right:0;top:calc(100% + 6px);max-height:230px;overflow:auto;padding:4px;background:var(--tx-panel);border:1px solid var(--tx-line-2);border-radius:9px;box-shadow:0 8px 26px var(--tx-black-25)}
.ft-box button,.ft-scroll button{border:0;background:none;color:inherit;font:inherit;cursor:pointer;text-align:left}
.ft-box button{width:100%;padding:9px;border-radius:5px}
.ft-box button small:last-child{margin-left:auto}
.ft-box button:hover,.ft-box button[aria-selected=true],.ft-scroll tr[data-active=true]{background:color-mix(in srgb,var(--tx-ember) 9%,var(--tx-panel))}
.ft-scroll{min-width:0;overflow:auto;max-height:340px;border:1px solid var(--tx-line);border-radius:12px;background:var(--tx-panel)}
.ft-scroll table{width:100%;border-spacing:0;white-space:nowrap;text-align:right}
.ft-scroll th,.ft-scroll td{padding:7px 12px}
.ft-scroll th{position:sticky;top:0;background:var(--tx-panel);color:var(--tx-text-2);font-weight:500;z-index:1}
.ft-scroll th:first-child,.ft-scroll td:first-child{text-align:left;position:sticky;left:0;background:var(--tx-panel)}
.ft-scroll th:first-child{z-index:2}
.ft-scroll tr[data-active=true] td:first-child{box-shadow:inset 3px 0 var(--tx-ember);color:var(--tx-ember)}
.ft-scroll td{border-top:1px solid var(--tx-line)}
.ft-scroll small{display:block;font-size:11px;margin-top:2px}
.ft-scroll tbody tr{cursor:pointer}
.ft-scroll tbody tr:hover{background-color:color-mix(in srgb,var(--tx-text) 5%,var(--tx-panel))}
.ft-scroll button:hover{color:var(--tx-ember)}
.ft-scroll svg{display:block;margin-left:auto}
.ft-scroll td:last-child{width:32px;color:var(--tx-text-2)}
.ft-scroll td[colspan]{text-align:left;color:var(--tx-text-2)}
`;
