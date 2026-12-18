import {TxButton,TxPopover, type SketchTool, type Sketch} from "@talyx/sdk";
import {useState} from "react";
import {tools,type Action,type History,type Mark} from "./sketches";

export type DrawingProps={
  marks:Mark[]; sync:boolean; history:History; dispatch:(a:Action)=>void;
};

export function SketchTools({sync,history,dispatch,selected,tool,arm}:DrawingProps & {
  selected?:Sketch;tool:SketchTool|null;arm:(t:SketchTool|null)=>void;
}) {
  const [open,setOpen]=useState(false);
  function run(action:Action) { setOpen(false);arm(null);dispatch(action); }
  return <TxPopover label="盯盘画线" className="mn-sketch" open={open} onOpenChange={setOpen}
    trigger={<TxButton variant="quiet" aria-pressed={!!tool||!!selected} title="画线工具与同步设置">{tool?tools[tool]:"画线"}</TxButton>}>
    <b>{sync?"新画线同步到同股各屏":"新画线仅在本屏显示"}</b>
    <div>{(Object.keys(tools) as SketchTool[]).map(t=>
      <TxButton key={t} variant="quiet" aria-pressed={tool===t} onClick={()=>{setOpen(false);arm(t);}}>{tools[t]}</TxButton>)}</div>
    {selected && <div>
      <TxButton onClick={()=>run({id:selected.id,item:{...selected,sync:selected.sync?null:"layout"}})}>
        {selected.sync?"停止同步":"在布局中同步"}</TxButton>
      <TxButton onClick={()=>run({id:selected.id,item:null})}>删除选中</TxButton>
    </div>}
    <div><TxButton disabled={!history.past.length} onClick={()=>run("undo")}>撤销</TxButton>
      <TxButton disabled={!history.future.length} onClick={()=>run("redo")}>重做</TxButton>
      <TxButton onClick={()=>{setOpen(false);arm(null);}}>取消画线</TxButton></div>
    <small>仅当天同股多周期 · Esc 取消 · Ctrl+Z 撤销</small>
  </TxPopover>;
}
