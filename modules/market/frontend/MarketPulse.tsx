import { usePanelBack } from "@talyx/sdk";
import { TxButton } from "@talyx/sdk";
import { useEffect, useState } from "react";
import type { ModuleContext } from "@talyx/sdk";
import { createClient, type IntelligenceRow as Row, type IntelligenceSection as Section } from "../public/ts/types";
import { SectorBoard, moment, money, tone } from "./IntelligenceBoard";
import { pulseStyles } from "./marketPulseStyles";

type Topic = "recent" | "today" | "events";
const topics: [Topic, string][] = [["recent","近期主线"],["today","今日风口"],["events","事件追踪"]];
const pct = (v?: number | null) => v == null ? "—" : (v > 0 ? "+" : "") + v.toFixed(2) + "%";
const dateCN = (ms:number) => new Date(ms+8*3600000).toISOString().slice(0,10);

function Artwork({kind,stamp}:{kind:Topic;stamp?:number|null}) {
  return <span className={"mp-art art-"+kind} aria-hidden="true">{kind==="events"
    ? <i>{stamp ? dateCN(stamp).slice(-2) : "·"}</i>
    : [0,1,2,3,4].map(i=><i key={i}/>)}</span>;
}

function ChangeChart({rows,selected,onSelect}:{rows:Row[];selected:string;onSelect:(s:string)=>void}) {
  const shown=rows.slice(0,7);
  const scale=Math.max(.01,...shown.map(r=>Math.abs(r.percent??0)));
  return <div className="mp-bars">{shown.map(row=><TxButton variant="quiet" key={row.title} type="button" aria-pressed={selected===row.title} onClick={()=>onSelect(row.title)}>
    <span>{row.title}</span><i><b data-tone={tone(row.percent)} style={{width:Math.abs(row.percent??0)/scale*100+"%"}}/></i>
    <strong data-tone={tone(row.percent)}>{pct(row.percent)}</strong></TxButton>)}</div>;
}

function Members({ctx,name,sina,boardCode}:{ctx:ModuleContext;name:string;sina:boolean;boardCode?:string|null}) {
  const [result,setResult]=useState<{rows:{name:string;code:string;change:number|null}[];error?:boolean}>();
  useEffect(()=>{
    let live=true;
    createClient(ctx).read_research({data:"sectors",market:"CN",sector:sina?"sina:"+name:(boardCode || name),limit:800,format:"rows"}).then(page=>{
      if (!("rows" in page)) throw new Error("Expected inline sector constituents");
      const col=(key:string)=>page.columns.findIndex(c=>c.name===key);
      const rows=page.rows.map(r=>({name:String(r[col("name")]??""),code:String(r[col("code")]??""),change:r[col("pct")]}))
        .filter(r=>r.name).map(r=>({...r,change:typeof r.change==="number"?r.change:null}));
      if(live)setResult({rows});
    }).catch(()=>{if(live)setResult({rows:[],error:true});});
    return ()=>{live=false;};
  },[ctx,name,sina,boardCode]);
  return <><h4>相关标的 <small>{name}{result?.rows.length?" · "+result.rows.length+" 只":""}</small></h4><div className="mp-members">{result?.rows.map(r=><div className="mp-line" key={r.code}><span>{r.name} <small>{r.code}</small></span><b data-tone={tone(r.change)}>{pct(r.change)}</b></div>)}
    </div>{!result?.rows.length && <p className="mp-muted">{!result?"正在读取成份股…":result.error?"行业成份股接口暂不可用":"数据源暂未返回该行业的成份股"}</p>}</>;
}

