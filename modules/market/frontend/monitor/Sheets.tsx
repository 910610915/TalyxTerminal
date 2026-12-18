import { TxButton } from "@talyx/sdk";
import { useEffect, useLayoutEffect, useMemo, useRef, useState, type DragEvent, type Dispatch, type SetStateAction } from "react";
import { createLayoutSyncDispatcher, type SyncableBinding } from "@talyx/sdk";
import {revise,visibleMarks,type History,type Action} from "./sketches";
import { MinuteChart } from "./MinuteChart";
import type { Period } from "./periods";
import { move, type Layout, type Zone } from "./layout";
import { periodOf, slotTree, splitRatios, syncOptions, type Views } from "./views";
import type { Snapshot } from "./types";

export function stale(snap: Snapshot, s: string) {
  const q = snap.quotes[s];
  return snap.session === "交易中" && !!q && snap.time - q.time > 30000;
}

type Props = {tree: Layout; snap: Snapshot; change: (layout: Layout, focus?: string) => void; edit: (s: string) => void;
  focus: (s: string) => void; views: Views; update: Dispatch<SetStateAction<Views>>; onPeriod: (id: string, p: Period) => void};
function zone(e: DragEvent): Zone {
  const r = e.currentTarget.getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width, y = (e.clientY - r.top) / r.height;
  return x < .25 ? "left" : x > .75 ? "right" : y < .25 ? "top" : y > .75 ? "bottom" : "center";
}

export function Sheets({ tree, snap, change, edit, views, update, focus, onPeriod }: Props) {
  const undo = useRef(new Map<string, History>());
  const [drag, setDrag] = useState("");
  const sync = syncOptions(views);
  const options = useRef(sync);
  const link = useMemo(() => {
    const bindings = new Map<string, SyncableBinding>();
    return {bindings, dispatcher:createLayoutSyncDispatcher(bindings, () => options.current)};
  }, []);
  useLayoutEffect(() => {
    options.current = sync;
    if (!sync.crosshair) link.bindings.forEach(b => b.syncCrosshair(null));
  }, [link, sync]);
  const display = useMemo(() => views.single ? slotTree(views) : tree, [tree, views]);
  const container = useRef<HTMLDivElement>(null);
  useEffect(() => {
    container.current?.querySelectorAll<HTMLElement>('[aria-selected="true"]').forEach(el => {
      const parent = el.parentElement!;
      if (el.offsetLeft < parent.scrollLeft || el.offsetLeft + el.offsetWidth > parent.scrollLeft + parent.clientWidth)
        parent.scrollLeft = el.offsetLeft;
    });
  }, [tree, views.symbol, views.single]);
  const [over, setOver] = useState<{s: string; side: Zone}>();
  function finish() { setDrag(""); setOver(undefined); }
  function render(node: Layout, patch: (n: Layout) => Layout): React.ReactElement {
    if (!("tabs" in node)) {
      return <Split node={node} change={next => {
        const layout = patch(next);
        if (views.single) update(v => ({...v, ratios:splitRatios(v, layout)}));
        else change(layout);
      }}
        first={render(node.first, n => patch({...node, first: n}))}
        second={render(node.second, n => patch({...node, second: n}))} />;
    }
    const id = node.active, s = views.single ? views.symbol : id, stock = snap.config.stocks[s];
    if (!stock) return <div/>;
    const first=snap.charts[s]?.[0]?.[0];
    const day=first ? Math.floor((first+28800000)/86400000) : 0;
    const book=views.drawings[s];
    const items=book?.day===day ? book.items : [];
    const key=s+":"+day;
    const history=undo.current.get(key)??{past:[],future:[]};
    function dispatch(action:Action) {
      const next=revise(items,history,id,action);
      if(!day || !next) return;
      undo.current.set(key,{past:next.past,future:next.future});
      update(v=>({...v,drawings:{...v.drawings,[s]:{day,items:next.items}}}));
    }
    return <section className="mn-pane" data-focused={!views.single && views.symbol === s}
      onPointerDownCapture={() => {
        if (!views.single && views.symbol !== s) update(v => ({...v, symbol:s}));
      }} onDragOver={e => {
      if (drag) { e.preventDefault(); e.dataTransfer.dropEffect = "move"; setOver({s, side: zone(e)}); }
    }} onDrop={e => {
      if (!drag) return;
      e.preventDefault(); change(move(tree, drag, s, zone(e)), drag); finish();
    }}>
      {!views.single && <div className="mn-tabs" role="tablist" onWheel={e => { if (e.deltaY) e.currentTarget.scrollLeft += e.deltaY; }}>
        {node.tabs.map(id => <TxButton variant="quiet" role="tab" aria-selected={s === id} draggable key={id}
          title={id + " · 拖到图表边缘分屏，拖到中央合并"}
          onDragStart={e => { e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", id); setDrag(id); }}
          onDragEnd={finish} onClick={() => focus(id)}>
          {snap.config.stocks[id]?.name} <small>{id.slice(0,6)}</small>
        </TxButton>)}
      </div>}
      <MinuteChart key={id + s + ":" + day}
        drawing={views.single ? {marks:visibleMarks(items,id),history,sync:views.syncDrawings,dispatch} : undefined} id={id} link={link} symbol={s} stock={stock} quote={snap.quotes[s]} rows={snap.charts[s]}
        period={periodOf(views,id)} onPeriod={period => onPeriod(id,period)}
        missing={snap.missing.includes(s)} stale={stale(snap, s)} edit={() => edit(s)} />
      {drag && over?.s === s && <div className={"mn-target " + over.side}>{over.side === "center" ? "合并标签" : "分屏"}</div>}
    </section>;
  }
  return <div className="mn-stage mn-charts" ref={container}>
    {views.single && <div className="mn-tabs" role="tablist" aria-label="联动股票"
      onWheel={e => { if (e.deltaY) e.currentTarget.scrollLeft += e.deltaY; }}>
      {Object.entries(snap.config.stocks).map(([s,stock]) =>
        <TxButton variant="quiet" key={s} role="tab" aria-selected={s === views.symbol} onClick={() => focus(s)}>
          {stock.name} <small>{s.slice(0,6)}</small>
        </TxButton>)}
    </div>}
    <div className="mn-stage" key={views.single ? views.count : "stocks"}>
      {render(display, n => n)}
    </div>
  </div>;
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
