import { TxButton, TxSelect, TxInput } from "@talyx/sdk";
import { useState } from "react";
import { TxIcon, TxPopover, type ModuleContext } from "@talyx/sdk";
import { StockPicker } from "./StockPicker";
import { bases, kinds, stamp, type Basis, type Config, type Rule, type Settings } from "./types";

const blank: Settings = {cooldown: 5, rules: [], sound: true};
type Kind = Rule["kind"];
const examples: Record<Kind, string> = {
  crossUp: "目标价 10 元，从 9.99 涨到 10.01 元会提醒。只涨到 10 元不触发。",
  crossDown: "目标价 10 元，从 10.01 跌到 9.99 元会提醒。只跌到 10 元不触发。",
  above: "设为 10 元，价格从 10 元涨到 10.01 元时提醒。持续高于 10 元不会重复提醒。",
  below: "设为 10 元，价格从 10 元跌到 9.99 元时提醒。持续低于 10 元不会重复提醒。",
  gain: "昨收 10 元，设为 3%，今天涨到 10.30 元时提醒。",
  loss: "昨收 10 元，设为 3%，今天跌到 9.70 元时提醒。跌幅填 3，不用填负号。",
  volume: "前 5 分钟平均每分钟成交 1 万股，设为 3 倍，最近一个完整分钟成交达到 3 万股时提醒。",
  unseal: "涨停价 11 元，上次报价为 11 元，这次回落到 10.99 元时提醒。无需设置阈值。",
};

function Picker<T extends string>({value, onChange, label, options, examplesByKey}: {
  value: T; onChange: (key: T) => void; label: string; options: Record<T, string[]>; examplesByKey?: Record<T, string>;
}) {
  const [open, setOpen] = useState(false);
  const [preview, show] = useState(value);
  const help = (key: T) => options[key][examplesByKey ? 2 : 1];
  return <TxPopover label={"选择" + label} open={open} onOpenChange={next => {show(value); setOpen(next);}}
    className="mn-condition-picker" side="right"
    trigger={<TxButton variant="quiet" className="mn-condition-trigger" type="button" aria-label={label + " · " + options[value][0]} title={help(value)}>
      {options[value][0]}<TxIcon name="chevron-down"/>
    </TxButton>}>
    <div className="mn-condition-options" onKeyDown={e => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      e.preventDefault();
      const buttons = Array.from(e.currentTarget.querySelectorAll("button"));
      const index = buttons.indexOf(e.target as HTMLButtonElement);
      buttons[(index + (e.key === "ArrowDown" ? 1 : -1) + buttons.length) % buttons.length].focus();
    }}>
      {(Object.keys(options) as T[]).map(key => <TxButton variant="quiet" type="button" key={key}
        aria-pressed={value === key} data-autofocus={value === key ? "" : undefined}
        aria-description={help(key)} data-preview={preview === key}
        onMouseEnter={() => show(key)} onFocus={e => {
          show(key); e.currentTarget.scrollIntoView({block:"nearest"});
        }} onClick={() => {if (key !== value) onChange(key); setOpen(false);}}>
        {options[key][0]}{value === key && <TxIcon name="check"/>}
      </TxButton>)}
    </div>
    <div className="mn-condition-help" aria-live="polite">
      <b>{options[preview][0]}</b>
      <div>{help(preview)}。</div>
      <small>例如，{examplesByKey?.[preview] ?? options[preview][2]}</small>
    </div>
  </TxPopover>;
}

function initialSettings(ids: string[], stocks: Config["stocks"]): Settings {
  const first = stocks[ids[0]];
  if (!first) return blank;
  const rules = first.rules.map((r, i) => {
    if (r.basis !== "custom") return r;
    const prices: Record<string, number> = {};
    for (const s of ids) {
      const own = stocks[s].rules[i];
      if (own?.basis === "custom" && own.customPrice) prices[s] = own.customPrice;
    }
    return {...r, prices};
  });
  return {rules, cooldown: first.cooldown, sound: first.sound};
}

