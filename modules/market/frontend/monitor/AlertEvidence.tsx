import { useState } from "react";
import { TxButton, type ModuleContext } from "@talyx/sdk";
import { panelCall } from "../panel/data";
import type { Evidence, Snapshot } from "./types";

type Alert = Snapshot["events"][number];
const ratio = (v: number | null) => v == null ? "无基准" : v.toFixed(2) + " 倍";
const pct = (v: number) => (v > 0 ? "+" : "") + v.toFixed(2) + "%";
const shares = (v: number) => v.toLocaleString("zh-CN", {maximumFractionDigits: 1}) + " 股";
const price = (v: number) => v.toFixed(2);
const tone = (v: number) => v > 0 ? "var(--tx-up)" : v < 0 ? "var(--tx-down)" : "var(--tx-text)";

const rules: Record<string, string> = {
  "异常放量": "这一分钟成交明显放大。仅凭成交量无法判断资金方向。",
  "放量上涨": "成交量放大的同时，价格达到上行门槛。",
  "放量下跌": "成交量放大的同时，价格达到下行门槛。",
  "快速拉升": "近 1 或 5 分钟的涨幅达到这只股票的波动门槛。",
  "快速跳水": "近 1 或 5 分钟的跌幅达到这只股票的波动门槛。",
  "5 分钟急涨": "近 5 分钟涨幅达到 1%，触发急涨保护。",
  "5 分钟急跌": "近 5 分钟跌幅达到 1%，触发急跌保护。",
  "上行预警": "短线走强，收盘价突破此前 5 根分钟线的收盘高点，方向待确认。",
  "下行预警": "短线走弱，收盘价跌破此前 5 根分钟线的收盘低点，方向待确认。",
};

function analysis(d: Evidence, label: string) {
  const up = d.side > 0;
  if (!d.side) {
    const trend = d.five === 0 ? "持平" : d.five > 0 ? "走高" : "走低";
    return "成交量突增，近 5 分钟价格" + trend + "。这条记录只反映成交活跃度，无法据此判断资金流向。";
  }
  if (d.kind === "tip") {
    const pace = d.two * d.side >= .45 && d.five * d.side >= .2;
    const extreme = up ? "突破前 5 根收盘高点 " + price(d.high5) : "跌破前 5 根收盘低点 " + price(d.low5);
    return extreme + " 元。近 2 / 5 分钟" + (up ? "涨幅" : "跌幅") +
      "分别达到 " + (pace ? "0.45% / 0.20%" : "0.25% / 0.50%") + " 的门槛，方向待确认。";
  }
  if (d.kind === "guard") return rules[label];
  const short = Math.abs(d.one) >= d.t1;
  const combo = label === "放量上涨" || label === "放量下跌";
  const threshold = (short ? d.t1 : d.t5).toFixed(2);
  return "近 " + (short ? "1" : "5") + " 分钟" + (up ? "涨幅" : "跌幅") +
    "达到动态门槛 " + threshold + "%。" + (combo ? "同一分钟也满足放量条件。" :
    d.five * d.one < 0 ? "短时价格与近 5 分钟走势相反，注意波动。" : "价格变化触发提醒，无需同时放量。");
}

export function AlertEvidence({ctx, event}: {ctx: ModuleContext; event: Alert}) {
  const [review, setReview] = useState<{evidence?: Evidence; error?: string}>({});
  const [busy, setBusy] = useState(false);
  const d = event.evidence ?? review.evidence;
  const label = event.rule.split(" · ")[1] ?? "";
  async function replay() {
    setBusy(true);
    const {symbol, time, rule} = event;
    try {
      const result = await panelCall<typeof review>(ctx, "monitor", {action: "reviewAlert", symbol, time, rule});
      setReview(result.evidence || result.error ? result : {error: "当前版本暂不支持复核。"});
    } catch {
      setReview({error: "暂时无法复核，原提醒已保留。"});
    } finally { setBusy(false); }
  }
  if (!d) return <div className="mn-evidence">
    <b>{rules[label] ?? "智能预警"}</b>
    <small>{review.error ?? "旧记录未保存触发数据。可用原来源的历史分钟线复核，结果仅供对照。"}</small>
    <TxButton variant="quiet" disabled={busy} onClick={replay}>
      {busy ? "正在复核…" : review.error ? "重新复核" : "用历史分钟线复核"}
    </TxButton>
  </div>;

  const volumeRule = !d.side || label === "放量上涨" || label === "放量下跌";
  return <div className="mn-evidence">
    <div className="mn-history-line"><b>{event.evidence ? "触发时数据" : "历史复核 · 非原始快照"}</b>
      <span className="mn-spacer"/><small>{d.stage ?? (d.kind === "tip" ? "方向待确认" : "幅度保护")}</small></div>
    <div className="mn-moves">
      {([d.one, d.two, d.five]).map((v, i) => <span key={i}>近 {[1, 2, 5][i]} 分钟
        <strong style={{color:tone(v)}}>{pct(v)}</strong></span>)}
    </div>
    <div className="mn-reason">{analysis(d, label)}</div>
    <dl>
      <dt>5 分钟前 → 触发价</dt><dd>{price(d.from5)} → {price(event.price)} 元</dd>
      <dt>该分钟成交量</dt><dd>{shares(d.volume)}</dd>
      {!d.opening && <><dt>前 5 分钟均量</dt><dd>{shares(d.baseline)}</dd></>}
      <dt>{d.opening ? "午后同分钟基准" : "历史同期基准"}</dt><dd>{shares(d.history)}</dd>
      {!d.opening && <><dt>相对近期</dt><dd>{ratio(d.recent)}</dd></>}
      <dt>相对历史</dt><dd>{ratio(d.typical)}</dd>
    </dl>
    <small>{d.opening ? "午后前 5 分钟单独计算，取前 3 个交易日同一分钟成交量中位数。" :
      "历史基准取前 3 个交易日同一时段前后 10 分钟的成交量中位数，上午和下午分开计算。"}
      {volumeRule && (d.opening ? "放量门槛为历史基准的 2 倍。" : "放量需同时达到近期均量的 2 倍和历史基准的 1.5 倍。")}</small>
    {event.rule.includes("备源") && <small>使用新浪备源确认行情。备源方向提醒按重要级别显示。</small>}
  </div>;
}
