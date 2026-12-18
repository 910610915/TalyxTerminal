import { SketchTools,type DrawingProps } from "./SketchTools";
import {useSyncExternalStore} from "react";
import { TxButton, sketchProvider, watchSketches, type SketchBinding, type SketchTool } from "@talyx/sdk";
import { useEffect, useRef, useState } from "react";
import { CandlestickSeries, ColorType, createChart, CrosshairMode, HistogramSeries, LineSeries, type UTCTimestamp } from "lightweight-charts";
import { pct, stamp, tone, type Bar, type Quote, type Stock } from "./types";

import { aggregate, periods, type Period } from "./periods";
import { attachLink, type LinkTarget } from "./timeLink";

type SketchProps = {drawing?: DrawingProps; tool:SketchTool|null; arm:(t:SketchTool|null)=>void; select:(id:string|null)=>void};
function Plot({ rows, quote, period, id, symbol, link, ...props }: LinkTarget & SketchProps & {rows: Bar[]; quote?: Quote}) {
  const provider=useSyncExternalStore(watchSketches,sketchProvider);
  const enabled=!!props.drawing;
  const binding=useRef<SketchBinding>();
  const latest=useRef(props);
  latest.current=props;
  const line = period === 0;
  const host = useRef<HTMLDivElement>(null);
  const update = useRef<(data: Bar[], q?: Quote) => void>();
  const [hover, setHover] = useState<Bar>();
  const [guide, setGuide] = useState<number>();
  useEffect(() => {
    const el = host.current!;
    const css = getComputedStyle(el);
    const color = (key: string) => css.getPropertyValue("--tx-" + key).trim();
    const up = color("up"), down = color("down");
    const chart = createChart(el, {
      autoSize: true,
      crosshair: {mode:CrosshairMode.Normal},
      layout: { background: { type: ColorType.Solid, color: color("panel") }, textColor: color("text-2"), fontSize: 11 },
      grid: { vertLines: {color: color("line")}, horzLines: {color: color("line")} },
      timeScale: { timeVisible: true, secondsVisible: false, borderVisible: false, minBarSpacing: .3,
        tickMarkFormatter: (t: unknown) => stamp(Number(t) * 1000).slice(6, 11) },
      localization: {timeFormatter: (t: number) => stamp(t * 1000).slice(6, 11)},
      rightPriceScale: {borderVisible: false, scaleMargins: {top: .1, bottom: .26}},
    });
    const candle = chart.addSeries(CandlestickSeries, {upColor: up, downColor: down, wickUpColor: up, wickDownColor: down,
      borderVisible: false, visible: !line});
    const price = chart.addSeries(LineSeries, {color: color("ember-text"), lineWidth: 2, visible: line});
    const volume = chart.addSeries(HistogramSeries, {priceScaleId: "volume", priceFormat: {type: "volume"},
      priceLineVisible: false, lastValueVisible: false});
    volume.priceScale().applyOptions({scaleMargins: {top: .82, bottom: 0}});
    let current: Bar[] = [], previous = "", date = "";
    const detach = attachLink({id,symbol,link,period}, el, chart, line ? price : candle, () => current,
      (bar,x) => { setHover(bar); setGuide(x); });
    if(enabled && provider) {
      const series=line?price:candle;
      binding.current=provider({
        element:el, sync:()=>!!latest.current.drawing?.sync,
        attach(primitive) {
          const layer=primitive as Parameters<typeof series.attachPrimitive>[0];
          series.attachPrimitive(layer);
          return ()=>series.detachPrimitive(layer);
        },
        select:id=>latest.current.select(id), done:()=>latest.current.arm(null),
        commit:(item,id)=>latest.current.drawing?.dispatch({item,id}),
      });
    }
    update.current = (data, q) => {
      const key = JSON.stringify([data, q?.price, q && Math.floor(q.time / 60000)]);
      if (previous === key) return;
      previous = key;
      current = data.slice();
      const last = data.at(-1)!;
      if (q && q.time >= last[0] && q.time < last[0] + 60000) {
        current[current.length - 1] = [last[0], last[1], Math.max(last[2], q.price), Math.min(last[3], q.price), q.price, last[5]];
      }
      current = aggregate(current, period);
      const points = current.map(([ms, open, high, low, close]) => ({time: ms / 1000 as UTCTimestamp, open, high, low, close}));
      if (line) price.setData(points.map(p => ({time: p.time, value: p.close})));
      else candle.setData(points);
      volume.setData(points.map((p,i) => ({time: p.time, value: current[i][5], color: p.close >= p.open ? up : down})));
      binding.current?.bars(current, Math.max(1,period)*60000);
      const next = stamp(last[0]).slice(0,5);
      if (next !== date) { date = next; chart.timeScale().fitContent(); }
    };
    return () => { update.current = undefined; binding.current?.dispose(); binding.current=undefined; detach(); chart.remove(); };
  }, [line, period, id, symbol, link, enabled, provider]);
  useEffect(()=>{ binding.current?.show(props.drawing?.marks??[]); },[provider, props.drawing?.marks]);
  useEffect(()=>{ binding.current?.arm(props.tool); },[provider,props.tool]);
  useEffect(() => { update.current?.(rows, quote); }, [rows, quote, period, provider, enabled]);
  return <div className="mn-plot" ref={host} tabIndex={-1}
    onKeyDownCapture={e=>{
      if(!props.drawing) return;
      if(e.key==="Escape" && props.tool) {props.arm(null); e.stopPropagation();}
      if(e.ctrlKey && ["z","y"].includes(e.key.toLowerCase())) {
        e.stopPropagation();e.preventDefault();props.arm(null);
        props.drawing.dispatch(e.key.toLowerCase()==="z"&&!e.shiftKey?"undo":"redo");
      }
    }}>
    {guide !== undefined && <div className="mn-guide" style={{left:guide}}/>}
    {hover && <div className="mn-ohlc">{stamp(hover[0]).slice(6,11)}　开 {hover[1]}　高 {hover[2]}　低 {hover[3]}　收 {hover[4]}　量 {hover[5].toLocaleString()} 股</div>}
  </div>;
}