export function Editor({ctx, stocks, ids, title, close, submit, busy, error}: {
  stocks: Config["stocks"]; ids: string[];
  ctx: ModuleContext; title: string; close: () => void;
  submit: (query: string, settings: Settings, resetStart: boolean) => void; busy: boolean; error: string;
}) {
  const [candidates, choose] = useState<Record<string, string>>({});
  const [importing, setImporting] = useState(false);
  const [resetStart, reset] = useState(false);
  const editing = ids.length > 0;
  const symbols = editing ? ids : Object.keys(candidates);
  const disabled = busy || importing || !symbols.length;
  const [settings, set] = useState(() => initialSettings(ids, stocks));
  const {rules} = settings;
  const usingStart = rules.some(r => r.basis === "start");
  function patch(i: number, row: Partial<Rule>) {
    set({...settings, rules: rules.map((r, index) => index === i ? {...r, ...row} : r)});
  }
  return <div className="mn-cover" onKeyDown={e => {
    if (e.key === "Escape" && !busy && !e.defaultPrevented && !(e.target as Element).closest(".mn-condition-picker")) close();
  }}>
    <form className="mn-dialog" role="dialog" aria-label={title} onSubmit={e => {
      e.preventDefault(); if (!disabled) submit(symbols.join(" "), settings, usingStart && resetStart);
    }}>
      <header><b>{title}</b><span className="mn-spacer"/><TxButton variant="quiet" type="button" disabled={busy} onClick={close} aria-label="关闭">×</TxButton></header>
      <div className="mn-fields">
        {!editing && <StockPicker ctx={ctx} existing={Object.keys(stocks)} candidates={candidates} choose={choose}
          disabled={busy || importing} setImporting={setImporting}/>}
        {ids.length > 1 && <small>以{stocks[ids[0]].name}的条件为模板，保存后替换所选股票的提醒。自定义基准价逐股填写。</small>}
        <div className="mn-line"><b>提醒条件</b><small>任一满足时触发</small><span className="mn-spacer"/>
          <TxButton variant="quiet" type="button" disabled={rules.length >= 12} onClick={() => set({...settings, rules: [...rules,
            {kind: "gain", value: 3, minutes: 5, basis: "prevClose", cooldown: settings.cooldown}]})}>＋ 添加条件</TxButton>
        </div>
        {!rules.length && <small>当前仅看行情，不发送提醒。可添加价格、涨跌幅、放量等条件。</small>}
        {rules.map((r, i) => {
          const relative = r.kind === "gain" || r.kind === "loss";
          const ref = r.basis ?? "prevClose";
          return <div key={i} className="mn-rule">
            <div className="mn-line">
              <Picker<Kind> label="条件" options={kinds} examplesByKey={examples} value={r.kind} onChange={kind => {
                const percent = kind === "gain" || kind === "loss";
                const invalid = (kind === "gain" && ref === "high") || (kind === "loss" && ref === "low");
                patch(i, {kind, basis: percent ? (invalid ? "prevClose" : ref) : undefined,
                  value: relative && percent ? r.value : kinds[kind][1] === "元" ? 0 : 3});
              }}/>
              {r.kind !== "unseal" && <><TxInput required aria-label="阈值" type="number" step="any" min="0.0001" max="10000000"
                value={r.value || ""} onChange={e => patch(i, {value: +e.target.value})}/>{kinds[r.kind][1]}</>}
              <span className="mn-spacer"/>
              <label title="同一只股票的同一条件触发后，冷却期间不再重复提醒。其他条件独立计时。">冷却
                <TxSelect aria-label="冷却时间" value={r.cooldown} onChange={e => patch(i, {cooldown: +e.target.value})}>
                  {[0,1,3,5,10,30,60].map(n => <option key={n} value={n}>{n ? n + " 分钟" : "不冷却"}</option>)}
                </TxSelect>
              </label>
              <TxButton variant="quiet" type="button" aria-label="删除条件" onClick={() => set({...settings, rules: rules.filter((_,j) => j !== i)})}>×</TxButton>
            </div>
            {relative && <div className="mn-line mn-basis">比较基准
              <Picker<Basis> label="比较基准" options={bases} value={ref} onChange={basis => patch(i, {
                basis, kind: basis === "high" ? "loss" : basis === "low" ? "gain" : r.kind,
              })}/>
              {ref === "minutes" && <TxSelect aria-label="时间窗口" value={r.minutes} onChange={e => patch(i, {minutes: +e.target.value})}>
                {[1,3,5,10,15,30].map(n => <option key={n} value={n}>{n} 分钟前</option>)}</TxSelect>}
            </div>}
            <small>{relative ? bases[ref][1] : kinds[r.kind][2]}</small>
            {relative && ref === "custom" && <div className="mn-prices">
              {!symbols.length && <small>先选股票，再填写每只股票的基准价。</small>}
              {symbols.map(s => <label key={s}>{candidates[s] ?? stocks[s]?.name} <small>{s}</small><span className="mn-spacer"/>
                <TxInput required aria-label={s + " 基准价"} type="number" min="0.0001" step="any" max="10000000"
                  value={r.prices?.[s] || ""} placeholder="基准价"
                  onChange={e => patch(i, {prices: {...r.prices, [s]: +e.target.value}})}/>元</label>)}
            </div>}
          </div>;
        })}
        {usingStart && (editing ? <>
          <div className="mn-prices">{ids.map(s => <div className="mn-line" key={s}>
            <b>{stocks[s]?.name}</b><small>启动价</small>
            <span className="mn-spacer"/>{!resetStart && stocks[s]?.startTime ?
              <>{stocks[s].startPrice} 元 <small>{stamp(stocks[s].startTime!)}</small></> : "等待下一份有效报价"}
          </div>)}</div>
          <label><TxInput type="checkbox" checked={resetStart} onChange={e => reset(e.target.checked)}/>
            保存时重新锁定所选股票的启动价</label>
        </> : <small>开启后按每只股票的首份有效报价锁定。休市时使用最近报价，可在个股提醒中重设。</small>)}
        {!!rules.length && <>
          <label><TxInput type="checkbox" checked={settings.sound} onChange={e => set({...settings, sound: e.target.checked})}/> 系统通知声音</label>
          <small>启动后从下一次满足条件开始提醒。图表周期不会改变提醒的比较基准或时间窗口。</small>
        </>}
      </div>
      <footer>{error && <em role="alert">{error}</em>}<span className="mn-spacer"/>
        <TxButton variant="quiet" type="button" disabled={busy} onClick={close}>取消</TxButton>
        <TxButton variant="quiet" type="submit" className="primary" disabled={disabled}>{editing ? "保存设置" : "添加并开启" + (symbols.length ? " · " + symbols.length + " 只" : "")}</TxButton>
      </footer>
    </form>
  </div>;
}
