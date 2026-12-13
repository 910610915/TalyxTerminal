export const styles = `
.mn { position:relative; height:100%; display:flex; flex-direction:column; background:var(--tx-panel); color:var(--tx-text); font-size:13px; font-variant-numeric:tabular-nums; container-type:inline-size; }
.mn * { box-sizing:border-box; min-width:0 }
.mn button,.mn select,.mn textarea,.mn input { font:inherit; color:inherit; border:1px solid var(--tx-line-2); border-radius:6px; background:var(--tx-field-fill); padding:5px 9px; accent-color:var(--tx-ember) }
.mn input[type=checkbox] { flex:none; margin:0 }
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
.mn aside,.mn-pane,.mn-log,.mn-dialog { display:flex; flex-direction:column; min-height:0 }
.mn aside { width:clamp(260px,22%,340px); border-right:1px solid var(--tx-line-2) }
.mn-tools { padding:7px 12px; min-height:38px; border-bottom:1px solid var(--tx-line); gap:6px }
.mn-tools button { padding:3px 6px; font-size:12px }
.mn-list { min-height:0; flex:1; overflow:auto }
.mn-stock { display:flex; gap:10px; align-items:center; padding:0 10px 0 13px; border-bottom:1px solid var(--tx-line) }
.mn-stock[data-active=true] { background:var(--tx-ember-select); box-shadow:inset 2px 0 var(--tx-ember) }
.mn-stock button,.mn-log .mn-list button,.mn-tabs button { border:none; border-radius:0; color:var(--tx-text-2); padding:5px }
.mn-stock .mn-open { justify-content:space-between; text-align:left; flex:1; padding:10px 0; color:inherit }
.mn-open span:last-child { text-align:right }
.mn-open small { display:block; font-size:11px }
.mn-open span:last-child small { color:inherit }
.mn-hint { display:block; padding:12px 14px; border-top:1px solid var(--tx-line) }
.mn-pane { flex:1; position:relative; overflow:hidden; background:var(--tx-panel); container:sheet / inline-size }
.mn-tabs { display:flex; position:relative; overflow:auto; flex:none; scrollbar-width:thin; border-bottom:1px solid var(--tx-line-2) }
.mn-tabs button { padding:8px 13px; cursor:grab; border-right:1px solid var(--tx-line) }
.mn-tabs button[aria-selected=true] { color:var(--tx-text); background:var(--tx-hover); box-shadow:inset 0 -2px var(--tx-ember) }
.mn-strip { padding:8px 12px; gap:8px; flex:none; white-space:nowrap; flex-wrap:nowrap; overflow-x:auto; scrollbar-width:thin }
.mn-strip > * { flex-shrink:0 }
.mn-strip button { padding:3px 7px; font-size:12px }
@container sheet (max-width: 750px) { .mn-range { display:none } }
@container sheet (max-width: 570px) { .mn-code { display:none } }
@container sheet (max-width: 475px) { .mn-asof { display:none } }
@container sheet (max-width: 350px) {
  .mn-name { display:none }
  .mn-strip { gap:4px; padding:5px; font-size:11px }
  .mn-strip button { padding:3px; font-size:11px }
}
.mn-periods { display:flex; padding:0 6px; overflow-x:auto; scrollbar-width:thin; flex:none; border-bottom:1px solid var(--tx-line) }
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
.mn-explain { padding:4px 14px 6px; line-height:1.65; white-space:normal; overflow-wrap:anywhere; color:var(--tx-text-2); border-bottom:1px solid var(--tx-line) }
.mn-explain summary { cursor:pointer }
.mn-explain summary:hover,.mn-explain a { color:var(--tx-text) }
.mn-explain .mn-clue { margin:6px 0; border-left:2px solid var(--tx-line-2); padding-left:10px }
.mn-log:has(.mn-explain[open]) { height:min(43%,360px) }
.mn-log { border-top:1px solid var(--tx-line-2); height:clamp(88px,19%,200px) }
.mn-log .mn-list button { padding:7px 14px; gap:16px; width:100%; justify-content:start; border-bottom:1px solid var(--tx-line); color:inherit; overflow:auto }
.mn-cover { position:absolute; inset:0; background:rgba(0,0,0,.56); display:grid; place-items:center; z-index:10; padding:12px; grid-template-rows:minmax(0,1fr) }
.mn-dialog { background:var(--tx-card); width:min(540px,100%); max-height:100%; border-radius:14px; overflow:hidden; border:1px solid var(--tx-line-3); box-shadow:0 16px 50px #0008 }
.mn-fields { padding:16px; display:flex; flex-direction:column; gap:12px; overflow:auto }
.mn-fields > * { flex:none }
.mn-picker { display:grid; gap:9px; padding-bottom:15px; border-bottom:1px solid var(--tx-line-2) }
.mn-search { display:flex; align-items:center; gap:8px; padding:0 10px; color:var(--tx-text-2); background:var(--tx-field-fill); border:1px solid var(--tx-line-2); border-radius:7px }
.mn-search:focus-within { border-color:var(--tx-ember-line); box-shadow:0 0 0 2px var(--tx-ember-select) }
.mn .mn-search input { flex:1; border:0; color:var(--tx-text); background:transparent; padding:10px 0 }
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
.mn-condition-options { flex:0 0 122px; overflow-y:auto; scrollbar-width:thin; padding-right:4px }
.mn-condition-options button { display:flex; justify-content:space-between; align-items:center; width:100%; padding:0 9px; height:30px; color:var(--tx-text); font:inherit; border:0; border-radius:5px; background:transparent; cursor:pointer }
.mn-condition-options button[data-preview=true] { background:var(--tx-hover) }
.mn-condition-options button[aria-pressed=true] { color:var(--tx-ember-text) }
.mn-condition-options button:focus-visible { outline-offset:-2px }
.mn-condition-options svg { width:14px; height:14px }
.mn-condition-help { flex:1; min-width:0; border-left:1px solid var(--tx-line-2); padding:9px 12px; line-height:1.6; overflow:auto }
.mn-condition-help b { display:block; margin-bottom:6px; color:var(--tx-ember-text) }
.mn-condition-help small { display:block; margin-top:10px; color:var(--tx-text-2); font-size:12px }
.mn footer { border-top:1px solid var(--tx-line-2) }
@container (max-width: 640px) {
  .mn aside { width:45%; min-width:155px }
  .mn-stock { padding:0 5px; gap:5px }
  .mn-stock button:last-child,.mn-log .mn-tools small:last-child,.mn-hint:not(.mn-log *) { display:none }
}
`;
