import { useEffect, useRef, useState } from "react";
import { CandlestickSeries, ColorType, createChart, HistogramSeries, LineSeries, type UTCTimestamp } from "lightweight-charts";
import { pct, stamp, tone, type Bar, type Quote, type Stock } from "./types";

import { aggregate, periods, type Period } from "./periods";

function Plot({ rows, quote, period }: {rows: Bar[]; quote?: Quote; period: Period}) {
  const line = period === 0;
  const host = useRef<HTMLDivElement>(null);
  const update = useRef<(data: Bar[], q?: Quote) => void>();
  const [hover, setHover] = useState<Bar>();
  useEffect(() => {
    const el = host.current!;
    const css = getComputedStyle(el);
    const color = (key: string) => css.getPropertyValue("--tx-" + key).trim();
    const up = color("up"), down = color("down");
    const chart = createChart(el, {
      autoSize: true,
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
    chart.subscribeCrosshairMove(e => setHover(e.time ? current.find(b => b[0] === Number(e.time) * 1000) : undefined));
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
      const next = stamp(last[0]).slice(0,5);
      if (next !== date) { date = next; chart.timeScale().fitContent(); }
    };
    return () => { update.current = undefined; chart.remove(); };
  }, [line, period]);
  useEffect(() => { update.current?.(rows, quote); }, [rows, quote, period]);
  return <div className="mn-plot" ref={host}>
    {hover && <div className="mn-ohlc">{stamp(hover[0]).slice(6,11)}　开 {hover[1]}　高 {hover[2]}　低 {hover[3]}　收 {hover[4]}　量 {hover[5].toLocaleString()} 股</div>}
  </div>;
}

export function MinuteChart({symbol, stock, quote, rows, missing, stale, edit, period, onPeriod}: {
  period: Period; onPeriod: (value: Period) => void;
  symbol: string; stock: Stock; quote?: Quote; rows?: Bar[]; missing: boolean; stale: boolean; edit: () => void;
}) {
  return <>
    <div className="mn-strip">
      <b className="mn-name">{stock.name}</b><small className="mn-code">{symbol}</small>
      <strong style={{color: tone(quote)}}>{quote?.price.toFixed(2) ?? "—"}　{pct(quote)}</strong>
      <small className="mn-range">昨收 {quote?.prevClose ?? "—"}　高 {quote?.high ?? "—"}　低 {quote?.low ?? "—"}</small>
      <small className="mn-asof">{quote && stamp(quote.time)}</small>
      {!stock.enabled ? <em>已暂停</em> : stale ? <em>报价延迟</em> : missing && <em>分钟线更新失败</em>}
      <span className="mn-spacer"/>
      <button onClick={edit}>提醒 · {stock.rules.length}</button>
    </div>
    <div className="mn-periods" role="group" aria-label="图表周期">
      {periods.map(n => <button key={n} aria-pressed={period === n} onClick={() => onPeriod(n)}
        title={n ? n + " 分钟 K 线 · 不改变提醒设置" : "分时折线"}>
        {n ? <>{n}<span>分钟</span></> : "分时"}
      </button>)}
    </div>
    {rows?.length ? <Plot key={period} rows={rows} quote={quote} period={period}/> :
      <div className="mn-center">{!stock.enabled ? "已暂停，开启后加载分钟图" : missing ?
        "腾讯暂未提供有效分钟线，价格提醒可独立运行" : "正在读取分钟行情…"}</div>}
  </>;
}
