import { type Sketch, type SketchBinding, type SketchHost } from "@talyx/sdk";
import { DrawingController } from "./drawings/controller";
import type { Drawing } from "./drawings/types";
import { DrawingLayer } from "./engine/drawingLayer";
import { chartColors } from "./engine/theme";
import { TimeMap } from "./engine/timeMap";
import { PRICE_PANE } from "./wire";

// A lightweight chart without a Chart document can still use the native hit tests,
// drag handles, geometry and price labels. Never put monitor drawings in chart.db.
export function bindSketches(host: SketchHost): SketchBinding {
  let bars: {time:number;open:number;high:number;low:number;close:number;volume:number}[] = [];
  let map = new TimeMap({time:[], closeTime:[]}, {kind:"continuous", step:60000});
  const layer = new DrawingLayer({
    timeMap: () => map, geometryBars: () => bars, colors: chartColors(), pointValue:null,
    formatTime: time => new Date(time+8*3600000).toISOString().slice(11,16),
    formatPrice: value => value.toFixed(2),
  });
  const detach = host.attach(layer);
  const local = (_:number, x:number, y:number) => {
    const rect = host.element.getBoundingClientRect();
    return {pane:0, paneId:PRICE_PANE, x:x-rect.left, y:y-rect.top};
  };
  const controller = new DrawingController({
    element:host.element, local, layers:()=>[layer], layer:()=>layer,
    paneAt(x,y) {
      const hit=local(0,x,y);
      return hit.x>=0 && hit.x<layer.width && hit.y>=0 && hit.y<layer.height ? hit : null;
    },
  }, {
    async commit(commands) {
      for(const command of commands) {
        if(command.type==="drawing.delete") { host.commit(null,command.id); continue; }
        const original=command.type==="drawing.add" ? command.value : layer.drawing(command.id);
        if(!original) return false;
        const {id,tool,sync}=original;
        host.commit({id,tool:tool as Sketch["tool"],sync,
          points:command.type==="drawing.update"?command.patch.points:original.points},id);
      }
      return true;
    },
    select:host.select, toolDone:host.done, open:host.select, menu:host.select,
  }, {magnet:"off", keepDrawing:false, syncDrawings:host.sync});
  return {
    show(items) {
      const drawings:Drawing[]=items.map(item=>({...item, paneId:PRICE_PANE, style:{}, settings:{},
        visibility:{}, locked:false, visible:true}));
      // Native tools leave the committed geometry in preview until the host
      // acknowledges it. Keeping it would mask later edits from another pane.
      layer.show(drawings, controller.isInteracting() ? layer.previewDrawing : null);
      if(layer.focus.selected && !items.some(item=>item.id===layer.focus.selected)) {
        controller.select(null); host.select(null);
      }
    },
    arm(tool) { controller.arm(tool); },
    bars(data,step) {
      bars=data.map(([time,open,high,low,close,volume])=>({time,open,high,low,close,volume}));
      map=new TimeMap({time:bars.map(b=>b.time),closeTime:bars.map(b=>b.time+step)}, {kind:"continuous",step});
      layer.redraw();
    },
    dispose() { controller.dispose(); detach(); },
  };
}
