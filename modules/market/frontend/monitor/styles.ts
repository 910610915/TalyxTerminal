export const styles = `
.mn { position:relative; height:100%; display:flex; flex-direction:column; background:var(--tx-panel); color:var(--tx-text); font-size:13px; font-variant-numeric:tabular-nums; container-type:inline-size; }
.mn * { box-sizing:border-box; min-width:0 }
.mn button,.mn select,.mn textarea,.mn input { font:inherit; color:inherit; border:1px solid var(--tx-line-2); border-radius:6px; background-color:var(--tx-field-fill); padding:5px 9px; accent-color:var(--tx-ember) }
/* SDK fields fill forms by default. Keep toolbar and inline editor controls intrinsic. */
.mn select { width:auto; max-width:100%; padding:0 var(--tx-space-6) 0 var(--tx-space-2) }
.mn input[type=checkbox] { flex:none; width:14px; height:14px; margin:0; padding:0 }
.mn label { white-space:nowrap }
.mn button,.mn select,.mn label,.mn input[type=checkbox] { cursor:pointer }
.mn select option { background:var(--tx-raised) }
.mn button { display:inline-flex; align-items:center; justify-content:center; gap:5px; background:transparent; white-space:nowrap; flex:none }
.mn button:hover,.mn button[aria-pressed=true] { background:var(--tx-hover) }
.mn button:disabled { opacity:.5; cursor:default }
.mn button.primary,.mn .mn-target { background:var(--tx-ember-wash); color:var(--tx-ember-text); border:1px solid var(--tx-ember-line) }
.mn button.primary:hover { background:var(--tx-ember-30) }
.mn button:focus-visible,.mn input:focus-visible,.mn textarea:focus-visible,.mn select:focus-visible { outline:1px solid var(--tx-ember) }
.mn b { font-weight:600 }
.mn small { color:var(--tx-text-2); font-size:12px; line-height:1.5 }
.mn em { color:var(--tx-watch); font-style:normal }
.mn svg { width:15px; height:15px; flex:none }
.mn header,.mn footer,.mn-tools,.mn-strip,.mn-line,.mn label { display:flex; align-items:center; gap:9px; flex-wrap:wrap }
.mn header,.mn footer,.mn-warning { flex:none; padding:10px 14px; border-bottom:1px solid var(--tx-line-2) }
.mn > header { justify-content:space-between }
.mn > header .mn-line { column-gap:8px; row-gap:6px }
.mn > header small { white-space:nowrap }
.mn header b { font-size:15px }
.mn-spacer { flex:1 }
.mn .mn-mode[aria-pressed=true] { color:var(--tx-ember-text); border-color:var(--tx-ember-line); background:var(--tx-ember-wash) }
.tx-popover.mn-sync { width:min(306px,92vw); display:grid; gap:9px; padding:14px; max-height:min(450px,var(--radix-popover-content-available-height,90vh)); overflow:auto }
.mn-sync > div { border-top:1px solid var(--tx-line); padding-top:8px }
.mn-sync small { display:block; color:var(--tx-text-2); font-size:12px; line-height:1.45; margin-top:3px }
.mn-charts { flex-direction:column }
.mn-charts > .mn-tabs button { cursor:pointer }
.mn-pane[data-focused=false] .mn-tabs button[aria-selected=true] { box-shadow:inset 0 -2px var(--tx-line-3) }
.mn-main,.mn-stage,.mn-split { display:flex; min-height:0; flex:1; overflow:hidden }
.mn aside,.mn-pane,.mn-dialog { display:flex; flex-direction:column; min-height:0 }
.mn-main > aside { width:220px; flex:none; border-right:1px solid var(--tx-line-2) }
.mn-tools { padding:7px 8px; min-height:38px; border-bottom:1px solid var(--tx-line); gap:4px }
.mn-tools label { gap:7px; flex-wrap:nowrap }
.mn-tools button { padding:3px 5px; font-size:12px }
.mn-list { min-height:0; flex:1; overflow:auto }
.mn-stock { display:flex; gap:7px; align-items:center; padding:0 6px 0 8px; border-bottom:1px solid var(--tx-line) }
.mn-stock[data-active=true] { background:var(--tx-ember-select); box-shadow:inset 2px 0 var(--tx-ember) }
.mn-stock button,.mn-tabs button { border:none; border-radius:0; color:var(--tx-text-2); padding:5px }
.mn-stock > button:last-child { gap:3px; padding-inline:3px }
.mn-stock .mn-open { display:grid; grid-template-columns:minmax(0,1fr) max-content; text-align:left; flex:1; height:auto; line-height:1.35; padding:9px 0; color:inherit }
.mn-open span:first-child { white-space:normal; overflow-wrap:anywhere }
.mn-open span:first-child b { display:block; text-wrap:balance }
.mn-open span:last-child { text-align:right; flex:none }
.mn-open small { display:block; margin-top:2px; font-size:11px }
.mn-open span:last-child small { color:inherit }
.mn-hint { display:block; padding:9px 10px; line-height:1.5; text-wrap:balance; border-top:1px solid var(--tx-line) }
.mn-pane { flex:1; position:relative; overflow:hidden; background:var(--tx-panel); container:sheet / inline-size }
.mn-tabs { display:flex; position:relative; overflow:auto; flex:none;  border-bottom:1px solid var(--tx-line-2) }
.mn-tabs button { padding:8px 13px; cursor:grab; border-right:1px solid var(--tx-line) }
.mn-tabs button[aria-selected=true] { color:var(--tx-text); background:var(--tx-hover); box-shadow:inset 0 -2px var(--tx-ember) }
.mn-strip { padding:8px 12px; gap:8px; flex:none; white-space:nowrap; flex-wrap:nowrap; overflow-x:auto; }
.mn-strip > * { flex-shrink:0 }
.mn-strip button { padding:3px 7px; font-size:12px }
@container sheet (max-width: 750px) { .mn-range { display:none } }
@container sheet (max-width: 570px) { .mn-code { display:none } }
@container sheet (max-width: 475px) { .mn-asof { display:none } }
@container sheet (max-width: 350px) {
  .mn-name { max-width:78px; white-space:normal; overflow-wrap:anywhere }
  .mn-strip { gap:4px; padding:5px; font-size:11px }
  .mn-strip button { padding:3px; font-size:11px }
}
.mn-periods { display:flex; padding:0 6px; overflow-x:auto;  flex:none; border-bottom:1px solid var(--tx-line) }
.mn .mn-periods button { border:none; border-radius:0; color:var(--tx-text-2); gap:2px; font-size:12px; padding:5px 10px 7px }
.mn .mn-periods button[aria-pressed=true] { color:var(--tx-ember-text); box-shadow:inset 0 -2px var(--tx-ember); background:var(--tx-ember-wash) }
.mn .mn-periods .mn-latest { margin-left:auto; padding-inline:6px }
.mn-guide { position:absolute; top:0; bottom:0; z-index:3; border-left:1px dashed var(--tx-text-2); pointer-events:none }
@container sheet (max-width: 470px) { .mn .mn-periods button { padding-inline:5px } .mn-periods button span { display:none } .mn-periods button:has(span)::after { content:"分" } }
@container sheet (max-width: 370px) { .mn .mn-periods button { padding:4px; font-size:11px } }
.mn-plot { position:relative; flex:1; min-height:0; overflow:hidden }
.mn-ohlc { position:absolute; left:10px; top:4px; background:var(--tx-panel); color:var(--tx-text-2); font-size:11px; z-index:4; pointer-events:none }
.mn-split.y { flex-direction:column }
.mn-split > :first-child { flex:0 0 calc((100% - 5px) * var(--ratio)) }
.mn-grip { flex:none; background:var(--tx-line); touch-action:none }
.mn-split.x > .mn-grip { width:5px; cursor:col-resize }
.mn-split.y > .mn-grip { height:5px; cursor:row-resize }
.mn-grip:hover,.mn-grip:active { background:var(--tx-ember-line) }
.mn .mn-target { position:absolute; inset:0; pointer-events:none; z-index:6; display:grid; place-items:center; font-weight:600 }
.mn-target.left { right:50% }.mn-target.right { left:50% }.mn-target.top { bottom:50% }.mn-target.bottom { top:50% }
.mn-center { display:flex; flex-direction:column; align-items:center; justify-content:center; flex:1; gap:14px; text-align:center; padding:12px; color:var(--tx-text-2) }
.mn-center b { font-size:17px; color:var(--tx-text) }
.mn-center svg { width:28px; height:28px; color:var(--tx-ember-text) }
.mn > .tx-split { flex:1; min-height:0; position:relative }
.mn .tx-split-divider { z-index:3; background:var(--tx-line-2) }
.mn .tx-split-divider:hover { background:var(--tx-ember) }
.mn .tx-inspector-head { padding:12px 16px; display:block }
.mn .tx-inspector-foot { display:block; padding:0 }
.mn-history-head { display:grid; gap:10px }
.mn-history-line { display:flex; align-items:center; gap:9px }
.mn-history-line small,.mn-history-line strong,.mn-level { flex:none; white-space:nowrap }
.mn-history-head b { font-size:15px }
.mn .mn-history-head .tx-seg { justify-self:start }
.mn .mn-history-head .tx-seg button { border:0; border-radius:24px; padding:2px 13px; font-size:12px; height:24px; color:var(--tx-text-2) }
.mn .mn-history-head .tx-seg button[aria-pressed=true] { color:var(--tx-text); background:var(--tx-chosen) }
.mn .mn-history-head .mn-history-line button { border:none; font-size:18px; color:var(--tx-text-2) }
.mn-event { border-bottom:1px solid var(--tx-line); padding:0 16px; overflow-wrap:anywhere }
.mn-event[data-active=true] { box-shadow:inset 2px 0 var(--tx-ember); background:var(--tx-ember-wash) }
.mn-event:hover:not([data-active=true]) { background:var(--tx-hover) }
.mn .mn-event .mn-summary { display:grid; width:100%; gap:8px; text-align:left; border:0; padding:12px 0; justify-content:stretch; height:auto; line-height:19px; white-space:normal; background:transparent }
.mn-summary b,.mn-summary strong { font-size:14px }
.mn-level { background:var(--tx-chosen); font-size:11px; color:var(--tx-text-2); padding:0 6px; border-radius:4px }
.mn-level[data-important=true] { background:var(--tx-ember-line); color:var(--tx-ember-text) }
.mn-detail { line-height:1.72; border-top:1px solid var(--tx-line-2); padding:10px 0 12px; display:grid; gap:6px; color:var(--tx-text-2) }
.mn-detail b,.mn-detail a { color:var(--tx-text) }
.mn-evidence { display:grid; gap:9px; font-size:12px; line-height:1.6 }
.mn-evidence .mn-history-line b { font-size:13px }
.mn-evidence .mn-moves { display:grid; grid-template-columns:repeat(3,1fr); background:var(--tx-panel); padding:9px 0; border-radius:7px; border:1px solid var(--tx-line) }
.mn-moves span { display:grid; text-align:center; line-height:1.5 }
.mn-moves span + span { border-left:1px solid var(--tx-line) }
.mn-moves strong { font-size:14px; font-weight:600 }
.mn-reason { color:var(--tx-text); font-size:13px }
.mn-evidence dl { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:5px 9px; padding:9px 0; margin:0; border-block:1px solid var(--tx-line) }
.mn-evidence dd { text-align:right; margin:0; color:var(--tx-text); font-weight:500 }
.mn-evidence small,.mn-context { font-size:12px; line-height:1.6 }
.mn-detail .mn-evidence button { justify-self:start; border:1px solid var(--tx-ember-line); background:var(--tx-ember-wash) }
.mn-context { border-top:1px solid var(--tx-line); padding-top:9px; margin-top:3px }
.mn-detail .mn-clue { margin:6px 0; border-left:2px solid var(--tx-line-2); padding-left:10px }
.mn .mn-detail button { color:var(--tx-ember-text); font-size:12px; padding:2px 7px; height:26px }
.mn-history-foot { padding:12px 16px; font-size:12px; color:var(--tx-text-2) }
@container(max-width:760px) {
  .mn .tx-split-side { position:absolute; inset:0 0 0 auto; z-index:9; width:min(100%,350px)!important; box-shadow:-8px 0 24px var(--tx-black-25) }
  .mn .tx-split-divider { display:none }
  .mn .mn-history-head .tx-seg button { padding-inline:8px }
  .mn-event { padding-inline:9px }
}
.mn-cover { position:absolute; inset:0; background:var(--tx-black-50); display:grid; place-items:center; z-index:10; padding:12px; grid-template-rows:minmax(0,1fr) }
.mn-dialog { background:var(--tx-card); width:min(540px,100%); max-height:100%; border-radius:14px; overflow:hidden; border:1px solid var(--tx-line-3); box-shadow:0 16px 50px var(--tx-black-50) }
.mn-fields { padding:16px; display:flex; flex-direction:column; gap:12px; overflow:auto }
.mn-fields > * { flex:none }
.mn .mn-push { width:min(494px,100%) }
.mn-push .mn-fields { gap:13px }
.mn .mn-push .mn-recipient { display:grid; grid-template-columns:auto minmax(0,1fr) auto auto; white-space:normal; overflow-wrap:anywhere }
.mn-push .mn-recipient [data-status=failed],.mn-push .mn-recipient [data-status=unknown] { color:var(--tx-ember-text) }
.mn .mn-push footer { border-top:1px solid var(--tx-line-2); border-bottom:0 }
.mn .mn-push footer em { flex:1 1 auto }
.mn-picker { display:grid; gap:9px; padding-bottom:15px; border-bottom:1px solid var(--tx-line-2) }
.mn-search { display:flex; align-items:center; gap:8px; padding:0 10px; color:var(--tx-text-2); background:var(--tx-field-fill); border:1px solid var(--tx-line-2); border-radius:7px }
.mn-search:focus-within { border-color:var(--tx-ember-line); box-shadow:0 0 0 2px var(--tx-ember-select) }
.mn .mn-search input { flex:1; height:auto; border:0; color:var(--tx-text); background:transparent; padding:10px 0 }
/* The whole search field, including its icons, carries the focus ring. */
.mn .mn-search input:focus-visible { outline:none !important }
.mn .mn-search button,.mn .mn-count button,.mn .mn-chips button { border:0; padding:3px; color:var(--tx-text-2); font-size:12px }
.mn-match { display:grid; max-height:170px; overflow:auto; margin-top:-4px; background:var(--tx-panel); border:1px solid var(--tx-line-2); border-radius:7px }
.mn .mn-match button { justify-content:start; gap:12px; border:0; border-radius:0; padding:9px 12px }
.mn-match button[data-current=true]:enabled { background:var(--tx-ember-select) }
.mn-match button[data-current=true]:enabled small:last-child { color:var(--tx-ember-text) }
.mn-count { margin-top:5px; min-height:22px }
.mn-chips { display:flex; gap:6px; flex-wrap:wrap; max-height:116px; overflow:auto }
.mn-chips > span { display:inline-flex; align-items:center; gap:6px; padding:3px 4px 3px 9px; border-radius:6px; border:1px solid var(--tx-line-2); background:var(--tx-raised) }
.mn-chips svg { width:12px; height:12px }
.mn-chips > small { padding:10px; width:100%; border:1px dashed var(--tx-line-2); border-radius:6px; text-align:center }
.mn .mn-chips button:hover { color:var(--tx-ember-text) }
.mn-picker em { font-size:12px; overflow-wrap:anywhere }
.mn-rule { border-top:1px solid var(--tx-line); padding-top:12px }
.mn-rule small { display:block; margin-top:6px }
.mn-rule input { width:90px }
.mn-basis { margin-top:9px }
.mn-prices { display:grid; gap:8px; max-height:160px; overflow:auto; margin-top:8px; padding:10px; border:1px solid var(--tx-line-2); border-radius:8px }
.mn-prices small { margin:0 }
.mn .mn-condition-trigger { min-width:96px; justify-content:space-between; background:var(--tx-field-fill) }
.mn .mn-condition-trigger[aria-expanded=true] { border-color:var(--tx-ember-line) }
.tx-popover.mn-condition-picker { display:flex; padding:4px; width:min(336px,92vw); max-height:min(390px,var(--radix-popover-content-available-height,90vh)); overflow:hidden }
.mn-condition-options { flex:0 0 122px; overflow-y:auto;  padding-right:4px }
.mn-condition-options button { display:flex; justify-content:space-between; align-items:center; width:100%; padding:0 9px; height:30px; color:var(--tx-text); font:inherit; border:0; border-radius:5px; background:transparent; cursor:pointer }
.mn-condition-options button[data-preview=true] { background:var(--tx-hover) }
.mn-condition-options button[aria-pressed=true] { color:var(--tx-ember-text) }
.mn-condition-options button:focus-visible { outline-offset:-2px }
.mn-condition-options svg { width:14px; height:14px }
.mn-condition-help { flex:1; min-width:0; border-left:1px solid var(--tx-line-2); padding:9px 12px; line-height:1.6; overflow:auto }
.mn-condition-help b { display:block; margin-bottom:6px; color:var(--tx-ember-text) }
.mn-condition-help small { display:block; margin-top:10px; color:var(--tx-text-2); font-size:12px }
.mn footer { border-top:1px solid var(--tx-line-2) }
@container (max-width: 1080px) {
  .mn > header { gap:6px; padding:7px 10px }
  .mn > header .mn-line { column-gap:6px }
}
@container (max-width: 640px) {
  .mn-main > aside { width:min(210px,55%); min-width:155px }
  .mn-stock { padding:0 5px; gap:5px }
  .mn-main > aside > .mn-hint { display:none }
}
.tx-popover.mn-sketch{width:min(268px,90vw);padding:12px;display:grid;gap:10px;max-height:min(380px,80vh);overflow:auto}
.mn-sketch>div{display:flex;gap:5px;flex-wrap:wrap;border-top:1px solid var(--tx-line);padding-top:8px}
.mn-sketch small{color:var(--tx-text-2)}
.mn-plot:focus{outline:none}
.mn .mn-periods .mn-draw{order:-1;flex:none;display:flex}
`;
