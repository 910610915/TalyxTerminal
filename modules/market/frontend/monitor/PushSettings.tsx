import { useEffect, useState } from "react";
import { TxButton, TxInput, TxSelect, TxSwitch, type ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";

type Policy = { revision:number; enabled:boolean; minimum:number; scope:string; channelIds:string[]; merge:boolean };
type Channel = { id:string; name:string; kind:string; available:boolean };
type Settings = { config:Policy; channels:Channel[]; error?:string };
type Results = { latest:Record<string,{status:string; attempts?:number}>; overflow:boolean };
const kinds:Record<string,string> = { telegram:"Telegram", discord:"Discord", feishu:"飞书", dingtalk:"钉钉", webhook:"Webhook" };
const states:Record<string,string> = { submitting:"提交中", pending:"排队中", sending:"发送中",
  sent:"已送达渠道", failed:"发送失败", unknown:"未确认", cancelled:"已取消" };

export function PushSettings({ctx, close, saved}: {ctx:ModuleContext; close:()=>void; saved:(enabled:boolean, pending:boolean)=>void}) {
  const [policy, set] = useState<Policy>();
  const [channels, list] = useState<Channel[]>([]);
  const [error, warn] = useState("");
  const [busy, wait] = useState(false);
  const [results, update] = useState<Results>();
  useEffect(() => {
    let gone = false;
    let timer = 0;
    async function receipts() {
      try {
        const data = await panelCall<Results>(ctx, "monitor", {action:"pushReceipts"});
        if (!gone) update(data);
      } catch { /* A receipt is optional. */ }
      if (!gone) timer = window.setTimeout(receipts, 4000);
    }
    panelCall<Settings>(ctx, "monitor", {action:"pushSettings"}).then(data => {
      if (gone) return;
      list(data.channels);
      set(data.config);
      warn(data.error ?? "");
      if (data.config.enabled && data.config.channelIds.length) void receipts();
    }).catch(() => { if (!gone) warn("读取推送设置失败，请重新打开"); });
    return () => { gone = true; window.clearTimeout(timer); };
  }, [ctx]);

  const chosen = channels.filter(c => c.available && policy?.channelIds.includes(c.id)).map(c => c.id);
  const pending = policy?.enabled && !chosen.length;
  async function save() {
    if (busy || !policy) return;
    wait(true);
    try {
      const result = await panelCall<{error?:string;config:Policy}>(ctx, "monitor",
        {action:"pushSave", config:{...policy, channelIds:policy.enabled ? chosen : policy.channelIds}});
      if (result.error) warn(result.error);
      else saved(result.config.enabled, result.config.enabled && !result.config.channelIds.length);
    } catch { warn("设置未保存，请稍后重试"); }
    finally { wait(false); }
  }

  return <div className="mn-cover" onKeyDown={e => {
    if (e.key === "Escape" && !busy) { e.stopPropagation(); close(); }
  }}>
    <form className="mn-dialog mn-push" role="dialog" aria-label="盯盘消息推送" onSubmit={e => {e.preventDefault(); void save();}}>
      <header><b>盯盘消息推送</b><span className="mn-spacer"/>
        <TxButton autoFocus variant="quiet" type="button" disabled={busy} onClick={close} aria-label="关闭">×</TxButton>
      </header>
      {policy ? <div className="mn-fields">
        <div className="mn-picker">
          <TxSwitch label="开启外部推送" checked={policy.enabled} onCheckedChange={enabled => set({...policy, enabled})}/>
          {pending ? <em role="status">待配置 · 可以先保存偏好。勾选渠道并再次保存后，才会发送新提醒。</em>
            : <small>对所有盯盘股票生效。仅转发新触发的提醒，不改变本机弹窗和声音。</small>}
        </div>
        <div className="mn-picker">
          <div className="mn-line"><b>通知渠道</b><span className="mn-spacer"/><small>可多选 · 本次运行最近回执</small></div>
          {channels.map(c => {
            const result = results?.latest[c.id];
            return <label key={c.id} className="mn-recipient">
              <TxInput type="checkbox" disabled={!c.available || busy} checked={chosen.includes(c.id)}
                onChange={e => set({...policy, channelIds:e.target.checked ? [...chosen,c.id] : chosen.filter(id => id !== c.id)})}/>
              <span>{c.name}</span><small>{kinds[c.kind] ?? c.kind}</small>
              {!c.available ? <small>不可用</small> : result && <small role="status" data-status={result.status}>
                {states[result.status] ?? "未确认"}{result.attempts ? " · "+result.attempts+" 次" : ""}
              </small>}
            </label>;
          })}
          {!channels.some(c=>c.available) && <small>暂无可用渠道。请先到「设置 → 全局 → 平台 → 通知」添加并启用渠道，再重新打开这里。</small>}
          {policy.enabled && policy.channelIds.length>chosen.length && <em>有渠道不可用，保存时仅保留勾选的可用渠道。</em>}
          {results?.overflow && <em>推送队列曾满，部分消息仅保留在本机。</em>}
        </div>
        <label>推送范围<span className="mn-spacer"/>
          <TxSelect value={policy.scope} onChange={e=>set({...policy,scope:e.target.value})}>
            <option value="both">智能预警和自定义提醒</option><option value="smart">仅智能预警</option>
            <option value="manual">仅自定义提醒</option>
          </TxSelect>
        </label>
        <label>推送等级<span className="mn-spacer"/>
          <TxSelect value={policy.minimum} onChange={e=>set({...policy,minimum:Number(e.target.value)})}>
            <option value={1}>全部提醒</option><option value={2}>重要及以上</option><option value={3}>仅紧急</option>
          </TxSelect>
        </label>
        <small>方向 · 跟随智能预警弹窗模式，仅记录和补记不推送。<br/>
          重要 · 智能重要异动和自定义提醒。<br/>
          紧急 · 涨停打开，或智能重要异动中近 5 分钟涨跌幅绝对值达到 3%。</small>
        <TxSwitch label="合并 5 秒内的提醒" checked={policy.merge} onCheckedChange={merge=>set({...policy,merge})}/>
        <small>合并时保留各股票、价格和触发原因。平台对可重试的发送失败最多尝试 3 次，结果不明时不重复发送。</small>
      </div> : !error && <div className="mn-fields">正在读取通知渠道…</div>}
      <footer>{error && <em role="alert">{error}</em>}<span className="mn-spacer"/>
        <TxButton variant="quiet" type="button" disabled={busy} onClick={close}>取消</TxButton>
        <TxButton variant="quiet" className="primary" type="submit" disabled={busy || !policy}>
          {busy ? "保存中…" : pending ? "保存偏好" : "保存"}
        </TxButton>
      </footer>
    </form>
  </div>;
}
