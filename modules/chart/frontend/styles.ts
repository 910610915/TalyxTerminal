/* Chart panel styles: layout from tokens; colours, type and spacing come from the platform. */
import { watchlistStyles } from "./rail/watchlistStyles";

export const chartStyles = `
.chart-research { position: relative; display: flex; flex-direction: column; width: 100%; height: 100%; min-width: 0; min-height: 0; background: var(--tx-panel); }
.chart-research-head { flex: none; display: flex; align-items: center; justify-content: flex-end; min-height: 30px; padding: 0 var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); background: var(--tx-panel); }
.chart-research-marker-error { flex: none; display: flex; align-items: center; justify-content: space-between; gap: var(--tx-space-2); padding: var(--tx-space-1) var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); color: var(--tx-state-fix); font-size: var(--tx-size-xs); background: var(--tx-panel); }
.chart-research-canvas { flex: 1 1 auto; min-width: 0; min-height: 0; }
.chart-tree-layer-owner { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.chart-panel { display: flex; flex-direction: column; height: 100%; min-height: 0; min-width: 0; overflow: hidden; background: var(--tx-panel); }
.chart-loading { display: flex; align-items: center; justify-content: center; height: 100%; color: var(--tx-text-3); font-size: var(--tx-size-sm); }
.chart-start-body { flex: 1 1 auto; min-height: 0; display: flex; align-items: center; justify-content: center; padding: var(--tx-space-4); }
.chart-start-card { display: flex; flex-direction: column; align-items: center; text-align: center; gap: var(--tx-space-2); max-width: 420px; padding: var(--tx-space-4); border-radius: var(--tx-radius); background: var(--tx-card); border: var(--tx-hairline) solid var(--tx-line); }
.chart-start-icon { width: 24px; height: 24px; color: var(--tx-state-fix); }
.chart-start-title { margin: 0; font-size: var(--tx-size); font-weight: var(--tx-weight-strong); color: var(--tx-text); }
.chart-start-problem { margin: 0; color: var(--tx-text-2); font-size: var(--tx-size-sm); line-height: 1.5; }
.chart-start-actions { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: var(--tx-space-1-half); padding-top: var(--tx-space-1); }
.chart-start-hint { margin: 0; font-size: var(--tx-size-xs); line-height: 1.45; }
.chart-cell > .chart-loading { position: absolute; inset: 0; z-index: 4; background: var(--tx-panel); pointer-events: none; }
/* Background data load (history backfill or series switch): quiet, delayed, click-through pill positioned clear of the top-left legend. */
.chart-cell > .chart-data-loading { position: absolute; bottom: calc(32px + var(--tx-space-2)); left: 50%; transform: translateX(-50%); z-index: 3; display: flex; align-items: center; gap: var(--tx-space-1-half); max-width: calc(100% - var(--tx-space-4) * 2); padding: var(--tx-space-half) var(--tx-space-2); border-radius: var(--tx-radius-pill); background: var(--tx-chart-legend); border: var(--tx-hairline) solid var(--tx-line-2); color: var(--tx-text-2); font-size: var(--tx-size-xs); line-height: 1.2; pointer-events: none; animation: chart-data-loading-in 140ms ease 120ms both; }
@keyframes chart-data-loading-in { from { opacity: 0; } to { opacity: 1; } }
.chart-cell > .chart-data-loading::before { content: ""; flex: none; width: 10px; height: 10px; border-radius: 50%; border: 1.5px solid var(--tx-line-3); border-top-color: var(--tx-ember); animation: chart-data-spin 800ms linear infinite; }
@keyframes chart-data-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .chart-cell > .chart-data-loading::before { animation: none; border-top-color: var(--tx-ember); } }
.chart-cell > .chart-recovery { position: absolute; inset: 0; z-index: 5; display: flex; align-items: center; justify-content: center; padding: var(--tx-space-4); background: var(--tx-panel); pointer-events: auto; }

/* A narrow chart scrolls its bars sideways (wheel, touchpad, or edge chevrons) instead of cutting them off. */
.chart-bar-wrap { flex: none; position: relative; display: flex; align-items: center; min-width: 0; }
.chart-topbar-wrap { height: 38px; border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-bottombar-wrap { height: 32px; border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-topbar, .chart-bottombar { flex: 1 1 auto; min-width: 0; display: flex; align-items: center; gap: var(--tx-space-half); height: 100%; padding: 0 var(--tx-space-1-half); overflow-x: auto; overflow-y: hidden; overscroll-behavior-x: contain; scroll-behavior: smooth; }
.chart-topbar > :not(.chart-tb-spacer), .chart-bottombar > :not(.chart-tb-spacer) { flex: none; }
.chart-bar-scroll { position: absolute; top: 0; bottom: 0; z-index: 2; display: flex; align-items: center; background: var(--tx-panel); }
.chart-bar-scroll-left { left: 0; padding: 0 var(--tx-space-half); border-right: var(--tx-hairline) solid var(--tx-line); }
.chart-bar-scroll-right { right: 0; padding: 0 var(--tx-space-half); border-left: var(--tx-hairline) solid var(--tx-line); }
.chart-bar-scroll-left .tx-icon { transform: rotate(180deg); }
.chart-tb-symbol { font-weight: var(--tx-weight-strong); color: var(--tx-text); }
.chart-tb-divider { flex: none; width: var(--tx-hairline); height: 20px; margin: 0 var(--tx-space-1); background: var(--tx-line); }
.chart-tb-spacer, .chart-dt-spacer { flex: 1 1 auto; }
.chart-clock { font-variant-numeric: tabular-nums; }

.chart-body { flex: 1 1 auto; display: flex; min-height: 0; min-width: 0; overflow: hidden; }
.chart-body > .tx-split { flex: 1 1 auto; min-width: 0; min-height: 0; overflow: hidden; }
.chart-main { position: relative; flex: 1 1 auto; display: flex; flex-direction: column; min-width: 0; min-height: 0; height: 100%; overflow: hidden; }
.chart-main-row { flex: 1 1 auto; display: flex; min-width: 0; min-height: 0; overflow: hidden; }

.chart-bottom { flex: none; display: flex; flex-direction: column; min-height: 0; position: relative; border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-bottom-edge { position: absolute; top: -3px; left: 0; right: 0; height: 6px; cursor: row-resize; z-index: 2; }
.chart-bottom-tabs { flex: none; display: flex; align-items: center; gap: var(--tx-space-half); }
.chart-bottom-toolbar { flex: none; display: flex; align-items: center; gap: var(--tx-space-1); height: 32px; padding: 0 var(--tx-space-1-half); background: var(--tx-panel); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-bottom-body { flex: 1 1 auto; display: flex; flex-direction: column; min-height: 0; background: var(--tx-panel); }
.chart-bottom-body > .tx-empty { margin: auto; }
.chart-bottom-toolbar > .chart-alert-error { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-bottom-title { font-weight: var(--tx-weight-strong); }
.chart-bottom-dirty { width: 6px; height: 6px; border-radius: 50%; background: var(--tx-ember); flex: none; }
.chart-bottom-view { flex: 1 1 auto; min-height: 0; overflow: auto; background: var(--tx-panel); }
.chart-screen-name { width: 160px; }
.chart-screen-conditions { flex: none; display: flex; flex-wrap: wrap; align-items: center; gap: var(--tx-space-1) var(--tx-space-3); padding: 0 var(--tx-space-1-half) var(--tx-space-1); }
.chart-screen-condition { display: flex; align-items: center; gap: var(--tx-space-half); }
.chart-screen-condition > .chart-condition { flex-direction: row; align-items: center; }
.chart-screen-condition .chart-style-row { flex-wrap: nowrap; gap: var(--tx-space-half); }
.chart-bottom-toolbar .tx-select, .chart-screen-condition .tx-select { flex: none; width: auto; max-width: 220px; }
.chart-screen-condition .tx-input, .chart-screen-condition .tx-affix { width: 110px; }
.chart-bottom-toolbar > .chart-muted { white-space: nowrap; }
.chart-screen-row { cursor: pointer; }

.chart-rail { flex: none; display: flex; flex-direction: column; align-items: center; gap: var(--tx-space-1); width: 46px; padding: var(--tx-space-1) 0; border-left: var(--tx-hairline) solid var(--tx-line); }
.chart-rail-panel { display: flex; flex-direction: column; height: 100%; min-height: 0; min-width: 0; }
.chart-rail-head { flex: none; display: flex; align-items: center; gap: var(--tx-space-1); min-height: 38px; padding: 0 var(--tx-space-1-half); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-rail-head-end { margin-left: auto; flex: none; display: inline-flex; align-items: center; }
.chart-rail-title { font-weight: var(--tx-weight-strong); }
.chart-rail-list { flex: 1 1 auto; min-height: 0; overflow: auto; }
.chart-rail-note { padding: var(--tx-space-1-half) var(--tx-space-2); }
.chart-rail-center { display: flex; justify-content: center; }
.chart-watch-empty { display: flex; flex-direction: column; align-items: center; padding-bottom: var(--tx-space-3); }
.chart-watch-list { display: grid; column-gap: var(--tx-space-2); align-content: start; }
.chart-watch-list > *, .chart-watch-list [role="group"] > *, .chart-watch-item > .chart-watch-row { grid-column: 1 / -1; }
.chart-watch-list [role="group"], .chart-watch-item, .chart-watch-row { display: grid; grid-template-columns: subgrid; align-items: center; }
.chart-watch-row { font-variant-numeric: tabular-nums; }
.chart-watch-value { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.chart-watch-columns { position: sticky; top: 0; z-index: 1; background: var(--tx-panel); padding: var(--tx-space-1) var(--tx-space-2); font-size: var(--tx-size-xs); color: var(--tx-text-3); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-watch-columns > span:not(:first-child), .chart-watch-value { text-align: right; }
.chart-watch-item { position: relative; }
.chart-watch-item[data-current] { box-shadow: inset 2px 0 0 var(--tx-ember); }
.chart-watch-item > .tx-icon-btn { position: absolute; right: var(--tx-space-1); visibility: hidden; }
.chart-watch-item:hover > .tx-icon-btn { visibility: visible; }
.chart-watch-symbol { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--tx-text); font-weight: var(--tx-weight-medium); }
.chart-watch-value[data-direction="up"] { color: var(--tx-up); }
.chart-watch-value[data-direction="down"] { color: var(--tx-down); }
.chart-watch-section { width: 100%; }
.chart-watch-details { flex: none; display: flex; flex-direction: column; gap: var(--tx-space-1); padding: var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-watch-details-head { display: flex; flex-direction: column; gap: 2px; }
.chart-watch-details-price { display: flex; flex-wrap: wrap; align-items: baseline; column-gap: var(--tx-space-2); font-variant-numeric: tabular-nums; }
.chart-watch-details-price > .chart-watch-value { overflow: visible; }
.chart-watch-big { font-size: var(--tx-size-num); font-weight: var(--tx-weight-strong); color: var(--tx-text); }
.chart-watch-details-meta { display: flex; flex-wrap: wrap; align-items: center; gap: var(--tx-space-2); font-size: var(--tx-size-sm); color: var(--tx-text-2); }
.chart-alert-item { display: flex; flex-direction: column; gap: 3px; padding: var(--tx-space-1-half) var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-alert-log-item { display: flex; flex-direction: column; gap: 2px; padding: var(--tx-space-1-half) var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-alert-log-name { color: var(--tx-text-2); font-size: var(--tx-size-sm); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-log-detail { color: var(--tx-text-3); font-size: var(--tx-size-xs); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-head { display: flex; align-items: center; gap: var(--tx-space-1-half); min-width: 0; min-height: 22px; }
.chart-alert-sub { display: flex; align-items: baseline; justify-content: space-between; gap: var(--tx-space-2); min-width: 0; }
.chart-alert-msg { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-meta { flex: none; font-size: var(--tx-size-xs); font-variant-numeric: tabular-nums; white-space: nowrap; }
.chart-alert-source { color: var(--tx-state-watch, var(--tx-text-2)); font-size: var(--tx-size-xs); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-reason { font-size: var(--tx-size-xs); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-delivery-fail { font-size: var(--tx-size-xs); }
.chart-alert-outdated-row { display: flex; align-items: center; justify-content: space-between; gap: var(--tx-space-1-half); margin-top: 2px; padding-top: 3px; border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-alert-outdated-label { font-size: var(--tx-size-xs); color: var(--tx-state-watch, var(--tx-ember-text)); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-alert-title { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--tx-text); }
.chart-alert-tags { flex: none; display: inline-flex; gap: var(--tx-space-1); }
.chart-alert-actions { flex: none; display: none; }
.chart-alert-item:hover .chart-alert-tags, .chart-alert-item:focus-within .chart-alert-tags { display: none; }
.chart-alert-item:hover .chart-alert-actions, .chart-alert-item:focus-within .chart-alert-actions { display: inline-flex; }
.chart-alert-time { flex: none; font-variant-numeric: tabular-nums; }
.chart-alert-log-actions { flex: none; display: none; }
.chart-alert-log-item:hover .chart-alert-time, .chart-alert-log-item:focus-within .chart-alert-time { display: none; }
.chart-alert-log-item:hover .chart-alert-log-actions, .chart-alert-log-item:focus-within .chart-alert-log-actions { display: inline-flex; }
.chart-tree-pane { padding: var(--tx-space-2) var(--tx-space-2) var(--tx-space-1); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-tree-row { display: flex; align-items: center; gap: var(--tx-space-2); min-height: 28px; padding: 0 var(--tx-space-2) 0 var(--tx-space-4); color: var(--tx-text); }
.chart-tree-row[data-clickable] { cursor: pointer; }
.chart-tree-row[data-clickable]:hover { background: var(--tx-hover); }
.chart-tree-row[data-selected] { background: var(--tx-ember-select); box-shadow: inset 2px 0 0 var(--tx-ember); }
.chart-tree-row[data-selected]:hover { background: var(--tx-ember-14); }
.chart-tree-row[data-selected] > span:first-child { color: var(--tx-text); font-weight: var(--tx-weight-medium); }
.chart-tree-row > span:first-child { flex: 1 1 auto; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-tree-row[data-hidden] > span:first-child { color: var(--tx-text-3); }
.chart-tree-actions { display: none; }
.chart-tree-row:hover > .chart-tree-actions, .chart-tree-row:focus-within > .chart-tree-actions { display: inline-flex; flex: none; }
.chart-data-row { display: flex; justify-content: space-between; gap: var(--tx-space-2); padding: 2px var(--tx-space-2) 2px var(--tx-space-4); font-variant-numeric: tabular-nums; }
.chart-data-row > span:first-child { color: var(--tx-text-2); }
.chart-drawbar { flex: none; display: flex; flex-direction: column; align-items: center; gap: 2px; width: 46px; padding: var(--tx-space-1) 0; border-right: var(--tx-hairline) solid var(--tx-line); overflow-y: auto; overflow-x: hidden; }
.chart-dt-group { position: relative; display: flex; }
.chart-dt-more { position: absolute; right: -6px; bottom: 0; width: 10px; min-width: 0; height: 14px; padding: 0; opacity: 0; }
.chart-dt-group:hover .chart-dt-more, .chart-dt-more[data-state="open"] { opacity: 1; }
.chart-dt-divider { flex: none; width: 28px; height: var(--tx-hairline); margin: var(--tx-space-1) 0; background: var(--tx-line); }
.chart-dt-menu { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; min-width: 240px; padding: var(--tx-space-1); overflow-y: auto; overflow-x: hidden; }
.chart-dt-menu-title, .chart-layouts-title { padding: var(--tx-space-1) var(--tx-space-2); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-dt-menu .tx-btn { display: flex; align-items: center; gap: var(--tx-space-2); }
.chart-dt-menu kbd { margin-left: auto; }
.chart-dt-row { display: flex; align-items: center; }
.chart-dt-row > .tx-btn { flex: 1 1 auto; }
.chart-dt-row > .tx-icon-btn { visibility: hidden; }
.chart-dt-row:hover > .tx-icon-btn, .chart-dt-row > .tx-icon-btn[data-tone="active"] { visibility: visible; }

/* Floating favorite-tools palette: moved by handle, reordered by dragging a tool sideways. */
.chart-favtools { position: absolute; z-index: 5; display: flex; align-items: center; gap: 2px; padding: 2px var(--tx-space-1) 2px 2px; border-radius: var(--tx-radius-menu); user-select: none; touch-action: none; }
.chart-favtools[data-dragging] { cursor: grabbing; }
.chart-ft-handle { flex: none; display: inline-flex; align-items: center; justify-content: center; width: 14px; height: 24px; cursor: grab; color: var(--tx-text-3); touch-action: none; }
.chart-ft-handle:hover { color: var(--tx-text-2); }
.chart-ft-handle:active { cursor: grabbing; }
.chart-ft-handle svg { width: 14px; height: 14px; }
.chart-ft-tools { display: flex; align-items: center; gap: 1px; }
.chart-ft-slot { display: flex; touch-action: none; }
.chart-ft-slot[data-dragging] { opacity: .55; border-radius: var(--tx-radius-xs); box-shadow: inset 0 0 0 var(--tx-hairline) var(--tx-ember); }

.chart-starlist { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; min-width: 220px; overflow-y: auto; overflow-x: hidden; padding: var(--tx-space-1); }
.chart-starlist-group + .chart-starlist-group { border-top: var(--tx-hairline) solid var(--tx-line); margin-top: var(--tx-space-1); padding-top: var(--tx-space-1); }
.chart-starlist-head { display: flex; align-items: center; gap: var(--tx-space-1-half); }
.chart-starlist-head-name { margin-right: auto; }
.chart-starlist-head-meta { font-size: var(--tx-size-xs); color: var(--tx-text-3); font-weight: var(--tx-weight); white-space: nowrap; }
.chart-starlist-row { display: flex; align-items: center; gap: 2px; }
.chart-starlist-row > .tx-btn { flex: 1 1 auto; display: flex; align-items: center; gap: var(--tx-space-2); }
.chart-starlist-row > .tx-icon-btn { visibility: hidden; flex: none; }
.chart-starlist-row:hover > .tx-icon-btn,
.chart-starlist-row:focus-within > .tx-icon-btn,
.chart-starlist-row[data-starred="true"] > .chart-starlist-star { visibility: visible; }
.chart-starlist-star { background: transparent; color: var(--tx-text-3); }
.chart-starlist-star:hover { color: var(--tx-ember); }
.chart-starlist-row[data-starred="true"] > .chart-starlist-star { background: transparent; color: var(--tx-ember); }
.chart-starlist-row[data-starred="true"] > .chart-starlist-star:hover { background: var(--tx-hover); }
.chart-starlist-row[data-starred="true"] > .chart-starlist-star .tx-icon { fill: currentColor; }
.chart-starlist-remove { color: var(--tx-text-3); }
.chart-starlist-remove:hover { color: var(--tx-text); }
.chart-starlist-row[data-disabled="true"] { cursor: not-allowed; }
.chart-starlist-row[data-disabled="true"] .chart-starlist-label,
.chart-starlist-row[data-disabled="true"] svg { color: var(--tx-text-3); opacity: 0.65; }
.chart-starlist-label { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-starlist-hint { margin-left: auto; font-size: var(--tx-size-xs); color: var(--tx-text-3); font-variant-numeric: tabular-nums; white-space: nowrap; }
.chart-starlist-tip { display: inline-flex; }
.chart-tf-pop { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; min-width: 248px; overflow: hidden; }
.chart-tf-custom { flex: none; display: flex; flex-direction: column; gap: var(--tx-space-1); padding: var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-tf-custom-title { font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-tf-custom-row { display: flex; align-items: center; gap: var(--tx-space-1); }
.chart-tf-custom-num { width: 64px; flex: none; }
.chart-tf-custom-unit { flex: 1 1 auto; min-width: 88px; }
.chart-tf-custom-err { font-size: var(--tx-size-xs); color: var(--tx-state-fix); }

.chart-search { height: min(560px, 70vh); display: flex; flex-direction: column; min-height: 0; }
.chart-library { display: flex; flex-direction: column; gap: var(--tx-space-2); height: min(560px, 70vh); min-height: 0; }
.chart-library-body { flex: 1 1 auto; display: flex; min-height: 0; border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-library-nav { flex: none; display: flex; flex-direction: column; width: 200px; padding: var(--tx-space-1) 0; overflow: auto; border-right: var(--tx-hairline) solid var(--tx-line); }
.chart-library-nav-foot { margin-top: auto; padding-top: var(--tx-space-1); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-library-sub { padding-left: var(--tx-space-4); }
.chart-library-list { flex: 1 1 auto; overflow: auto; padding: var(--tx-space-1) 0; }
.chart-library-row { display: flex; align-items: center; }
.chart-library-row > .tx-btn { flex: 1 1 auto; display: flex; justify-content: space-between; gap: var(--tx-space-2); }
.chart-library-row > .tx-icon-btn { visibility: hidden; }
.chart-library-row:hover > .tx-icon-btn, .chart-library-row:focus-within > .tx-icon-btn, .chart-library-row > .tx-icon-btn[data-tone="active"] { visibility: visible; }
.chart-dialog-body { display: flex; flex-direction: column; gap: var(--tx-space-3); }
.chart-dialog-body p { margin: 0; }
.chart-library-error { flex: 1 1 0; min-width: 0; text-align: right; color: var(--tx-state-fix); font-size: var(--tx-size-xs); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-library-name { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-library-meta { flex: none; font-size: var(--tx-size-xs); color: var(--tx-text-3); white-space: nowrap; }
.chart-library-empty-actions { display: flex; flex-wrap: wrap; justify-content: center; gap: var(--tx-space-1-half); }

.chart-layouts { display: flex; flex-direction: column; gap: 2px; padding: var(--tx-space-1-half); }
.chart-layouts-row { display: flex; align-items: center; gap: 2px; }
.chart-layouts-count { width: 16px; text-align: center; font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-layout-picture { display: grid; gap: 1px; width: 20px; height: 16px; }
.chart-layout-picture > span { border: var(--tx-hairline) solid currentColor; border-radius: 1px; }
.chart-layouts-sync { display: flex; flex-direction: column; gap: var(--tx-space-1); margin-top: var(--tx-space-1); padding-top: var(--tx-space-1); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-form { display: flex; flex-direction: column; gap: var(--tx-space-2); padding-top: var(--tx-space-2); }
.chart-form > * { flex: none; }
.chart-settings-form { min-width: min(380px, 100%); padding-bottom: var(--tx-space-2); }
.chart-alert-form { padding-bottom: var(--tx-space-2); }
.chart-sound-row { display: flex; align-items: center; gap: var(--tx-space-1-half); flex-wrap: nowrap; min-width: 0; }
.chart-sound-row > .tx-select { flex: 1 1 auto; min-width: 0; width: auto; }
.chart-sound-row > .tx-btn, .chart-sound-row > .tx-icon-btn { flex: none; }
.chart-sound-duration-row { display: flex; align-items: center; gap: var(--tx-space-1-half); flex-wrap: nowrap; min-width: 0; }
.chart-sound-duration-row > .tx-select { flex: 1 1 auto; min-width: 0; width: auto; }
.chart-sound-duration-row > .tx-affix { flex: none; width: 84px; }
.chart-basis-group { display: inline-flex; align-items: center; gap: 2px; }
.chart-basis-tag { display: inline-flex; align-items: center; padding: 0 5px; border-radius: var(--tx-radius-xs); background: var(--tx-raised); border: var(--tx-hairline) solid var(--tx-line); font-size: var(--tx-size-xs); color: var(--tx-text-2); }
.chart-settings { display: flex; gap: var(--tx-space-3); min-height: 300px; }
.chart-settings-nav { flex: none; display: flex; flex-direction: column; gap: 2px; width: 150px; padding-right: var(--tx-space-2); border-right: var(--tx-hairline) solid var(--tx-line); }
.chart-settings-nav > .tx-btn { justify-content: flex-start; }
.chart-settings-page { flex: 1 1 auto; min-width: 280px; padding-top: 0; }
.chart-settings-group { padding-top: var(--tx-space-1); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-style-row { display: flex; align-items: center; gap: var(--tx-space-2); flex-wrap: wrap; }
.chart-levels { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--tx-space-1) var(--tx-space-3); }
.chart-condition { display: flex; flex-direction: column; gap: var(--tx-space-1); }
.chart-operator-trigger { width: 100%; justify-content: space-between; }
.chart-operator-picker { display: flex; flex-direction: column; width: min(280px, 85vw); max-height: min(440px, var(--radix-popover-content-available-height)); }
.chart-operator-choices { min-height: 0; overflow-y: auto; }
.chart-operator-choices .tx-menu-item { width: 100%; justify-content: space-between; border: 0; background: transparent; color: inherit; font: inherit; cursor: pointer; }
.chart-operator-choices .tx-menu-item:is(:hover, :focus-visible) { background: var(--tx-hover); }
.chart-operator-choices .tx-menu-item:focus-visible { outline-offset: -2px; }
.chart-operator-help { flex: none; min-height: 4.5em; padding: var(--tx-space-2); border-top: 1px solid var(--tx-line); line-height: 1.5; }
.chart-message-field { display: flex; flex-direction: column; gap: var(--tx-space-1); width: 100%; }
.chart-placeholder-bar { display: flex; align-items: center; }
.tx-popover.chart-placeholder-pop { display: flex; flex-direction: column; overflow: hidden; padding: 0; }
.chart-placeholder-menu { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; gap: var(--tx-space-1); min-width: min(280px, 100%); overflow-y: auto; overflow-x: hidden; padding: var(--tx-space-1-half); }
.chart-placeholder-group { display: flex; flex-direction: column; gap: 1px; }
.chart-placeholder-head { padding: var(--tx-space-half) var(--tx-space-2); font-size: var(--tx-size-xs); line-height: 1.25; color: var(--tx-text-3); font-weight: var(--tx-weight-medium); }
.chart-placeholder-row { display: flex; align-items: center; gap: var(--tx-space-1); }
.chart-placeholder-menu .chart-placeholder-row > .chart-placeholder-btn { flex: 1 1 auto; justify-content: space-between; gap: var(--tx-space-2); min-width: 0; height: auto; min-height: var(--tx-button-sm); padding: var(--tx-space-half) var(--tx-space-2); }
.chart-placeholder-label { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-placeholder-code { font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); color: var(--tx-text-3); flex: none; }
.chart-placeholder-alt { flex: none; padding: 0 var(--tx-space-1-half); font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-alert-recovering { animation: chart-alert-delay 3s step-end; }
@keyframes chart-alert-delay { from { visibility: hidden; } to { visibility: visible; } }
.chart-alert-error { color: var(--tx-state-fix); font-size: var(--tx-size-sm); }
.chart-alert-footer-error { flex: 1 1 auto; min-width: 0; }
.chart-alert-delete[data-variant="quiet"] { color: var(--tx-state-fix); }
.chart-rail-panel > .chart-rail-note { flex: none; margin: 0; }
.chart-muted { color: var(--tx-text-3); font-size: var(--tx-size-sm); }

.chart-grid { position: relative; flex: 1 1 auto; display: grid; min-width: 0; gap: var(--tx-hairline); min-height: 0; background: var(--tx-line); }
.chart-grid-cell { position: relative; min-width: 0; min-height: 0; overflow: hidden; background: var(--tx-panel); }
.chart-grid-resizer { position: absolute; z-index: 4; touch-action: none; background: var(--tx-clear); }
.chart-grid-resizer::after { content: ""; position: absolute; background: var(--tx-clear); transition: background 120ms ease; }
.chart-grid-resizer[data-axis="col"] { width: 6px; transform: translateX(-50%); cursor: col-resize; }
.chart-grid-resizer[data-axis="col"]::after { top: 0; bottom: 0; left: 50%; width: 2px; transform: translateX(-50%); }
.chart-grid-resizer[data-axis="row"] { height: 6px; transform: translateY(-50%); cursor: row-resize; }
.chart-grid-resizer[data-axis="row"]::after { left: 0; right: 0; top: 50%; height: 2px; transform: translateY(-50%); }
.chart-grid-resizer:hover::after, .chart-grid-resizer[data-dragging="true"]::after { background: var(--tx-ember); }
.chart-cell { position: absolute; inset: 0; }
.chart-price-plus { position: absolute; top: 0; z-index: 3; will-change: transform; transform: translate3d(35%, -50%, 0); border-radius: var(--tx-radius-xs); background: var(--tx-raised); box-shadow: 0 0 0 var(--tx-hairline) var(--tx-line-2); }
.chart-price-plus[data-side="left"] { transform: translate3d(-35%, -50%, 0); }
.chart-price-plus > .tx-icon-btn { width: 18px; height: 18px; border-radius: var(--tx-radius-xs); }
.chart-alert-actions-layer { position: absolute; inset: 0; z-index: 3; pointer-events: none; }
.chart-alert-actions-layer > .chart-alert-line-action { position: absolute; visibility: hidden; pointer-events: none; width: 18px; height: 18px; padding: 0; transform: translateY(-50%); border-radius: var(--tx-radius-xs); color: var(--tx-text-2); }
.chart-replay-pick { position: absolute; inset: 0; z-index: 4; cursor: crosshair; }
.chart-replay-line { position: absolute; top: 0; bottom: 0; width: 1px; background: var(--tx-series-1); pointer-events: none; }
.chart-replay-shade { position: absolute; top: 0; bottom: 0; right: 0; background: var(--tx-black-25); pointer-events: none; }
.chart-replay-bar { position: absolute; z-index: 5; display: flex; align-items: center; gap: var(--tx-space-half); padding: var(--tx-space-1) var(--tx-space-1-half); border-radius: var(--tx-radius-menu); white-space: nowrap; user-select: none; touch-action: none; }
.chart-replay-bar:not([data-positioned]) { bottom: calc(28px + var(--tx-space-2)); left: 50%; transform: translateX(-50%); }
.chart-replay-bar[data-dragging] { cursor: grabbing; }
.chart-replay-handle { flex: none; display: inline-flex; align-items: center; justify-content: center; width: 12px; height: var(--tx-button-sm); margin-right: var(--tx-space-half); cursor: grab; touch-action: none; }
.chart-replay-handle::before { content: ""; width: 3px; height: 14px; border-radius: var(--tx-radius-pill); background: var(--tx-line-3); transition: background var(--tx-fast) var(--tx-ease); }
.chart-replay-handle:hover::before { background: var(--tx-text-2); }
.chart-replay-handle:active { cursor: grabbing; }
.chart-replay-handle:active::before { background: var(--tx-text); }
.chart-replay-sep { flex: none; width: var(--tx-hairline); height: 16px; margin: 0 var(--tx-space-half); background: var(--tx-line); }
.chart-replay-bar .chart-replay-icon-btn { width: var(--tx-button-sm); height: var(--tx-button-sm); padding: 0; }
.chart-replay-bar .chart-replay-icon-btn.chart-replay-icon-btn > svg, .chart-replay-bar .chart-replay-exit.chart-replay-exit > svg { width: var(--tx-icon-sm); height: var(--tx-icon-sm); }
.chart-replay-bar .chart-replay-pick-btn[aria-pressed="true"] { background: var(--tx-ember-select); color: var(--tx-ember); }
.chart-replay-bar .chart-replay-pick-btn[aria-pressed="true"]:hover { background: var(--tx-ember-14); color: var(--tx-ember); }
.chart-replay-bar .chart-replay-speed { padding: 0 var(--tx-space-1-half); font-variant-numeric: tabular-nums; }
.chart-replay-bar .chart-replay-exit { padding: 0 var(--tx-space-1-half); }
.chart-replay-end { padding: 0 var(--tx-space-1); font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-panel-note { margin: 0; padding: var(--tx-space-1) var(--tx-space-3); }
.chart-panel-note-row { display: flex; align-items: center; gap: var(--tx-space-2); flex-wrap: wrap; }
.chart-settings-note { display: flex; flex-direction: column; align-items: flex-start; gap: var(--tx-space-2); }
.chart-drawing-bar { position: absolute; bottom: var(--tx-space-2); left: 50%; transform: translateX(-50%); z-index: 3; display: flex; align-items: center; gap: var(--tx-space-1); padding: var(--tx-space-1); border-radius: var(--tx-radius-menu); }
.chart-jump-latest { position: absolute; right: calc(var(--chart-scale-right, 64px) + var(--tx-space-2)); bottom: calc(28px + var(--tx-space-2)); z-index: 3; }
.chart-jump-latest-btn { width: 28px; height: 28px; padding: 0; justify-content: center; border-radius: var(--tx-radius-pill); }
.chart-cell[data-active="true"]::after { content: ""; position: absolute; inset: 0; border: var(--tx-hairline) solid var(--tx-ember); pointer-events: none; z-index: 3; }
.chart-canvas { position: absolute; inset: 0; outline: none; }

.chart-legend { position: absolute; top: var(--tx-space-1-half); left: calc(var(--tx-space-2) + var(--chart-scale-left, 0px)); z-index: 2; display: flex; flex-direction: column; gap: 2px; max-width: calc(100% - 96px); overflow-y: auto; overflow-x: hidden; font-size: var(--tx-size-sm); color: var(--tx-text-2); pointer-events: none; }
.chart-legend-main, .chart-legend-indicator { text-shadow: 0 1px 2px var(--tx-bg); }
.chart-legend-main .chart-legend-head .chart-legend-title-btn { padding: 0; min-height: 0; height: auto; font-weight: var(--tx-weight-medium); color: var(--tx-text); text-align: left; }
.chart-legend-main .chart-legend-head .chart-legend-title-btn:hover { text-decoration: underline; }
.chart-conn-pop { display: flex; flex-direction: column; gap: var(--tx-space-1); min-width: 240px; padding: var(--tx-space-2); font-size: var(--tx-size-sm); }
.chart-conn-row { display: flex; justify-content: space-between; gap: var(--tx-space-3); font-variant-numeric: tabular-nums; }
.chart-conn-row > span:first-child { color: var(--tx-text-3); }
.chart-conn-issue { color: var(--tx-state-fix); padding-top: var(--tx-space-1); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-conn-hint { color: var(--tx-text-3); font-size: var(--tx-size-xs); padding-top: var(--tx-space-1); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-conn-actions { display: flex; justify-content: flex-end; padding-top: var(--tx-space-1); }
.chart-legend-row { display: flex; align-items: center; gap: var(--tx-space-2); min-width: 0; white-space: nowrap; }
.chart-legend-row :is(button, a, .chart-legend-actions) { pointer-events: auto; }
/* A legend line that keeps to its pane: parts that don't fit wrap onto a second line that is cut off. */
.chart-legend-fit { flex-wrap: wrap; align-content: flex-start; height: 26px; overflow: hidden; }
.chart-legend-fit > * { height: 26px; display: inline-flex; align-items: center; }
.chart-legend-head { display: inline-flex; align-items: center; gap: var(--tx-space-2); min-width: 0; max-width: 100%; }
.chart-legend-title, .chart-legend-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.chart-legend-title { color: var(--tx-text); font-weight: var(--tx-weight-medium); }
.chart-legend-values { display: flex; gap: var(--tx-space-2); font-variant-numeric: tabular-nums; flex: none; white-space: nowrap; }
.chart-legend-values > span { flex: none; white-space: nowrap; }
.chart-legend-values[data-direction="up"] { color: var(--tx-up); }
.chart-legend-values[data-direction="down"] { color: var(--tx-down); }
.chart-legend-key { margin-right: 2px; color: var(--tx-text-3); }
.chart-data-state { color: var(--tx-text-3); }
.chart-data-stale { color: var(--tx-state-fix); font-size: var(--tx-size-sm); }
.chart-data-state[data-state="failed"] { color: var(--tx-state-fix); }
/* A row with hover actions takes the pointer over its whole width, gaps included: otherwise the pointer leaves the row
   between the name and the actions that appear after it, and they go before it gets there (a row without values). */
.chart-legend-indicator { align-self: flex-start; max-width: 100%; box-sizing: border-box; flex-wrap: nowrap; padding: 0 var(--tx-space-1-half); border-radius: var(--tx-radius-sm); pointer-events: auto; font-variant-numeric: tabular-nums; }
.chart-legend-indicator > .chart-legend-head { flex: 0 1 auto; min-width: 0; }
.chart-legend-indicator > .chart-legend-actions { flex: none; }
.chart-legend-indicator > .chart-legend-values { flex: 0 0 auto; overflow: visible; white-space: nowrap; }
.chart-pane-legend .chart-legend-indicator { background: var(--tx-chart-legend); }
.chart-legend-indicator[data-hidden="true"] { color: var(--tx-text-4); }
.chart-legend-name { color: var(--tx-text-2); }
.chart-legend-main > .chart-legend-head { pointer-events: auto; }
.chart-legend-refresh { display: none; }
.chart-legend-main:hover .chart-legend-refresh, .chart-legend-main:has(:focus-visible) .chart-legend-refresh, .chart-legend-refresh[data-always="true"] { display: inline-flex; }
.chart-legend-indicator:has(> .chart-legend-error-wrap) > .chart-legend-head { flex: 0 0 auto; max-width: 45%; }
.chart-legend-error-wrap { display: inline-flex; align-items: center; gap: 2px; flex: 0 1 auto; min-width: 0; }
.chart-legend-error-wrap > button { flex: none; }
.chart-legend-error { flex: 0 1 auto; min-width: 0; color: var(--tx-state-fix); overflow: hidden; text-overflow: ellipsis; }
.chart-legend-fit > .chart-legend-actions { display: none; gap: 2px; }
.chart-legend-row:hover > .chart-legend-actions, .chart-legend-row[data-hovered="true"] > .chart-legend-actions, .chart-legend-row:has(:focus-visible) > .chart-legend-actions, .chart-legend-row:has([data-state="open"], [aria-expanded="true"]) > .chart-legend-actions { display: inline-flex; }
.chart-legend-toggle { pointer-events: auto; }
.chart-rail-divider { width: 18px; height: var(--tx-hairline); background: var(--tx-line); margin: var(--tx-space-1) auto; }
.chart-rail-slot { display: inline-flex; }
.chart-rail-glyph { width: 32px; height: 32px; padding: 0; justify-content: center; }
.chart-dom-panel { position: relative; z-index: 4; flex: none; display: flex; flex-direction: column; width: clamp(180px, 24vw, 248px); min-width: 180px; max-width: 272px; height: 100%; min-height: 0; background: var(--tx-panel); border-left: var(--tx-hairline) solid var(--tx-line); font-variant-numeric: tabular-nums; }
.chart-dom-head { flex: none; display: flex; align-items: center; gap: var(--tx-space-1); min-height: 36px; padding: 0 var(--tx-space-2); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-dom-symbol { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.chart-dom-state { flex: 1 1 auto; display: flex; align-items: center; justify-content: center; padding: var(--tx-space-3); text-align: center; }
.chart-dom-cols { flex: none; display: grid; grid-template-columns: minmax(0, 1fr) 60px 62px; gap: var(--tx-space-1-half); padding: var(--tx-space-1) var(--tx-space-2); font-size: var(--tx-size-xs); color: var(--tx-text-3); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-dom-cols > span:not(:first-child) { text-align: right; }
.chart-dom-body { flex: 1 1 auto; display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
.chart-dom-side { flex: 1 1 0; display: flex; flex-direction: column; min-height: 0; overflow: hidden; }
.chart-dom-asks { justify-content: flex-end; }
.chart-dom-bids { justify-content: flex-start; }
.chart-dom-row { position: relative; flex: none; display: grid; grid-template-columns: minmax(0, 1fr) 60px 62px; align-items: center; gap: var(--tx-space-1-half); height: 20px; padding: 0 var(--tx-space-2); font-size: var(--tx-size-xs); font-family: var(--tx-font-mono); overflow: hidden; }
.chart-dom-bar { position: absolute; top: 1px; bottom: 1px; right: 0; z-index: 0; opacity: 0.13; pointer-events: none; border-radius: 2px 0 0 2px; }
.chart-dom-row[data-side="ask"] > .chart-dom-bar { background: var(--tx-down); }
.chart-dom-row[data-side="bid"] > .chart-dom-bar { background: var(--tx-up); }
.chart-dom-row[data-side="ask"] > .chart-dom-price { color: var(--tx-down); }
.chart-dom-row[data-side="bid"] > .chart-dom-price { color: var(--tx-up); }
.chart-dom-price, .chart-dom-qty, .chart-dom-cum { position: relative; z-index: 1; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.chart-dom-qty, .chart-dom-cum { text-align: right; }
.chart-dom-qty { color: var(--tx-text); }
.chart-dom-cum { color: var(--tx-text-2); }
.chart-dom-mid { flex: none; display: flex; align-items: center; justify-content: space-between; gap: var(--tx-space-1); height: 30px; padding: 0 var(--tx-space-2); background: var(--tx-raised); border-top: var(--tx-hairline) solid var(--tx-line); border-bottom: var(--tx-hairline) solid var(--tx-line); font-family: var(--tx-font-mono); }
.chart-dom-last { font-size: var(--tx-size-sm); font-weight: var(--tx-weight-strong); color: var(--tx-text); }
.chart-dom-spread { font-size: var(--tx-size-xs); color: var(--tx-text-3); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chart-dom-banner { flex: none; padding: var(--tx-space-1) var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); font-size: var(--tx-size-xs); }
.chart-dom-foot { flex: none; display: flex; flex-direction: column; gap: var(--tx-space-1); padding: var(--tx-space-1-half) var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-dom-pressure-labels { display: flex; justify-content: space-between; gap: var(--tx-space-1); font-size: var(--tx-size-xs); }
.chart-dom-bid-label { color: var(--tx-up); }
.chart-dom-ask-label { color: var(--tx-down); }
.chart-dom-pressure-track { display: flex; height: 5px; border-radius: var(--tx-radius-xs); overflow: hidden; background: var(--tx-line); }
.chart-dom-pressure-bid { background: var(--tx-up); }
.chart-dom-pressure-ask { background: var(--tx-down); }
.chart-cell-lock-badge { position: absolute; top: 6px; right: 68px; z-index: 3; display: inline-flex; align-items: center; justify-content: center; width: 20px; height: 20px; border-radius: var(--tx-radius-sm); background: var(--tx-raised); border: var(--tx-hairline) solid var(--tx-line); color: var(--tx-text-2); pointer-events: none; }
.chart-fp-pop { min-width: 248px; padding: var(--tx-space-2); }
.chart-fp-note, .chart-of-note { font-size: var(--tx-size-xs); }
.chart-event-card { position: absolute; z-index: 6; max-width: calc(100% - 16px); overflow-y: auto; background: var(--tx-card); border: var(--tx-hairline) solid var(--tx-line); border-radius: var(--tx-radius); box-shadow: var(--tx-glass-shadow); padding: var(--tx-space-2); color: var(--tx-text); font-size: var(--tx-size-sm); pointer-events: auto; }
.chart-event-head { display: flex; align-items: center; gap: var(--tx-space-1-half); margin-bottom: var(--tx-space-1-half); }
.chart-event-mark { display: inline-flex; align-items: center; justify-content: center; width: 18px; height: 18px; border-radius: 50%; font-size: 10px; font-weight: var(--tx-weight-strong); border: 1px solid var(--tx-ember); color: var(--tx-ember); }
.chart-event-mark[data-mark="D"] { border-color: var(--tx-up); color: var(--tx-up); }
.chart-event-mark[data-mark="M"] { border-color: var(--tx-down); color: var(--tx-down); }
.chart-event-badge-title { font-weight: var(--tx-weight-medium); }
.chart-event-section { display: flex; flex-direction: column; gap: var(--tx-space-1); }
.chart-event-section + .chart-event-section { margin-top: var(--tx-space-2); padding-top: var(--tx-space-2); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-event-title { font-weight: var(--tx-weight-medium); line-height: 1.35; }
.chart-event-meta { display: flex; align-items: center; gap: 4px; color: var(--tx-text-3); font-size: var(--tx-size-xs); }
.chart-event-grid { display: grid; grid-template-columns: auto 1fr; gap: 4px var(--tx-space-3); font-variant-numeric: tabular-nums; }
.chart-event-grid > span:nth-child(odd) { color: var(--tx-text-3); }
.chart-event-grid > span:nth-child(even) { text-align: right; color: var(--tx-text); }
.chart-event-actions { display: flex; justify-content: flex-end; margin-top: var(--tx-space-1); }
.chart-event-list { display: flex; flex-direction: column; gap: 2px; overflow-y: auto; }
.chart-event-item { flex-direction: column; align-items: flex-start; gap: 2px; padding: 5px 6px; }
.chart-event-item-title { font-size: var(--tx-size-sm); line-height: 1.3; }
.chart-event-reader { display: flex; flex-direction: column; gap: var(--tx-space-1); }
.chart-event-body { max-height: 220px; overflow-y: auto; white-space: pre-wrap; line-height: 1.45; color: var(--tx-text-2); padding-top: var(--tx-space-1); border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-event-summary { color: var(--tx-text-2); line-height: 1.4; }
.chart-event-link { font-size: var(--tx-size-xs); color: var(--tx-ember-text); text-decoration: none; }
.chart-event-link:hover { text-decoration: underline; }
.chart-signal-empty { display: flex; align-items: center; justify-content: space-between; gap: var(--tx-space-2); min-width: 0; }
.chart-legend-signal-prompt { padding: 0; min-height: 0; height: auto; font-size: var(--tx-size-xs); color: var(--tx-text-3); }
.chart-legend-signal-prompt:hover { color: var(--tx-text-2); text-decoration: underline; }
.chart-label-tooltip { position: absolute; z-index: 6; overflow: hidden; padding: var(--tx-space-1-half) var(--tx-space-2); border-radius: var(--tx-radius); color: var(--tx-text); font-size: var(--tx-size-xs); line-height: 1.45; pointer-events: none; }
.chart-label-tooltip-body { white-space: pre-wrap; word-break: break-word; font-variant-numeric: tabular-nums; }
.chart-label-tooltip-more { margin-top: var(--tx-space-half); padding-top: var(--tx-space-half); border-top: var(--tx-hairline) solid var(--tx-line); color: var(--tx-text-3); font-size: var(--tx-size-xs); }
` + watchlistStyles;
