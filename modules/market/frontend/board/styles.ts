/* Layout of the Market board and the look of its own parts (charts, map, detail, rows of text). Values come from the
   --tx-* tokens; sizes that are layout (column widths, chart heights) are written out. The component library's parts
   keep their look; where the approved prototype sets something on one, it is its layout, or a part of the board's own
   inside it. */
export const boardStyles = `
.mkb { display: flex; flex-direction: column; height: 100%; min-height: 0; min-width: 0; overflow: hidden; position: relative; background: var(--tx-panel); outline: none; container-type: inline-size; container-name: mkb; }
.mkb h2, .mkb h3 { margin: 0; }
.mkb-num { font-family: var(--tx-font-mono); font-variant-numeric: tabular-nums; letter-spacing: var(--tx-tracking-tight); }
.mkb-blank { flex: 1; }

/* ── Top row: the four areas, search, the way to the data panel ── */
.mkb-top { flex: none; display: flex; align-items: stretch; height: var(--tx-tabs-height); padding: 0 var(--tx-space-2) 0 var(--tx-space-1); }
.mkb-areas { flex: 1; min-width: 0; display: flex; }
.mkb-areas > div { flex: 1; min-width: 0; }
.mkb-areas .tx-tabs { height: 100%; }
.mkb-areas [role="tab"] { height: 100%; }
.mkb-top-end { display: flex; align-items: center; gap: var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); margin-right: calc(-1 * var(--tx-space-2)); padding-right: var(--tx-space-2); }
.mkb-find { position: relative; width: 232px; display: flex; align-items: center; }
.mkb[data-narrow] .mkb-find { width: 168px; }
.mkb-find .tx-search { flex: 1; }
.mkb-find .tx-input { height: var(--tx-button-sm); width: 100%; }
.mkb-find .tx-kbd { position: absolute; right: var(--tx-space-1-half); }
.mkb-data[data-fix] .tx-icon { color: var(--tx-ember-text); }
.mkb-data[data-fix] > span { color: var(--tx-ember-text); }
.mkb-mark { width: 6px; height: 6px; border-radius: 50%; background: var(--tx-ember); margin-left: var(--tx-space-1); }

/* Search answers under the search box. */
.mkb-found { position: absolute; top: calc(100% + 6px); right: 0; width: 460px; max-width: calc(100cqi - 16px); }
.mkb-found .tx-menu-item { gap: var(--tx-space-3); }
.mkb-found .tx-menu-text { display: flex; flex-direction: row; align-items: baseline; }
.mkb-found .tx-menu-text b { font-weight: var(--tx-weight-medium); }
.mkb-found .tx-menu-text .mkb-num { margin-left: var(--tx-space-2); color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-found .w { margin-left: auto; color: var(--tx-text-3); font-size: var(--tx-size-xs); white-space: nowrap; }
.mkb-found .acts { display: flex; gap: 2px; margin: -4px -4px -4px 0; }

/* ── Second row inside an area ── */
.mkb-sub { flex: none; display: flex; align-items: center; gap: var(--tx-space-3); height: 44px; padding: 0 var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-sub .mkb-end .tx-btn { flex-shrink: 0; white-space: nowrap; }
.mkb-sub .mkb-end .tx-input { width: 184px; height: var(--tx-button-sm); }
.mkb-sym-pick { position: relative; flex: 1 1 auto; min-width: 0; }
.mkb-sub .mkb-sym-pick { flex: none; width: 184px; }
.mkb-sym-pick .tx-input { width: 100%; height: var(--tx-button-sm); }
.mkb-sym-menu { position: absolute; top: calc(100% + 4px); left: 0; width: 320px; max-width: calc(100cqi - 16px); max-height: 260px; overflow-y: auto; z-index: 25; }
.mkb-sym-menu[data-align="right"] { left: auto; right: 0; }
.mkb-sym-menu .tx-menu-text { display: flex; flex-direction: row; align-items: baseline; gap: var(--tx-space-1-half); min-width: 0; }
.mkb-sym-menu .tx-menu-text b { font-weight: var(--tx-weight-medium); flex: none; }
.mkb-sym-menu .tx-menu-text .mkb-num { color: var(--tx-text-3); font-size: var(--tx-size-xs); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
.mkb-sym-menu .w { margin-left: auto; color: var(--tx-text-3); font-size: var(--tx-size-xs); white-space: nowrap; flex: none; }
.mkb-sym-empty { padding: var(--tx-space-2) var(--tx-space-3); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.mkb-vsep { width: var(--tx-hairline); height: 16px; background: var(--tx-line-2); flex: none; }
.mkb .tx-menu { max-height: min(420px, 65vh); overflow-y: auto; }

/* A region's head: a title, sometimes a choice, a way on. */
.mkb-h { flex: none; display: flex; align-items: center; gap: var(--tx-space-2-half); height: 40px; padding: 0 var(--tx-space-2) 0 var(--tx-pad); }
.mkb-h h3 { font-size: var(--tx-size); font-weight: var(--tx-weight-strong); white-space: nowrap; }
.mkb-end { margin-left: auto; display: flex; align-items: center; gap: var(--tx-space-2); }
.mkb-h .mkb-end { flex-shrink: 0; }
.mkb-h > .tx-seg { margin-left: calc(-1 * var(--tx-space-1)); }
.mkb-h .tx-btn + .tx-seg { margin-left: 0; }
.mkb-h .mkb-end .tx-seg { margin-left: 0; max-width: none; }
.mkb-h .mkb-end .tx-seg button { flex: none; overflow: visible; text-overflow: clip; }

/* An instrument in a row: what the user reads first, then the code (codes stay unclipped so 5-digit HK codes never truncate). */
.mkb-inst { display: flex; align-items: baseline; gap: var(--tx-space-2); min-width: 0; overflow: hidden; }
.mkb-inst b { font-weight: var(--tx-weight); white-space: nowrap; flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.mkb-inst span { color: var(--tx-text-3); font-size: var(--tx-size-xs); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; flex: 0 1 auto; }
.mkb-inst span.mkb-inst-code { flex: none; overflow: visible; text-overflow: clip; }
.mkb-inst[data-sym] b { font-family: var(--tx-font-mono); letter-spacing: var(--tx-tracking-tight); flex: none; overflow: visible; text-overflow: clip; }

/* ══ The quote table ══ */
.mkb-qt { table-layout: fixed; font-size: var(--tx-size); }
.mkb-qt[data-fixed] { width: auto; }
.mkb-qt[data-sticky] { border-collapse: separate; border-spacing: 0; }
.mkb-qt[data-sticky] thead th { position: sticky; top: 0; z-index: 2; background: var(--tx-panel); background-clip: padding-box; border-bottom: var(--tx-hairline) solid var(--tx-line); box-shadow: 0 -1px 0 var(--tx-panel); }
.mkb-qt th { height: 26px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-qt td { height: 26px; border-bottom-color: transparent; overflow: hidden; }
.mkb-qt th:first-child, .mkb-qt td:first-child { padding-left: var(--tx-pad); }
.mkb-qt th:last-child, .mkb-qt td:last-child { padding-right: var(--tx-space-4); }
.mkb-qt th.spark, .mkb-qt td.spark { padding: 0 var(--tx-space-2); }
.mkb-qt td.spark svg { display: block; overflow: hidden; }
.mkb-qt td.last { color: var(--tx-text); }
.mkb-qt td.q { color: var(--tx-text-2); }
.mkb-qt td.q3 { color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-qt td.state { color: var(--tx-text-3); font-family: var(--tx-font); letter-spacing: var(--tx-tracking); }
.mkb-qt tr.sec td { height: 30px; padding-top: var(--tx-space-2); color: var(--tx-text-3); font-size: var(--tx-size-xs); cursor: pointer; border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-qt tbody tr.sec:not(:first-child) td { border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-qt tbody tr.sec:hover { background: none; }
.mkb-qt tr.sec:hover td { color: var(--tx-text-2); }
.mkb-qt tr.sec .chev { display: inline-block; vertical-align: -1.5px; margin-right: var(--tx-space-1-half); transform: rotate(90deg); }
.mkb-qt tr.sec .chev .tx-icon { width: 11px; height: 11px; }
.mkb-qt tr.sec[data-closed] .chev { transform: none; }
.mkb-qt tr.sec .n { font-family: var(--tx-font-mono); margin-left: var(--tx-space-1-half); color: var(--tx-text-4); }
.mkb-qt tr.row[data-off] td { color: var(--tx-text-3); }
.mkb-qt tr.row[data-off] .mkb-inst b { color: var(--tx-text-2); }
.mkb-qt td .lim { display: inline-block; margin-right: -5px; padding: 1px 5px; border-radius: var(--tx-radius-xs); }
.mkb-qt td.mkb-up .lim { background: color-mix(in srgb, var(--tx-up) 16%, var(--tx-clear)); }
.mkb-qt td.mkb-down .lim { background: color-mix(in srgb, var(--tx-down) 16%, var(--tx-clear)); }
.mkb-qt .mkb-inst span { font-size: var(--tx-size-xs); }

/* ══ Watchlists ══ */
.mkb-w { flex: 1; min-height: 0; display: flex; position: relative; }
.mkb-w-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.mkb-w-body { flex: 1; min-height: 0; display: flex; flex-direction: column; position: relative; overflow: hidden; }
.mkb-w-bar { flex: none; display: flex; align-items: center; gap: var(--tx-space-3); height: 46px; padding: 0 var(--tx-space-2-half) 0 var(--tx-pad); }
.mkb-w[data-narrow] .mkb-w-bar { gap: var(--tx-space-2); flex-wrap: wrap; height: auto; min-height: 46px; padding-top: var(--tx-space-1); padding-bottom: var(--tx-space-1); }
.mkb-w-bar .mkb-end { gap: var(--tx-space-1-half); flex: 0 1 auto; min-width: 0; }
.mkb-w-bar .mkb-end .tx-btn { flex-shrink: 0; white-space: nowrap; }
.mkb-w-add { position: relative; width: 184px; flex: none; }
.mkb-w[data-narrow] .mkb-w-add { width: 140px; }
.mkb-w-add .tx-input { width: 100%; height: var(--tx-button-sm); }
.mkb-w-suggest { position: absolute; top: calc(100% + 4px); right: 0; width: 320px; max-width: calc(100cqi - 16px); max-height: 280px; overflow-y: auto; z-index: 20; }
.mkb-w-suggest .tx-menu-text { display: flex; flex-direction: row; align-items: baseline; gap: var(--tx-space-1-half); }
.mkb-w-suggest .tx-menu-text b { font-weight: var(--tx-weight-medium); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-w-suggest .tx-menu-text .mkb-num { color: var(--tx-text-3); font-size: var(--tx-size-xs); flex: none; }
.mkb-w-suggest .w { margin-left: auto; color: var(--tx-text-3); font-size: var(--tx-size-xs); white-space: nowrap; flex: none; }
.mkb-w-title.tx-btn { width: auto; flex: none; height: var(--tx-button); min-height: 0; margin-left: calc(-1 * var(--tx-space-2)); padding: 0 var(--tx-space-2); gap: var(--tx-space-1-half); }
.mkb-w-name { font-size: var(--tx-size-lg); font-weight: var(--tx-weight-strong); letter-spacing: var(--tx-tracking-tight); }
.mkb-w-n { font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); color: var(--tx-text-3); letter-spacing: var(--tx-tracking-tight); margin-left: 2px; }
.mkb-w-title .tx-icon { width: var(--tx-icon-sm); height: var(--tx-icon-sm); color: var(--tx-text-3); flex: none; }
.mkb-sc-side > .mkb-pg-bar { gap: var(--tx-space-2); }
.mkb-sc-side > .mkb-pg-bar > .mkb-w-title.tx-btn { flex: 0 1 auto; min-width: 0; }
.mkb-sc-side > .mkb-pg-bar > .mkb-w-title .mkb-w-name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-sc-side > .mkb-pg-bar > .mkb-sc-community { flex: none; white-space: nowrap; }
.mkb-scroll { flex: 1; min-height: 0; overflow: auto; border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-scroll > .tx-empty { margin-top: 120px; }
.mkb-qt td.mkb-w-rm-col { padding: 0 var(--tx-space-1) 0 0; text-align: right; }
.mkb-w-row-rm { display: inline-flex; align-items: center; opacity: 0; transition: opacity 120ms ease; }
.mkb-qt tr.row:hover .mkb-w-row-rm, .mkb-qt tr.row:focus-within .mkb-w-row-rm, .mkb-w-row-rm:focus-within { opacity: 1; }
.mkb-w .mkb-qt tr.sec td { padding-top: var(--tx-space-1); padding-bottom: var(--tx-space-1); padding-right: var(--tx-space-1); }
.mkb-qt-sec-row { display: flex; align-items: center; gap: var(--tx-space-2); min-width: 0; }
.mkb-qt-sec-main { display: inline-flex; align-items: center; min-width: 0; flex: 1 1 auto; }
.mkb-qt-sec-main .chev { display: inline-flex; align-items: center; flex: none; vertical-align: 0; }
.mkb-qt-sec-acts { display: inline-flex; align-items: center; gap: 2px; margin-left: auto; flex: none; opacity: 0; transition: opacity 120ms ease; }
.mkb-qt tr.sec:hover .mkb-qt-sec-acts, .mkb-qt tr.sec:focus-within .mkb-qt-sec-acts, .mkb-qt-sec-acts:focus-within { opacity: 1; }
.mkb-w-sec-edit { display: inline-flex; align-items: center; gap: var(--tx-space-1); min-width: 0; }
.mkb-w-sec-edit .tx-input { width: 168px; height: 22px; }
.mkb-w-sec-pick.tx-select { max-width: 132px; height: var(--tx-button-sm); flex: 0 1 auto; }
.mkb-w[data-narrow] .mkb-w-sec-pick.tx-select { max-width: 108px; }
.mkb-w-suggest-tag { margin-left: var(--tx-space-1-half); color: var(--tx-text-3); font-size: var(--tx-size-2xs); white-space: nowrap; flex: none; }
.mkb-qt tr.row[data-draggable] { cursor: grab; }
.mkb-qt tr.row[data-draggable]:active { cursor: grabbing; }
.mkb-qt tr.row[data-dragging] { opacity: 0.4; }
.mkb-qt tr.row[data-drop="before"] td { box-shadow: inset 0 2px 0 var(--tx-ember); }
.mkb-qt tr.row[data-drop="after"] td { box-shadow: inset 0 -2px 0 var(--tx-ember); }
.mkb-qt tr.sec[data-drop="into"] td { background: var(--tx-ember-wash); color: var(--tx-text); box-shadow: inset 0 -2px 0 var(--tx-ember); }
.mkb-w-confirm { margin: 0; font-size: var(--tx-size); line-height: 20px; color: var(--tx-text-2); }
.mkb-f-skel { padding-top: var(--tx-space-2); padding-bottom: var(--tx-space-2); }
.mkb-f-skel-chart { height: 150px; }

/* ══ The detail ══ */
.mkb-drawer-scrim { position: absolute; inset: 0; z-index: 5; background: var(--tx-scrim); }
.mkb-focus { flex: none; width: 440px; display: flex; flex-direction: column; min-height: 0; border-left: var(--tx-hairline) solid var(--tx-line); background: var(--tx-card); }
.mkb-focus[data-place="inplace"] { width: auto; flex: 1; border-left: 0; }
.mkb-focus[data-place="drawer"] { position: absolute; top: 0; right: 0; bottom: 0; z-index: 6; width: min(360px, 85%); border-left-color: var(--tx-line-2); box-shadow: var(--tx-glass-shadow); }
.mkb-f-head { flex: none; display: flex; align-items: center; gap: var(--tx-space-2); height: 46px; padding: 0 var(--tx-space-2) 0 var(--tx-pad); }
.mkb-f-head h2 { font-size: var(--tx-size-lg); font-weight: var(--tx-weight-strong); letter-spacing: var(--tx-tracking-tight); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.mkb-f-head .code { flex: none; color: var(--tx-text-2); font-size: var(--tx-size-sm); }
.mkb-f-head .where { color: var(--tx-text-3); font-size: var(--tx-size-xs); margin: 0 auto 0 0; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-f-head .tx-btn, .mkb-f-head .tx-icon-btn { flex: none; }
.mkb-f-body { flex: 1; min-height: 0; overflow: auto; }
.mkb-f-px { display: flex; align-items: baseline; gap: var(--tx-space-3); padding: 0 var(--tx-pad); }
.mkb-f-px .v { font-size: var(--tx-size-display); line-height: 36px; letter-spacing: var(--tx-tracking-heading); }
.mkb-f-px .c { font-size: var(--tx-size); }
.mkb-f-px .c span + span { margin-left: var(--tx-space-2); }
.mkb-f-px .t { margin-left: auto; color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-f-chart { padding: var(--tx-space-1-half) var(--tx-pad) 0; }
.mkb-f-chart svg { display: block; overflow: visible; }
.mkb-intra-empty { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: var(--tx-space-2); color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-intra-empty-text { color: var(--tx-text-3); }
.mkb-f-crow { display: flex; align-items: center; height: 24px; margin-bottom: var(--tx-space-1); }
.mkb-f-crow .avg { display: flex; align-items: center; gap: var(--tx-space-1-half); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.mkb-f-crow .avg i { width: 10px; height: 1px; background: var(--tx-series-5); }
.mkb-f-crow .avg .mkb-num { color: var(--tx-text-2); font-size: var(--tx-size-xs); }
.mkb-f-mode { margin-left: auto; }
.mkb-f-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); column-gap: var(--tx-space-4); padding: var(--tx-space-3) var(--tx-pad); }
.mkb-f-stats[data-two] { grid-template-columns: repeat(2, minmax(0, 1fr)); column-gap: var(--tx-space-6); }
.mkb-f-stats > div { display: flex; align-items: baseline; justify-content: space-between; gap: var(--tx-space-2); height: 22px; font-size: var(--tx-size-sm); white-space: nowrap; min-width: 0; overflow: hidden; }
.mkb-f-stats > div > span:first-child { flex: none; color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-f-stats .mkb-num { color: var(--tx-text); }
.mkb-f-sec { padding: var(--tx-space-2-half) var(--tx-pad) var(--tx-space-3); border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-f-sec > h3 { display: flex; align-items: baseline; font-size: var(--tx-size-sm); font-weight: var(--tx-weight-medium); color: var(--tx-text); margin-bottom: var(--tx-space-1); }
.mkb-f-sec > h3 span { margin-left: auto; font-size: var(--tx-size-xs); font-weight: var(--tx-weight); color: var(--tx-text-3); }
.mkb-f-fin { width: 100%; border-collapse: collapse; font-size: var(--tx-size-sm); }
.mkb-f-fin th { font-size: var(--tx-size-xs); font-weight: var(--tx-weight); color: var(--tx-text-3); text-align: right; height: 22px; padding: 0; }
.mkb-f-fin td { height: 22px; padding: 0; text-align: right; color: var(--tx-text); }
.mkb-f-fin th:first-child, .mkb-f-fin td:first-child { text-align: left; color: var(--tx-text-3); }
.mkb-f-fin td.y { color: var(--tx-text-2); width: 64px; }
.mkb-f-news { display: grid; grid-template-columns: 46px minmax(0, 1fr); row-gap: var(--tx-space-1-half); font-size: var(--tx-size-sm); line-height: 18px; }
.mkb-f-news > span:nth-child(even) { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-f-news .mkb-num { color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.mkb-cr-news { flex: none; max-height: 184px; overflow: auto; padding: 0 var(--tx-pad) var(--tx-space-2); }
.mkb-cr-news-title { color: var(--tx-text-2); cursor: pointer; }
.mkb-cr-news-title:hover { color: var(--tx-text); }
.mkb-cr-ext { text-decoration: none; }
.mkb-cr-ext:hover { color: var(--tx-text); }
.mkb-cr-reader-body { padding: var(--tx-space-2) var(--tx-pad) var(--tx-space-4); }
.mkb-cr-reader-body h4 { margin: 0 0 var(--tx-space-3); font-size: var(--tx-size-lg); font-weight: var(--tx-weight-strong); line-height: 22px; color: var(--tx-text); }
.mkb-cr-reader-body p { margin: 0 0 var(--tx-space-2-half); font-size: var(--tx-size); line-height: 21px; color: var(--tx-text-2); white-space: pre-wrap; }
.mkb-chart .ax, .mkb-f-chart .ax { font-family: var(--tx-font-mono); font-size: var(--tx-size-2xs); fill: var(--tx-text-3); letter-spacing: var(--tx-tracking-tight); }

/* ══ Markets · A-shares · Overview ══ */
.mkb-o3 { flex: 1; min-height: 0; display: grid; grid-template-columns: 412px minmax(0, 1fr) 372px; position: relative; }
.mkb-o3 > section { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.mkb-o3 > section + section { border-left: var(--tx-hairline) solid var(--tx-line); }
.mkb-home { flex: 1; min-height: 0; display: flex; flex-direction: column; overflow-y: auto; }

.mkb-bench-bar { flex: none; display: flex; align-items: center; gap: var(--tx-space-2); height: 32px; padding: 0 var(--tx-space-2) 0 var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-bench-bar h3 { font-size: var(--tx-size-xs); font-weight: var(--tx-weight-medium); color: var(--tx-text-2); white-space: nowrap; }
.mkb-bench-add { flex: none; display: flex; align-items: center; gap: var(--tx-space-2); padding: var(--tx-space-1-half) var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); background: var(--tx-card); }
.mkb-idx { flex: none; display: grid; grid-template-columns: 1fr 1fr; }
.mkb-idx-cell { min-width: 0; display: flex; align-items: center; border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-idx-cell:nth-child(odd) { border-right: var(--tx-hairline) solid var(--tx-line); }
.mkb-idx-cell[data-on] { background: var(--tx-ember-select); box-shadow: inset 2px 0 0 var(--tx-ember); }
.mkb-idx-b.tx-btn { display: grid; grid-template-columns: minmax(0, 1fr) auto minmax(54px, auto); align-items: center; column-gap: var(--tx-space-1-half); width: 100%; height: 27px; min-height: 0; padding: 0 var(--tx-space-2-half) 0 var(--tx-space-3); }
.mkb-idx-b b { font-weight: var(--tx-weight); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--tx-text-2); }
.mkb-idx-cell[data-on] .mkb-idx-b b { color: var(--tx-text); }
.mkb-idx-b > span { text-align: right; white-space: nowrap; overflow: visible; text-overflow: clip; }
.mkb-idx-b span:nth-of-type(1) { color: var(--tx-text); min-width: 0; }

.mkb-chart { flex: 1 1 0; min-height: 180px; display: flex; flex-direction: column; overflow: hidden; padding: var(--tx-space-2) var(--tx-pad) var(--tx-space-1-half); }
.mkb-chart-head { flex: none; display: flex; align-items: baseline; gap: var(--tx-space-2); height: 22px; margin-bottom: var(--tx-space-1); min-width: 0; }
.mkb-chart-title { font-size: var(--tx-size-sm); font-weight: var(--tx-weight-medium); color: var(--tx-text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
.mkb-chart-tag { flex: none; font-size: var(--tx-size-2xs); color: var(--tx-text-3); white-space: nowrap; }
.mkb-chart-val { flex: none; margin-left: auto; display: inline-flex; align-items: baseline; gap: var(--tx-space-2); font-size: var(--tx-size-xs); color: var(--tx-text); }
.mkb-chart-fill { flex: 1 1 0; min-height: 120px; width: 100%; position: relative; overflow: hidden; }
.mkb-chart-fill.mkb-bal-plot { min-height: 120px; }
.mkb-chart-svg-fill { position: absolute; top: 0; left: 0; width: 100%; }
.mkb-bal-wrap { flex: 1 1 0; min-height: 140px; width: 100%; display: flex; flex-direction: column; }
.mkb-chart svg { display: block; margin-top: 0; overflow: visible; }

.mkb-breadth { flex: none; padding: var(--tx-space-2) var(--tx-pad) var(--tx-space-3); border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-breadth-head { display: flex; align-items: baseline; justify-content: space-between; margin-bottom: var(--tx-space-1-half); }
.mkb-breadth-head h3 { font-size: var(--tx-size-xs); font-weight: var(--tx-weight-medium); color: var(--tx-text-2); }
.mkb-breadth-head .mkb-num { font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.mkb-line { display: flex; justify-content: space-between; font-size: var(--tx-size-sm); color: var(--tx-text-3); }
.mkb-line .mkb-num { color: var(--tx-text); margin-left: var(--tx-space-1); }
.mkb-line[data-foot] { justify-content: flex-start; gap: var(--tx-space-5); margin-top: var(--tx-space-2-half); }
.mkb-tw-insti { margin-top: var(--tx-space-1-half); padding-top: var(--tx-space-1-half); border-top: var(--tx-hairline) solid var(--tx-line); display: flex; flex-direction: column; gap: 2px; font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.mkb-tw-insti-head { display: flex; align-items: baseline; justify-content: space-between; gap: var(--tx-space-2); }
.mkb-tw-insti-row { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: var(--tx-space-1-half); }
.mkb-tw-insti-row b { font-weight: var(--tx-weight); margin-left: var(--tx-space-half); }
.mkb-o3[data-tw] .mkb-chart { min-height: 150px; padding-top: var(--tx-space-1-half); padding-bottom: var(--tx-space-1); }
.mkb-o3[data-tw] .mkb-chart-fill { min-height: 114px; }
.mkb-o3[data-tw] .mkb-breadth { padding-top: var(--tx-space-1-half); padding-bottom: var(--tx-space-2); }
.mkb-o3[data-tw] .mkb-dist { margin-top: var(--tx-space-1); }
.mkb-o3[data-tw] .mkb-line[data-foot] { margin-top: var(--tx-space-1-half); }
.mkb-bal { cursor: pointer; outline: none; }
.mkb-line.mkb-bal { margin-top: var(--tx-space-1-half); }
.mkb-bal > span:last-child { margin-left: auto; font-size: var(--tx-size-xs); }
.mkb-bal:hover > span:first-child, .mkb-bal[data-on] > span:first-child { color: var(--tx-text); }
.mkb-bal[data-on] { box-shadow: inset 2px 0 0 var(--tx-ember); margin-left: calc(-1 * var(--tx-pad)); padding-left: var(--tx-pad); }
.mkb-dist { display: block; margin-top: var(--tx-space-2); overflow: visible; }
.mkb-dist .n { font-family: var(--tx-font-mono); font-size: var(--tx-size-2xs); fill: var(--tx-text-2); letter-spacing: var(--tx-tracking-tight); }
.mkb-dist .l { font-size: var(--tx-size-2xs); fill: var(--tx-text-3); }

.mkb-map { flex: 1; min-height: 0; margin: 0 var(--tx-pad) var(--tx-pad); position: relative; }
.mkb-map-sec { position: absolute; display: flex; align-items: baseline; font-size: var(--tx-size-2xs); line-height: 15px; color: var(--tx-text-2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-map-sec-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-map-sec .mkb-num { flex: none; margin-left: var(--tx-space-1-half); font-size: var(--tx-size-2xs); }
.mkb-tile { position: absolute; overflow: hidden; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; color: var(--tx-text); cursor: pointer; outline: none; padding: 0 1px; box-sizing: border-box; }
.mkb-tile b { font-weight: var(--tx-weight); font-size: var(--tx-size-2xs); line-height: 14px; white-space: nowrap; max-width: 100%; overflow: hidden; }
.mkb-tile span { font-family: var(--tx-font-mono); font-size: var(--tx-size-2xs); line-height: 13px; letter-spacing: var(--tx-tracking-tight); opacity: .8; max-width: 100%; overflow: hidden; white-space: nowrap; }
.mkb-tile[data-s="xs"] b { font-size: var(--tx-size-key); line-height: 1.1; letter-spacing: var(--tx-tracking-tight); }
.mkb-tile[data-s="xs"] span { font-size: var(--tx-size-key); line-height: 1.05; }
.mkb-tile[data-wrap] b { white-space: normal; line-height: 1.12; }
.mkb-tile[data-ellipsis] b { text-overflow: ellipsis; }
.mkb-tile[data-s="2"] b { font-size: var(--tx-size); line-height: 17px; font-weight: var(--tx-weight-medium); }
.mkb-tile[data-s="2"] span { font-size: var(--tx-size-xs); line-height: 15px; }
.mkb-tile[data-s="3"] b { font-size: var(--tx-size-lg); line-height: 20px; font-weight: var(--tx-weight-medium); }
.mkb-tile[data-s="3"] span { font-size: var(--tx-size-sm); line-height: 17px; }
.mkb-tile:hover, .mkb-tile:focus-visible { outline: var(--tx-hairline) solid var(--tx-text-2); outline-offset: -1px; z-index: 1; }
.mkb-tile[data-on] { outline: 2px solid var(--tx-text); outline-offset: -2px; z-index: 2; }
.mkb-tile:not([role]) { cursor: default; }
.mkb-scale { display: flex; align-items: center; gap: var(--tx-space-1-half); color: var(--tx-text-3); font-size: var(--tx-size-2xs); }
.mkb-scale i { display: flex; width: 112px; height: 6px; gap: 1px; }
.mkb-scale i b { flex: 1; }

.mkb-side { font-size: var(--tx-size); }
.mkb-side th { height: 24px; }
.mkb-side td { height: 26px; border-bottom-color: transparent; }
.mkb-side th:first-child, .mkb-side td:first-child { padding-left: var(--tx-pad); }
.mkb-side th:last-child, .mkb-side td:last-child { padding-right: var(--tx-pad); }
.mkb-side td.q { color: var(--tx-text-2); }
.mkb-side .mkb-inst span { font-size: var(--tx-size-xs); }
.mkb-side tbody tr { cursor: pointer; }
.mkb-side td[data-pick] { cursor: pointer; }
.mkb-side td[data-pick]:hover, .mkb-side td[data-pick][data-on] { color: var(--tx-text); }
.mkb-pool th:first-child, .mkb-pool td:first-child { width: 58px; }
.mkb-pool td:first-child { color: var(--tx-text); }
.mkb-pool th:last-child, .mkb-pool td:last-child { width: 72px; }
.mkb-pool td:nth-child(2) { width: 112px; }
.mkb-rule { flex: none; height: var(--tx-space-2-half); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-sectors { flex: 1; min-height: 0; overflow: auto; }
.mkb-sectors .mkb-side { table-layout: fixed; width: 100%; }
.mkb-sectors .mkb-side th:first-child, .mkb-sectors .mkb-side td:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-sectors tbody tr { cursor: default; }
.mkb-sectors .mkb-side:not(.mkb-cat-tbl) th:nth-child(2), .mkb-sectors .mkb-side:not(.mkb-cat-tbl) td:nth-child(2) { width: 72px; }
.mkb-sectors .mkb-side:not(.mkb-cat-tbl) th:nth-child(3), .mkb-sectors .mkb-side:not(.mkb-cat-tbl) td:nth-child(3) { width: 96px; padding-left: var(--tx-space-3); overflow: hidden; text-overflow: ellipsis; }
.mkb-sectors .mkb-side:not(.mkb-cat-tbl) th:nth-child(4), .mkb-sectors .mkb-side:not(.mkb-cat-tbl) td:nth-child(4) { width: 76px; }
.mkb-sectors .mkb-side.mkb-cat-tbl th:nth-child(2), .mkb-sectors .mkb-side.mkb-cat-tbl td:nth-child(2) { width: 72px; white-space: nowrap; overflow: visible; }
.mkb-sectors .mkb-side.mkb-cat-tbl th:nth-child(3), .mkb-sectors .mkb-side.mkb-cat-tbl td:nth-child(3) { width: 108px; padding-left: var(--tx-space-2); padding-right: var(--tx-pad); white-space: nowrap; overflow: visible; }

/* The list block: its name is a menu of lists. */
.mkb-slot-h { position: relative; padding-left: var(--tx-space-2); gap: var(--tx-space-1-half); }
.mkb-slot-h[data-wrap] { flex-wrap: wrap; height: auto; min-height: 40px; padding-top: var(--tx-space-1-half); padding-bottom: var(--tx-space-1-half); row-gap: var(--tx-space-1-half); }
.mkb-slot-tabs { flex: 1 0 100%; display: flex; align-items: center; min-width: 0; padding: 0 var(--tx-space-1); }
.mkb-slot-tabs .tx-seg { margin-left: 0; max-width: 100%; }
.mkb-slot-name.tx-btn { margin: 0; flex-shrink: 0; white-space: nowrap; }
.mkb-slot-h .tx-seg { flex: 0 1 auto; min-width: 0; overflow-x: auto; }
.mkb-slot-h .tx-seg button { padding: 0 var(--tx-space-1-half); }
.mkb-slot-h .mkb-end { flex-shrink: 0; }
.mkb-slot-name > span { font-weight: var(--tx-weight-strong); }
.mkb-slot-name .tx-icon { color: var(--tx-text-3); }
.mkb-slot-n { color: var(--tx-text-3); font-size: var(--tx-size-sm); }
.mkb-all.tx-btn { margin: 0; flex-shrink: 0; white-space: nowrap; }
.mkb-all > span { color: var(--tx-text-3); }
.mkb-all:hover > span { color: var(--tx-text); }
.mkb-slot-body[data-dim] td { color: var(--tx-text-3); }
.mkb-fail { flex: none; display: flex; align-items: center; gap: var(--tx-space-3); padding: 0 var(--tx-space-2-half) var(--tx-space-2) var(--tx-pad); font-size: var(--tx-size-sm); }
.mkb-fail-text { line-height: 18px; }
/* A state that needs fixing is the word itself in the fixing colour: no dot (the owner, 12-02). */
.mkb-fixing { color: var(--tx-ember-text); font-family: var(--tx-font); letter-spacing: var(--tx-tracking); white-space: nowrap; }
.mkb-fail .mkb-fixing { white-space: normal; }
.mkb-fail .tx-btn { margin: 0 0 0 auto; flex: none; }

/* Text in a quote table (an industry, a reason, a source). */
.mkb-qt td.txt { color: var(--tx-text-2); font-family: var(--tx-font); letter-spacing: var(--tx-tracking); }
.mkb-qt th.txt { text-align: left; }
.mkb-qt td.txt, .mkb-qt th.txt { padding-left: var(--tx-space-4); overflow: hidden; text-overflow: ellipsis; }
.mkb-asof { color: var(--tx-text-3); font-size: var(--tx-size-xs); white-space: nowrap; }

/* ══ Detail as a whole column, or over the column of the list it came from ══ */
.mkb-focus[data-place="column"] { width: auto; }
.mkb-focus[data-place="drawer-left"] { position: absolute; top: 0; left: 0; bottom: 0; z-index: 5; width: 100%; border-left: 0; }

/* ══ US, HK: the list blocks' tables ══ */
.mkb-side.mkb-fix { table-layout: fixed; }
.mkb-fix th[data-numeric] { width: 78px; }
.mkb-fix th[data-numeric]:last-child { width: 86px; }
.mkb-side.mkb-hkbig { table-layout: fixed; }
.mkb-hkbig th:nth-child(2) { width: 124px; }
.mkb-hkbig th[data-numeric] { width: 88px; }
.mkb-hkbig th[data-numeric]:last-child { width: 96px; }
.mkb-hkbig td.spark svg { display: block; overflow: visible; }
.mkb-hk2 td { height: 24px; }

/* ══ Global: two tables and the chosen row's detail ══ */
.mkb-pg3 { flex: 1; min-height: 0; display: grid; grid-template-columns: 1fr 1fr 440px; position: relative; }
.mkb-pg3 > section { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.mkb-pg3 > section + section { border-left: var(--tx-hairline) solid var(--tx-line); }
.mkb-scroll.mkb-gl { border-top: 0; }
.mkb-world tr.sec td { cursor: default; }
.mkb-world tr.sec .n { font-family: var(--tx-font); letter-spacing: var(--tx-tracking); color: var(--tx-text-3); margin-left: var(--tx-space-3); }

/* ══ A page of one or two tables with a bar on top (A-share pages, Screener) ══ */
.mkb-pg { flex: 1; min-height: 0; display: flex; position: relative; }
.mkb-pg-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.mkb-pg-bar { flex: none; display: flex; align-items: center; gap: var(--tx-space-3); height: 46px; padding: 0 var(--tx-space-2-half) 0 var(--tx-pad); }
.mkb-pg-bar h3 { font-size: var(--tx-size-lg); font-weight: var(--tx-weight-strong); letter-spacing: var(--tx-tracking-tight); white-space: nowrap; }
.mkb-pg-bar .note { color: var(--tx-text-3); font-size: var(--tx-size-sm); white-space: nowrap; }
.mkb-pg-bar .note .mkb-num { color: var(--tx-text-2); }
.mkb-pg-bar > .mkb-num { font-size: var(--tx-size); }
.mkb-pg-bar > .mkb-num.note { font-size: var(--tx-size-sm); }
.mkb-sx > .mkb-pg-main { position: relative; }
.mkb-sx > .mkb-sx-left { flex: none; width: 660px; }
.mkb-sx > .mkb-lhb-left { flex: none; width: 760px; }
.mkb-sx > .mkb-sx-right { border-left: var(--tx-hairline) solid var(--tx-line); }
.mkb-lhb-why { flex: none; display: flex; align-items: baseline; gap: var(--tx-space-5); padding: 0 var(--tx-pad) var(--tx-space-3); font-size: var(--tx-size); color: var(--tx-text); }
.mkb-lhb-why span { color: var(--tx-text-3); font-size: var(--tx-size-sm); }
.mkb-lhb-why span:first-of-type { margin-left: auto; }
.mkb-lhb-why b { font-weight: var(--tx-weight); color: var(--tx-text); margin-left: var(--tx-space-1); }
.mkb-lhb-body { flex: 1; min-height: 0; overflow: auto; border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-lhb-h { display: flex; align-items: flex-end; height: 34px; padding: 0 var(--tx-pad) var(--tx-space-1); }
.mkb-lhb-h h4 { margin: 0; font-size: var(--tx-size-sm); font-weight: var(--tx-weight-medium); color: var(--tx-text); }
.mkb-lhb-seats td:first-child { overflow: hidden; text-overflow: ellipsis; }
.mkb-lhb-seats + .mkb-lhb-h { margin-top: var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); height: 42px; }

/* ══ Screener: the rule at the left, the result table, the detail at the right ══ */
.mkb-sc-side { flex: none; width: 304px; display: flex; flex-direction: column; border-right: var(--tx-hairline) solid var(--tx-line); position: relative; }
.mkb-sc-side[data-code] { width: 432px; }
.mkb-sc-scope { flex: none; display: flex; align-items: center; gap: var(--tx-space-2); padding: 0 var(--tx-pad) var(--tx-space-3); font-size: var(--tx-size-sm); color: var(--tx-text-3); }
.mkb-sc-scope > span:first-child { flex: none; white-space: nowrap; }
.mkb-sc-scope .tx-btn { margin: 0; }
.mkb-sc-scope > .mkb-num { color: var(--tx-text-2); margin-left: auto; }
.mkb-sc-group { padding-top: var(--tx-space-3); border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-sc-modes { flex: none; padding: 0 var(--tx-pad) var(--tx-space-3); }
.mkb-sc-conds { border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-sc-cond { display: flex; align-items: baseline; gap: var(--tx-space-3); padding: var(--tx-space-2) var(--tx-pad); font-size: var(--tx-size); line-height: 20px; color: var(--tx-text-3); cursor: pointer; }
.mkb-sc-cond:hover { background: var(--tx-white-025); }
.mkb-sc-cond > span:first-child { flex: 1; min-width: 0; }
.mkb-sc-cond b { font-weight: var(--tx-weight); color: var(--tx-text); }
.mkb-sc-cond .mkb-num { color: var(--tx-text-2); font-size: var(--tx-size-sm); }
.mkb-sc-cond[data-last] .mkb-num { color: var(--tx-text); }
.mkb-sc-add { display: flex; align-items: center; gap: var(--tx-space-1); padding: var(--tx-space-3) var(--tx-pad); border-top: var(--tx-hairline) solid var(--tx-line); }
.mkb-sc-add .tx-btn { margin: 0; }
.mkb-sc-code { flex: none; margin: 0; padding: var(--tx-space-3) var(--tx-pad); border-top: var(--tx-hairline) solid var(--tx-line); border-bottom: var(--tx-hairline) solid var(--tx-line); background: var(--tx-field-fill); font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); line-height: 19px; letter-spacing: var(--tx-tracking-tight); color: var(--tx-text); white-space: pre; overflow: auto; }
.mkb-sc-edit { flex: none; width: 100%; box-sizing: border-box; resize: vertical; margin: 0; padding: var(--tx-space-3) var(--tx-pad); border: 0; border-radius: 0; border-top: var(--tx-hairline) solid var(--tx-line); border-bottom: var(--tx-hairline) solid var(--tx-line); background: var(--tx-field-fill); font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); line-height: 19px; letter-spacing: var(--tx-tracking-tight); color: var(--tx-text); outline: none; }
.mkb-sc-code i { font-style: normal; color: var(--tx-text-3); }
.mkb-sc-code b { font-weight: var(--tx-weight); color: var(--tx-series-1); }
.mkb-sc-code + .mkb-sc-add { border-top: 0; }
.mkb-sc-file { flex: none; display: flex; align-items: center; justify-content: space-between; padding: 0 var(--tx-space-2) var(--tx-space-2) var(--tx-pad); font-size: var(--tx-size-sm); color: var(--tx-text-2); }
.mkb-sc-file .tx-btn { margin: 0; }
.mkb-sc-run { flex: none; display: flex; align-items: center; gap: var(--tx-space-4); padding: var(--tx-space-3) var(--tx-pad); font-size: var(--tx-size-sm); color: var(--tx-text-3); }
.mkb-sc-run b { font-weight: var(--tx-weight); color: var(--tx-text-2); }
.mkb-sc-run .tx-btn { margin: 0 0 0 auto; }
.mkb-sc-menu { position: absolute; top: 42px; left: var(--tx-space-2); width: 288px; z-index: 6; }
.mkb-sc-menu .tx-search { display: flex; margin: 2px 2px var(--tx-space-1); }
.mkb-sc-menu .tx-search .tx-input { width: 100%; height: var(--tx-button-sm); }
.mkb-sc-menu .tx-menu-item > .tx-icon:last-child:not(.tx-menu-check) { margin-left: auto; width: 12px; height: 12px; color: var(--tx-text-3); }
.mkb-sc-menu .tx-menu-item > .tx-icon:first-child { width: 14px; height: 14px; color: var(--tx-text-3); margin-right: var(--tx-space-1-half); }
.mkb-sc-menu .tx-menu-item:not([data-go]) { cursor: default; }
/* History a condition needs: one plain line under it, then progress in the same place. */
.mkb-sc-hist { display: flex; align-items: flex-start; gap: var(--tx-space-3); padding: 0 var(--tx-pad) var(--tx-space-3); font-size: var(--tx-size-sm); line-height: 18px; color: var(--tx-text-2); }
.mkb-sc-hist p { margin: 0; flex: 1; min-width: 0; }
.mkb-sc-hist .tx-btn { margin: 0; flex: none; }
.mkb-sc-hist[data-filling] { display: block; }
.mkb-sc-hist .tx-progress { margin-top: var(--tx-space-1-half); }
.mkb-sc-count { font-size: var(--tx-size); color: var(--tx-text-3); }
.mkb-sc-count b { font-weight: var(--tx-weight-strong); font-size: var(--tx-size-lg); color: var(--tx-text); margin-right: var(--tx-space-half); }

/* ══ The data panel: Library, Sources, Get data ══ */
.mkb-dp-end { gap: var(--tx-space-1); }
.mkb-dp { flex: 1; min-height: 0; display: flex; }
.mkb-dp-main { flex: 1; min-width: 0; display: flex; flex-direction: column; }
.mkb-dp .mkb-scroll { border-top: 0; }
.mkb-dp-side { flex: 0 1 440px; width: clamp(280px, 34cqi, 440px); max-width: 440px; min-width: 0; display: flex; flex-direction: column; min-height: 0; border-left: var(--tx-hairline) solid var(--tx-line); background: var(--tx-card); }
.mkb-dp-side .mkb-f-head { flex-wrap: wrap; row-gap: var(--tx-space-1); height: auto; min-height: 46px; padding-top: var(--tx-space-1-half); padding-bottom: var(--tx-space-1-half); }
.mkb-dp-side .mkb-f-head h2 { flex: 1 1 120px; }
.mkb-dp-side .mkb-f-head .where { flex: 0 0 auto; margin: 0; }
.mkb-dp-stats > div > span:last-child { color: var(--tx-text); font-size: var(--tx-size-sm); min-width: 0; overflow: hidden; text-overflow: ellipsis; text-align: right; }
.mkb-dp-jobs { flex: none; padding: var(--tx-space-3) var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-dp-jobs h3 { margin: 0 0 var(--tx-space-1); font-size: var(--tx-size-sm); font-weight: var(--tx-weight-medium); color: var(--tx-text); }
.mkb-dp-job { padding: var(--tx-space-1-half) 0; font-size: var(--tx-size); }
.mkb-dp-job .l1 { display: flex; align-items: center; height: 24px; }
.mkb-dp-job .l1 .tx-btn { margin: 0 calc(-1 * var(--tx-space-2)) 0 auto; }
.mkb-dp-job .what { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-dp-job .tx-progress { margin: var(--tx-space-1) 0 var(--tx-space-1-half); }
.mkb-dp-job .l3 { display: flex; justify-content: space-between; font-size: var(--tx-size-sm); }
.mkb-dp-job .mkb-num { color: var(--tx-text-2); font-size: var(--tx-size-sm); }
.mkb-dp-job .jst { color: var(--tx-text-3); white-space: nowrap; }
.mkb-dp-lib tr.sec td { cursor: default; color: var(--tx-text-2); }
.mkb-dp-lib td:first-child { padding-left: calc(var(--tx-pad) + var(--tx-space-3)); }
.mkb-dp-lib tr.sec td:first-child { padding-left: var(--tx-pad); }
.mkb-dp-lib td.k { color: var(--tx-text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-dp-lib td.cv, .mkb-dp-lib th.cv { padding: 0 var(--tx-space-4); }
.mkb-dp-lib td.gap { color: var(--tx-ember-text); }
/* One time axis for every row: what is on this machine is a bar, what is missing is a break in it. */
.mkb-dp-cov { position: relative; height: 6px; background: var(--tx-white-04); border-radius: 1px; }
.mkb-dp-cov i { position: absolute; top: 0; bottom: 0; background: var(--tx-text-2); border-radius: 1px; }
.mkb-dp-lib tr[data-selected="true"] .mkb-dp-cov i { background: var(--tx-text); }
.mkb-dp-axis { position: relative; height: 12px; font-family: var(--tx-font-mono); font-size: var(--tx-size-2xs); letter-spacing: var(--tx-tracking-tight); color: var(--tx-text-3); text-align: left; }
.mkb-dp-axis span { position: absolute; top: 0; transform: translateX(-50%); white-space: nowrap; }
.mkb-dp-axis span[data-edge="start"] { transform: none; }
.mkb-dp-axis span[data-edge="end"] { transform: translateX(-100%); }
.mkb-dp-grid { display: grid; grid-template-columns: 44px 1fr; row-gap: 3px; align-items: center; margin-top: var(--tx-space-1); }
.mkb-dp-grid > span { font-size: var(--tx-size-2xs); color: var(--tx-text-3); }
.mkb-dp-grid > div { display: grid; grid-template-columns: repeat(12, 1fr); gap: 2px; }
.mkb-dp-grid i { height: 8px; background: var(--tx-white-04); border-radius: 1px; }
.mkb-dp-grid i[data-on] { background: var(--tx-text-2); }
.mkb-dp-grid i[data-part] { background: linear-gradient(90deg, var(--tx-text-2) 8%, var(--tx-white-04) 8%); }
.mkb-dp-gaps { display: grid; row-gap: var(--tx-space-3); font-size: var(--tx-size-sm); margin-top: var(--tx-space-1-half); }
.mkb-dp-gap .l1 { display: flex; justify-content: space-between; align-items: center; height: 22px; }
.mkb-dp-gap .l1 > span:last-child { color: var(--tx-text-3); }
.mkb-dp-gap .l1 > span:last-child .mkb-num { color: var(--tx-text-2); }
.mkb-dp-gap .tx-progress { margin-top: var(--tx-space-1); }
.mkb-dp-gap p { margin: 0; padding-top: var(--tx-space-half); color: var(--tx-text-2); line-height: 18px; }
.mkb-qt.mkb-dp-lib { table-layout: auto; }
.mkb-dp-acts { display: flex; flex-wrap: wrap; gap: var(--tx-space-2); margin-top: var(--tx-space-3); }
.mkb-dp-acts .tx-btn { margin: 0; }
.mkb-dp-src td { height: 30px; }
.mkb-dp-src td.k { color: var(--tx-text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-dp-src td.k > span { display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-dp-src tr.row[data-off] td.k { color: var(--tx-text-3); }
.mkb-dp-src td.q3t, .mkb-dp-src .q3t { color: var(--tx-text-3); }
.mkb-dp-src td .tx-btn { margin: 0; }
.mkb-dp-fail { padding: var(--tx-space-1) var(--tx-pad) var(--tx-space-3); font-size: var(--tx-size); }
.mkb-dp-fail p { margin: 0; padding-top: var(--tx-space-1-half); color: var(--tx-text-2); line-height: 20px; }
.mkb-dp-key { display: flex; gap: var(--tx-space-2); }
.mkb-dp-key .tx-input { flex: 1; min-width: 0; }
.mkb-dp-key .tx-btn { margin: 0; }
.mkb-dp-gives { display: grid; grid-template-columns: 1fr auto; row-gap: var(--tx-space-1-half); font-size: var(--tx-size-sm); }
.mkb-dp-gives span:nth-child(even) { color: var(--tx-text-3); }
.mkb-dp-side .mkb-f-head .tx-switch-label { flex: none; }
.mkb-dp-get { display: grid; grid-template-columns: 400px minmax(0, 1fr) 400px; }
.mkb-dp-get > section { min-width: 0; min-height: 0; display: flex; flex-direction: column; }
.mkb-dp-get > section + section { border-left: var(--tx-hairline) solid var(--tx-line); }
.mkb-dp-find { display: flex; margin: 0 var(--tx-pad) var(--tx-space-2); }
.mkb-dp-find .tx-search { flex: 1; }
.mkb-dp-find .tx-input { width: 100%; }
.mkb-dp-list { flex: 1; min-height: 0; overflow: auto; padding: 0 var(--tx-space-2); }
.mkb-dp-list .tx-menu-label { padding-left: var(--tx-space-1-half); }
.mkb-dp-pick { display: flex; align-items: center; justify-content: space-between; height: 28px; padding: 0 var(--tx-space-1-half); border-radius: var(--tx-radius-sm); font-size: var(--tx-size); cursor: pointer; }
.mkb-dp-pick:hover { background: var(--tx-hover); }
.mkb-dp-pick[data-on] { background: var(--tx-ember-select); box-shadow: inset 2px 0 0 var(--tx-ember); }
.mkb-dp-pick .mkb-num { color: var(--tx-text-3); font-size: var(--tx-size-sm); }
.mkb-dp-kinds { padding: 0 var(--tx-pad); }
.mkb-dp-kind { display: grid; grid-template-columns: 16px minmax(0, 1fr) 160px 96px; align-items: center; column-gap: var(--tx-space-3); height: 32px; font-size: var(--tx-size); cursor: pointer; }
.mkb-dp-kind .s { color: var(--tx-text-3); font-size: var(--tx-size-sm); }
.mkb-dp-kind .h { color: var(--tx-text-3); font-size: var(--tx-size-sm); text-align: right; }
.mkb-dp-kind .h .mkb-num { color: var(--tx-text-2); }
.mkb-dp-period { display: flex; align-items: center; gap: var(--tx-space-2); padding: 0 var(--tx-pad); color: var(--tx-text-3); }
.mkb-dp-period .tx-input { width: 132px; }
.mkb-dp-est { margin: var(--tx-space-5) var(--tx-pad) 0; border-top: var(--tx-hairline) solid var(--tx-line); padding-top: var(--tx-space-3); }
.mkb-dp-est > div { display: flex; justify-content: space-between; align-items: baseline; height: 26px; font-size: var(--tx-size); }
.mkb-dp-est > div > span:first-child { color: var(--tx-text-3); }
.mkb-dp-get .mkb-dp-acts { padding: 0 var(--tx-pad); margin-top: var(--tx-space-4); }
.mkb-dp-cov i { min-width: 2px; }
.mkb-dp-lib td.rec { color: var(--tx-text); }
.mkb-dp-hours { row-gap: 2px; }
.mkb-dp-hours > span { line-height: 10px; }
.mkb-dp-hours > div { gap: 1px; }
.mkb-dp-hours i { height: 8px; }
.mkb-dp-hours .hrs { height: 14px; align-items: end; }
.mkb-dp-hours .hrs span { font-family: var(--tx-font-mono); font-size: var(--tx-size-2xs); color: var(--tx-text-3); white-space: nowrap; overflow: visible; width: 0; }
.mkb-dp-recgaps { row-gap: 0; }
.mkb-dp-recgaps > p { margin: 0; padding-top: var(--tx-space-2); color: var(--tx-text-2); line-height: 18px; }
.mkb-dp-mt5 { display: inline-flex; align-items: center; gap: var(--tx-space-2); }
.mkb-dp-limit { cursor: help; }
.mkb-dp-clock { display: grid; grid-template-columns: 96px minmax(0, 1fr); column-gap: var(--tx-space-2); row-gap: var(--tx-space-1-half); font-size: var(--tx-size-sm); }
.mkb-dp-clock span:nth-child(odd) { color: var(--tx-text-3); }
.mkb-dp-clock span:nth-child(even) { min-width: 0; overflow-wrap: break-word; }
.mkb-dp-rech { margin-top: var(--tx-space-3); }
.mkb-dp-est + .mkb-dp-est { margin-top: var(--tx-space-3); }

/* Direction last, so it wins over the plain figure colours above. */
.mkb .mkb-up, .mkb .mkb-num.mkb-up, .mkb-qt td.mkb-up { color: var(--tx-up); }
.mkb .mkb-down, .mkb .mkb-num.mkb-down, .mkb-qt td.mkb-down { color: var(--tx-down); }
.mkb-slot-body[data-dim] td.mkb-up, .mkb-slot-body[data-dim] td.mkb-down { color: var(--tx-text-3); }

/* Financing balance + SSE overlay legend */
.mkb-bal-legend { display: flex; align-items: center; gap: var(--tx-space-4); font-size: var(--tx-size-2xs); color: var(--tx-text-3); margin-bottom: var(--tx-space-1); }
.mkb-bal-legend span { display: inline-flex; align-items: center; gap: var(--tx-space-1-half); }
.mkb-bal-l1 { display: inline-block; width: 12px; height: 2px; background: var(--tx-text); }
.mkb-bal-l2 { display: inline-block; width: 12px; height: 0; border-top: 1.5px dashed var(--tx-series-1); }

/* Crypto global summary & CoinGecko attribution */
.mkb-cg-bar { display: flex; flex-wrap: wrap; align-items: center; column-gap: var(--tx-space-3); row-gap: var(--tx-space-1); padding: var(--tx-space-1-half) var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.mkb-cg-cap { display: inline-flex; flex-wrap: wrap; align-items: baseline; column-gap: var(--tx-space-1); }
.mkb-cg-bar .mkb-num { color: var(--tx-text); margin-left: var(--tx-space-1); }
.mkb-cg-attr { margin-left: auto; font-size: var(--tx-size-2xs); color: var(--tx-text-3); }

/* Crypto All-Exchanges Perpetual panorama table & exchange breakdown drawer */
.mkb-cr-head { flex-wrap: wrap; height: auto; min-height: 40px; padding-top: var(--tx-space-1); padding-bottom: var(--tx-space-1); row-gap: var(--tx-space-1); }
.mkb-cr-head .tx-seg, .mkb-cr-agg-unit-row .tx-seg { flex-shrink: 0; white-space: nowrap; max-width: none; }
.mkb-cr-head .tx-seg button, .mkb-cr-agg-unit-row .tx-seg button { flex: none; white-space: nowrap; overflow: visible; text-overflow: clip; }
.mkb-cr-head .mkb-end { flex-shrink: 0; white-space: nowrap; }
.mkb-cr-agg-unit-row .mkb-f-mode { flex-shrink: 0; }
.mkb-cr-pano-wrap { border-top: var(--tx-hairline) solid var(--tx-line); overflow-x: hidden; }
.mkb-cr-pano { width: 100%; table-layout: fixed; font-size: var(--tx-size); }
.mkb-cr-pano th, .mkb-cr-pano td { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mkb-cr-pano th:first-child, .mkb-cr-pano td:first-child { padding-left: var(--tx-pad); width: 88px; }
.mkb-cr-pano th:last-child, .mkb-cr-pano td:last-child { padding-right: var(--tx-pad); }
.mkb-cr-pano tbody tr { cursor: pointer; }
.mkb-cr-sort { cursor: pointer; user-select: none; }
.mkb-cr-px-cell { display: inline-flex; flex-direction: column; align-items: flex-end; line-height: 1.25; }
.mkb-cr-px-cell > span:last-child { font-size: var(--tx-size-2xs); }
.mkb-cr-oi-cell { display: inline-flex; flex-direction: column; align-items: flex-end; line-height: 1.25; }
.mkb-cr-sub { font-size: var(--tx-size-2xs); color: var(--tx-text-3); }
.mkb-cr-agg-unit-row { padding: var(--tx-space-1) var(--tx-pad) 0; }
.mkb-cr-venue-wrap { overflow-x: hidden; }
.mkb-cr-venue-tbl { width: 100%; table-layout: fixed; font-size: var(--tx-size-xs); }
.mkb-cr-venue-tbl th, .mkb-cr-venue-tbl td { padding-left: var(--tx-space-1); padding-right: var(--tx-space-1); white-space: nowrap; overflow: visible; text-overflow: clip; vertical-align: middle; }
.mkb-cr-venue-tbl th:first-child, .mkb-cr-venue-tbl td:first-child { padding-left: 0; width: 29%; overflow: hidden; text-overflow: ellipsis; }
.mkb-cr-venue-tbl th:nth-child(2), .mkb-cr-venue-tbl td:nth-child(2) { width: 25%; }
.mkb-cr-venue-tbl th:nth-child(3), .mkb-cr-venue-tbl td:nth-child(3) { width: 23%; }
.mkb-cr-venue-tbl th:last-child, .mkb-cr-venue-tbl td:last-child { padding-right: 0; width: 23%; }
.mkb-cr-venue-row { cursor: pointer; }
.mkb-cr-venue-row[data-unclickable="true"] { cursor: default; }
.mkb-cr-venue-name { color: var(--tx-text); font-weight: var(--tx-weight-medium); }

/* Structured condition builder in Screener */
.mkb-sc-cond-add { display: flex; flex-direction: column; gap: var(--tx-space-1-half); padding: var(--tx-space-2) var(--tx-pad); border-top: var(--tx-hairline) solid var(--tx-line); background: var(--tx-card); }
.mkb-sc-cond-row { display: flex; align-items: center; gap: var(--tx-space-1-half); }
.mkb-sc-cond-row > * { min-width: 0; }
.mkb-sc-cond-row .tx-btn { flex: none; }
.mkb-sc-err-acts { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: var(--tx-space-2); margin-top: var(--tx-space-2); }
.mkb-sc-err-acts .tx-btn { margin-top: 0; }
.mkb-dp-list .tx-checkbox { white-space: nowrap; }
.mkb-dp-get > section:first-child .mkb-dp-kind { display: flex; align-items: center; gap: var(--tx-space-2); }
.mkb-dp-get > section:first-child .mkb-dp-kind .n { white-space: nowrap; }

/* Block-level inline error + retry */
.mkb-err-bar { display: flex; align-items: center; gap: var(--tx-space-2); padding: var(--tx-space-1-half) var(--tx-pad); font-size: var(--tx-size-xs); color: var(--tx-ember-text); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.mkb-err-bar > span { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mkb-err-bar .tx-btn { flex: none; margin: 0; }

/* Watchlist performance fill banner */
.mkb-perf-bar { display: flex; align-items: center; gap: var(--tx-space-3); padding: var(--tx-space-2) var(--tx-pad); border-bottom: var(--tx-hairline) solid var(--tx-line); background: var(--tx-card); font-size: var(--tx-size-sm); color: var(--tx-text-2); }
.mkb-perf-bar > span { flex: 1; min-width: 0; }
.mkb-perf-bar .tx-progress { width: 140px; flex: none; }

/* ══ Half-screen responsive layout (700–1149px via CSS @container) ══ */
@container mkb (max-width: 1149px) {
  .mkb-find { width: 168px; }
  .mkb-sub { flex-wrap: wrap; height: auto; min-height: 40px; padding-top: var(--tx-space-1); padding-bottom: var(--tx-space-1); gap: var(--tx-space-2); }
  .mkb-scale { display: none; }
  .mkb-h { gap: var(--tx-space-1-half); }
  .mkb-h .tx-btn > span { white-space: nowrap; }
  .mkb-slot-h { flex-wrap: wrap; height: auto; min-height: 40px; padding-top: var(--tx-space-1); padding-bottom: var(--tx-space-1); }

  /* Four market overviews: 2-tier layout (top: LeftColumn + Lists with bounded scroll so news never overlaps the map; bottom: full-width Map) */
  .mkb-o3 { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); grid-template-rows: auto minmax(360px, 1fr); align-items: start; overflow-y: auto; overflow-x: hidden; }
  .mkb-o3 > section { min-height: 0; min-width: 0; }
  .mkb-o3 > section:nth-child(1) { grid-column: 1; grid-row: 1; align-self: stretch; overflow: hidden; }
  .mkb-o3 > section:nth-child(1) .mkb-focus[data-place="inplace"] { min-height: 440px; max-height: 560px; }
  .mkb-o3 > section:nth-child(1) .mkb-focus[data-place="inplace"] .mkb-f-stats { padding-top: var(--tx-space-2); padding-bottom: var(--tx-space-2); }
  .mkb-o3 > section:nth-child(2) { grid-column: 1 / -1; grid-row: 2; min-height: 360px; align-self: stretch; overflow: hidden; border-left: 0; border-top: var(--tx-hairline) solid var(--tx-line); }
  .mkb-o3 > section:nth-child(3) { grid-column: 2; grid-row: 1; align-self: stretch; overflow: hidden; border-left: var(--tx-hairline) solid var(--tx-line); }
  .mkb-o3 > section:nth-child(3) .mkb-cr-news { max-height: 180px; overflow-y: auto; }
  .mkb-o3 > section:nth-child(3) .mkb-sectors { max-height: 220px; overflow-y: auto; }

  /* Global: 2 columns + on-demand drawer Detail */
  .mkb-pg3 { grid-template-columns: 1fr 1fr; position: relative; }
  .mkb-pg3 > .mkb-focus { position: absolute; top: 0; right: 0; bottom: 0; z-index: 6; width: min(360px, 85%); border-left: var(--tx-hairline) solid var(--tx-line-2); box-shadow: var(--tx-glass-shadow); }

  /* Screener: detail auto-switches to right slide-over drawer */
  .mkb-pg > .mkb-focus { position: absolute; top: 0; right: 0; bottom: 0; z-index: 6; width: min(420px, calc(100cqi - 32px)); border-left: var(--tx-hairline) solid var(--tx-line-2); box-shadow: var(--tx-glass-shadow); }
  .mkb-sc-side { width: 268px; }
  .mkb-sc-side[data-code] { width: 320px; }

  /* CN Sectors & LHB: fluid two-column or stacked */
  .mkb-sx { flex-direction: column; overflow-y: auto; }
  .mkb-sx > .mkb-sx-left, .mkb-sx > .mkb-lhb-left { flex: none; width: 100%; height: 48%; min-height: 240px; }
  .mkb-sx > .mkb-sx-right { flex: 1; min-height: 260px; border-left: 0; border-top: var(--tx-hairline) solid var(--tx-line); }

  /* Data panel: Library/Sources side pane as drawer; Get data stacked */
  .mkb-dp { position: relative; }
  .mkb-dp-side { position: absolute; top: 0; right: 0; bottom: 0; z-index: 6; width: min(400px, calc(100cqi - 32px)); box-shadow: var(--tx-glass-shadow); }
  .mkb-dp-side[data-empty] { display: none; }
  .mkb-dp-get { grid-template-columns: 1fr; overflow-y: auto; }
  .mkb-dp-get > section { flex: none; }
  .mkb-dp-get > section + section { border-left: 0; border-top: var(--tx-hairline) solid var(--tx-line); padding-bottom: var(--tx-space-4); }
  .mkb-dp-list { max-height: 260px; }
}

/* One scroll surface for both the pool and sector tables in a docked A-share overview. */
.mkb-o3 > section.mkb-cn-lists { overflow: auto; contain: size; }
.mkb-cn-lists > * { flex: none; }
.mkb-o3 > section.mkb-cn-lists .mkb-sectors { max-height: none; overflow: visible; }
@container mkb (max-width: 1149px) {
  .mkb-cn-overview { grid-template-rows: minmax(240px, auto) minmax(360px, 1fr); }
}
/* ══ Narrow multi-pane layout (<650px): single-column stack so mover code & price columns never clip or blank ══ */
@container mkb (max-width: 650px) {
  .mkb-o3 { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto auto minmax(320px, auto); }
  .mkb-o3 > section:nth-child(1) { grid-column: 1; grid-row: 1; }
  .mkb-o3 > section:nth-child(3) { grid-column: 1; grid-row: 2; border-left: 0; border-top: var(--tx-hairline) solid var(--tx-line); }
  .mkb-o3 > section:nth-child(2) { grid-column: 1; grid-row: 3; min-height: 320px; }
  .mkb-side.mkb-pool { table-layout: fixed; width: 100%; }
  .mkb-pool th:first-child, .mkb-pool td:first-child { width: auto; min-width: 0; overflow: hidden; }
  .mkb-pool td:nth-child(2) { width: 84px; }
  .mkb-pool th:last-child, .mkb-pool td:last-child { width: 72px; }
  .mkb-pool .mkb-inst { gap: var(--tx-space-1-half); }
  .mkb-pool .mkb-inst[data-sym] b { flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; }
  .mkb-pool .mkb-inst span.mkb-inst-code { flex: 0 0 auto; }
  .mkb-cn-overview > section.mkb-cn-lists { min-height: 240px; }
}
`;