export function MinuteChart({drawing,id, link, symbol, stock, quote, rows, missing, stale, edit, period, onPeriod}: LinkTarget & {
  drawing?:DrawingProps; onPeriod: (value: Period) => void;
  stock: Stock; quote?: Quote; rows?: Bar[]; missing: boolean; stale: boolean; edit: () => void;
}) {
  const [tool,arm]=useState<SketchTool|null>(null);
  const [selected,select]=useState<string|null>(null);
  const provider=useSyncExternalStore(watchSketches,sketchProvider);
  useEffect(()=>{ arm(null); select(null); },[period,!!rows?.length]);
  return <>
    <div className="mn-strip">
      <b className="mn-name">{stock.name}</b><small className="mn-code">{symbol}</small>
      <strong style={{color: tone(quote)}}>{quote?.price.toFixed(2) ?? "—"}　{pct(quote)}</strong>
      <small className="mn-range">昨收 {quote?.prevClose ?? "—"}　高 {quote?.high ?? "—"}　低 {quote?.low ?? "—"}</small>
      <small className="mn-asof">{quote && stamp(quote.time)}</small>
      {!stock.enabled ? <em>已暂停</em> : stale ? <em>报价延迟</em> : missing && <em>分钟线更新失败</em>}
      <span className="mn-spacer"/>
      <TxButton variant="quiet" onClick={edit}>提醒 · {stock.rules.length}</TxButton>
    </div>
    <div className="mn-periods" role="group" aria-label="图表周期">
      {drawing && provider && !!rows?.length && <div className="mn-draw">
        <SketchTools {...drawing} selected={drawing.marks.find(d=>d.id===selected)} tool={tool} arm={arm}/>
      </div>}
      {periods.map(n => <TxButton variant="quiet" key={n} aria-pressed={period === n} aria-label={n ? n + "分钟" : "分时"} onClick={() => onPeriod(n)}
        title={n ? n + " 分钟 K 线 · 不改变提醒设置" : "分时折线"}>
        {n ? <>{n}<span>分钟</span></> : "分时"}
      </TxButton>)}
      <TxButton variant="quiet" className="mn-latest" title="回到最新 K 线" aria-label="回到最新 K 线"
        disabled={!rows?.length} onClick={() => link.dispatcher.jumpToLatest(id)}>最新 ↦</TxButton>
    </div>
    {rows?.length ? <Plot key={period} drawing={drawing} tool={tool} arm={arm} select={select} id={id} symbol={symbol} link={link} rows={rows} quote={quote} period={period}/> :
      <div className="mn-center">{!stock.enabled ? "已暂停，开启后加载分钟图" : missing ?
        "腾讯暂未提供有效分钟线，价格提醒可独立运行" : "正在读取分钟行情…"}</div>}
  </>;
}