function Today({ctx,sectors}:{ctx:ModuleContext;sectors:Section}) {
  const [picked,setPicked]=useState("");
  const rows=sectors.rows.filter(r=>r.percent!=null);
  const row=rows.find(r=>r.title===picked)??rows[0];
  if(!row)return <p role="status">{sectors.note || "暂无行业涨跌数据"}</p>;
  const rank=rows.indexOf(row)+1;
  const changes=rows.map(r=>r.percent!).sort((a,b)=>a-b);
  const low=changes[0], high=changes[changes.length-1];
  const middle=(changes[Math.floor((changes.length-1)/2)]+changes[Math.floor(changes.length/2)])/2;
  const position=(v:number)=>high===low?50:100*(v-low)/(high-low);
  return <div className="mp-pair"><section className="mp-panel mp-feature"><div className="mp-kicker">行业聚焦</div>
    <h2>{row.title}</h2><div className="mp-quote" data-tone={tone(row.percent)}>{pct(row.percent)}</div>
    <p>在本次收录的 {rows.length} 个行业中排名第 {rank}。
      {row.up!=null && row.down!=null ? "板块内 "+row.up+" 只上涨，"+row.down+" 只下跌。" : row.detail}</p>
    <div className="mp-range" role="img" aria-label={`榜内涨跌幅从 ${pct(low)} 到 ${pct(high)}，中位数 ${pct(middle)}，所选行业 ${pct(row.percent)}`}>
      <div><small>榜内涨跌幅区间</small><small>中位数 {pct(middle)}</small></div>
      <i><u style={{left:position(middle)+"%"}}/><b style={{left:position(row.percent!)+"%"}}/></i>
      <div><small>{pct(low)}</small><small>{pct(high)}</small></div>
    </div><div className="mp-divider"/><Members key={sectors.source+row.title+sectors.asAt} ctx={ctx} name={row.title} boardCode={row.boardCode} sina={sectors.source.includes("新浪")}/>
    <small className="mp-source">{sectors.source}{sectors.asAt ? " · "+moment(sectors.asAt) : ""}</small></section>
    <section className="mp-panel"><div className="mp-kicker">横向比较</div><h3>领先行业涨跌幅</h3>
    <ChangeChart rows={rows} selected={row.title} onSelect={setPicked}/></section></div>;
}

type Sample={date:string;rows:Row[]};
function Recent({ctx,sectors}:{ctx:ModuleContext;sectors:Section}) {
  const day=dateCN(sectors.asAt??Date.now());
  const [history,setHistory]=useState<Sample[]>(),[partial,setPartial]=useState(false);
  useEffect(()=>{
    let live=true;
    const start=Date.parse(day+"T00:00:00+08:00");
    const client=createClient(ctx);
    const read=async()=>{
      const samples:Sample[]=[];let incomplete=false;
      for(let i=6;i>=0 && live;i--){
        const at=start-i*86400000-1;
        try {
          const {sections}=await client.read_intelligence({asOf:new Date(at).toISOString()});
          const s=sections.find(x=>x.kind==="sectors");
          if(s?.asAt && dateCN(s.asAt)===dateCN(at) && s.source===sectors.source && s.rows.length)
            samples.push({date:dateCN(at),rows:s.rows});
        } catch {incomplete=true;}
      }
      if(live){setHistory(samples);setPartial(incomplete);}
    };
    void read();return ()=>{live=false;};
  },[ctx,day,sectors.source]);
  if(!history)return <div className="mp-panel">正在读取近一周已保存的行业快照…</div>;
  const samples=[...history,...(sectors.rows.length?[{date:day,rows:sectors.rows}]:[])];
  const counts=new Map<string,number>();
  samples.forEach(s=>s.rows.slice(0,5).forEach(r=>counts.set(r.title,(counts.get(r.title)??0)+1)));
  const latestRank=new Map(sectors.rows.map((r,i)=>[r.title,i]));
  const ranks=[...counts].sort((a,b)=>b[1]-a[1] || (latestRank.get(a[0])??Infinity)-(latestRank.get(b[0])??Infinity));
  const first=ranks[0];
  if(!first)return <p role="status">暂无可比较的行业快照。</p>;
  return <div className="mp-pair"><section className="mp-panel mp-feature"><div className="mp-kicker">近一周 · 前五出现次数</div>
    <h2>{first[0]}</h2><div className="mp-quote">{first[1]} <small>/ {samples.length} 个采集日</small></div>
    <p>{samples.length===1?"当前仅有一日快照，尚不足以判断持续性。":"按同一来源每天最后收录的行业榜比较，同日多次更新只计一次。"}</p>
    <div className="mp-days">{samples.map(s=>{const rank=s.rows.findIndex(r=>r.title===first[0]);return <div key={s.date}><small>{s.date.slice(5)}</small><strong>{rank<0?"榜外":"第 "+(rank+1)+" 名"}</strong></div>;})}</div>
    <small className="mp-source">{sectors.source}{partial?" · 部分快照读取失败":""}</small></section>
    <section className="mp-panel"><div className="mp-kicker">行业持续性</div><h3>进入前五的采集日数</h3><div className="mp-bars">{ranks.slice(0,7).map(([name,n])=>
    <div className="mp-bar" key={name}><span>{name}</span><i><b style={{width:n/samples.length*100+"%"}}/></i><strong>{n} 天</strong></div>)}</div></section></div>;
}

