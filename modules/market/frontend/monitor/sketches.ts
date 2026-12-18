import type { Sketch, SketchTool } from "@talyx/sdk";

export const tools: Record<SketchTool,string> = {
  hline:"水平线",trendline:"趋势线",vline:"垂直线",ray:"射线",rect:"矩形",arrow:"箭头",fib:"斐波那契回撤",
};
export type Mark = Sketch & { slot:string };
export type Book = { day:number; items:Mark[] };
export type History = { past:Mark[][]; future:Mark[][] };
export type Action = {id:string; item:Sketch|null} | "undo" | "redo";

export function validBook(book:Book) {
  return Number.isSafeInteger(book?.day) && Array.isArray(book.items) && book.items.every(d=>
    d && typeof d.tool==="string" && Object.hasOwn(tools,d.tool) && typeof d.id==="string" && typeof d.slot==="string" &&
    Array.isArray(d.points) && d.points.length===(["hline","vline"].includes(d.tool)?1:2) &&
    d.points.every(p=>p && Number.isFinite(p.time) && Number.isFinite(p.price)));
}

export function visibleMarks(items:Mark[], slot:string) {
  return items.filter(d=>d.sync==="layout" || d.slot===slot);
}

// Layout-synced drawings are one object. No round trip through another pane's
// coarser timestamps or pixels. Detaching keeps the copy in the current pane.
export function revise(items:Mark[], history:History, slot:string, action:Action) {
  const {past,future}=history;
  if(action==="undo") return past.length ? {items:past.at(-1)!,past:past.slice(0,-1),future:[items,...future]} : null;
  if(action==="redo") return future.length ? {items:future[0],past:[...past,items],future:future.slice(1)} : null;
  const {id,item}=action;
  const index=items.findIndex(d=>d.id===id);
  const next=items.slice();
  if(item) next[index<0?items.length:index]={...item,slot};
  else if(index>=0) next.splice(index,1);
  else return null;
  return {items:next,past:[...past.slice(-29),items],future:[]};
}
