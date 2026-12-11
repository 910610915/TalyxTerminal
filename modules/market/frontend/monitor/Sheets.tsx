import { useEffect, useRef, useState, type DragEvent } from "react";
import { MinuteChart } from "./MinuteChart";
import type { Period } from "./periods";
import { mapGroups, move, type Layout, type Zone } from "./layout";
import type { Snapshot } from "./types";

export function stale(snap: Snapshot, s: string) {
  const q = snap.quotes[s];
  return snap.session === "交易中" && !!q && snap.time - q.time > 30000;
}

type Props = {tree: Layout; snap: Snapshot; change: (layout: Layout) => void; edit: (s: string) => void};
function zone(e: DragEvent): Zone {
  const r = e.currentTarget.getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width, y = (e.clientY - r.top) / r.height;
  return x < .25 ? "left" : x > .75 ? "right" : y < .25 ? "top" : y > .75 ? "bottom" : "center";
}

export function Sheets({ tree, snap, change, edit }: Props) {
  const [drag, setDrag] = useState("");
  const [periods, setPeriods] = useState<Record<string, Period>>({});
  const container = useRef<HTMLDivElement>(null);
  useEffect(() => {
    container.current?.querySelectorAll<HTMLElement>('[aria-selected="true"]').forEach(el => {
      const parent = el.parentElement!;
      if (el.offsetLeft < parent.scrollLeft || el.offsetLeft + el.offsetWidth > parent.scrollLeft + parent.clientWidth)
        parent.scrollLeft = el.offsetLeft;
    });
  }, [tree]);
  const [over, setOver] = useState<{s: string; side: Zone}>();
  function finish() { setDrag(""); setOver(undefined); }
  function render(node: Layout, patch: (n: Layout) => Layout): React.ReactElement {
    if (!("tabs" in node)) {
      return <Split node={node} change={next => change(patch(next))}
        first={render(node.first, n => patch({...node, first: n}))}
        second={render(node.second, n => patch({...node, second: n}))} />;
    }
    const s = node.active, stock = snap.config.stocks[s];
    if (!stock) return <div/>;
    return <section className="mn-pane" onDragOver={e => {
      if (drag) { e.preventDefault(); e.dataTransfer.dropEffect = "move"; setOver({s, side: zone(e)}); }
    }} onDrop={e => {
      if (!drag) return;
      e.preventDefault(); change(move(tree, drag, s, zone(e))); finish();
    }}>
      <div className="mn-tabs" role="tablist" onWheel={e => { if (e.deltaY) e.currentTarget.scrollLeft += e.deltaY; }}>
        {node.tabs.map(id => <button role="tab" aria-selected={s === id} draggable key={id}
          title={id + " · 拖到图表边缘分屏，拖到中央合并"}
          onDragStart={e => { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", id); setDrag(id); }}
          onDragEnd={finish} onClick={() => change(mapGroups(tree, g => g === node ? {...g, active: id} : g))}>
          {snap.config.stocks[id]?.name} <small>{id.slice(0,6)}</small>
        </button>)}
      </div>
      <MinuteChart key={s} symbol={s} stock={stock} quote={snap.quotes[s]} rows={snap.charts[s]}
        period={periods[s] ?? 1} onPeriod={period => setPeriods(prev => ({...prev, [s]: period}))}
        missing={snap.missing.includes(s)} stale={stale(snap, s)} edit={() => edit(s)} />
      {drag && over?.s === s && <div className={"mn-target " + over.side}>{over.side === "center" ? "合并标签" : "分屏"}</div>}
    </section>;
  }
  return <div className="mn-stage" ref={container}>{render(tree, n => n)}</div>;
}

function Split({node, first, second, change}: {node: Exclude<Layout, {tabs: string[]}>; first: React.ReactElement;
  second: React.ReactElement; change: (n: Layout) => void}) {
  const box = useRef<HTMLDivElement>(null);
  const x = node.axis === "x";
  const ratio = useRef(node.ratio);
  useEffect(() => { ratio.current = node.ratio; }, [node.ratio]);
  return <div ref={box} className={"mn-split " + node.axis} style={{"--ratio": node.ratio} as React.CSSProperties}>
    {first}
    <div className="mn-grip" role="separator" aria-orientation={x ? "vertical" : "horizontal"}
      onDoubleClick={() => change({...node, ratio: .5})}
      onPointerDown={e => e.currentTarget.setPointerCapture(e.pointerId)}
      onPointerMove={e => {
        if (!e.currentTarget.hasPointerCapture(e.pointerId)) return;
        const r = box.current!.getBoundingClientRect();
        ratio.current = Math.max(.15, Math.min(.85, x ? (e.clientX - r.left) / r.width : (e.clientY - r.top) / r.height));
        box.current!.style.setProperty("--ratio", String(ratio.current));
      }} onPointerUp={() => change({...node, ratio: ratio.current})} />
    {second}
  </div>;
}