function Events({news}:{news?:Section}) {
  const rows=(news?.rows??[]).filter(r=>r.at!=null).sort((a,b)=>b.at!-a.at!);
  const [id,setId]=useState("");
  const current=rows.find(r=>(r.url??r.title)===id)??rows[0];
  if(!current)return <p role="status">{news?.note || "暂无已发布的财经事件"}</p>;
  const day=dateCN(current.at!);
  return <div className="mp-pair"><section className="mp-panel mp-feature"><div className="mp-kicker">已发布事件</div>
    <div className="mp-calendar"><span>{day.slice(0,7)}</span><b>{day.slice(-2)}</b></div>
    <h2>{current.title}</h2><p>{news?.source} · {moment(current.at!)}</p>{current.detail && <p>{current.detail}</p>}
    {current.url && <a className="mp-original" href={current.url} target="_blank" rel="noopener noreferrer">阅读原文 ↗</a>}</section>
    <section className="mp-panel"><div className="mp-kicker">按发布时间</div><h3>财经事件时间线</h3><div className="mp-timeline">{rows.slice(0,7).map(r=>
      <TxButton variant="quiet" type="button" aria-pressed={r===current} key={r.url??r.title} onClick={()=>setId(r.url??r.title)}><time>{moment(r.at!).split(" ").at(-1)?.slice(0,5)}</time><span>{r.title}</span></TxButton>)}</div></section></div>;
}

export function MarketPulse({ctx,sections,sectors}:{ctx:ModuleContext;sections:Section[];sectors:Section}) {
  const [topic,setTopic]=useState<Topic>("today");
  const [trail, setTrail] = useState<Topic[]>([]);
  const back = () => {
    const last = trail.at(-1);
    if (!last) return false;
    setTrail(trail.slice(0,-1));
    setTopic(last);
    return true;
  };
  usePanelBack(ctx, back, "section");
  const news=sections.find(s=>s.kind==="headlines"),buyers=sections.find(s=>s.kind==="buyers");
  const lead=sectors.rows[0],headline=news?.rows[0];
  const titles={recent:"行业持续性",today:lead?.title??"行业涨幅",events:headline?.title??"财经快讯"};
  return <div className="mp"><style>{pulseStyles}</style><header className="mp-head"><div><small>A 股 · 市场观察</small><h1>市场涨什么</h1></div>
    {trail.length > 0 && <TxButton size="sm" variant="quiet" onClick={back}>← 返回{topics.find(([id])=>id===trail.at(-1))?.[1]}</TxButton>}
    {sectors.asAt && <small>行业快照 · {moment(sectors.asAt)}</small>}</header>
    <div className="mp-deck">{topics.map(([id,label])=><TxButton variant="quiet" key={id} type="button" data-kind={id} aria-pressed={topic===id} onClick={()=>{if (id!==topic) {setTrail([...trail.slice(-19),topic]); setTopic(id);}}}>
      <span className="mp-label">{label}</span><strong>{titles[id]}</strong><small>{id==="recent"?"近一周 · 行业榜快照":id==="today"?pct(lead?.percent)+" · 行业榜首":news?.source??"按发布时间"}</small><Artwork kind={id} stamp={headline?.at}/></TxButton>)}</div>
    {topic==="today"?<Today ctx={ctx} sectors={sectors}/>:topic==="recent"?<Recent ctx={ctx} sectors={sectors}/>:<Events news={news}/>}
    <div className="mp-lower"><SectorBoard section={sectors}/>{buyers && <section className="mp-panel"><div className="mp-kicker">资金动向</div>
      <h3>{buyers.source.includes("样本")?"热门股样本净流入":"个股主力净流入榜"}</h3><small className="mp-source">{buyers.source}{buyers.asAt?" · "+moment(buyers.asAt):""}</small>
      {buyers.note && <p role="status">{buyers.note}</p>}{buyers.rows.slice(0,6).map(r=><div className="mp-line" key={r.symbol??r.title}><span>{r.title}<small>{r.symbol}</small></span><b data-tone={tone(r.amount)}>{money(r.amount)}</b></div>)}
      {!buyers.rows.length && !buyers.note && <p>暂无资金数据</p>}</section>}</div></div>;
}
