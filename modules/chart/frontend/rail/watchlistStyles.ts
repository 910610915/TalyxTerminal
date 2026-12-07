/* Styles for Chart's Watchlist rail panel: sortable column headers, inline section editor, section hover actions,
   empty section drop target, native HTML5 drag-and-drop cues, and delete confirmation copy.
   Uses --tx-* design tokens exclusively; appended into modules/chart/frontend/styles.ts. */
export const watchlistStyles = `
.chart-watch-inline-bar { flex: none; display: flex; align-items: center; gap: var(--tx-space-1); padding: var(--tx-space-1) var(--tx-space-1-half); border-bottom: var(--tx-hairline) solid var(--tx-line); }
.chart-watch-inline-bar > .tx-input { flex: 1 1 auto; min-width: 0; height: var(--tx-button-sm); }
.chart-watch-columns .chart-watch-col-btn { height: 20px; min-height: 0; padding: 0 var(--tx-space-half); gap: var(--tx-space-half); border-radius: var(--tx-radius-xs); justify-self: start; justify-content: flex-start; font-size: var(--tx-size-xs); font-weight: var(--tx-weight); color: var(--tx-text-3); }
.chart-watch-columns .chart-watch-col-btn[data-numeric] { justify-self: end; justify-content: flex-end; }
.chart-watch-columns .chart-watch-col-btn[data-sort] { color: var(--tx-text); }
.chart-watch-columns .chart-watch-col-btn .chart-watch-sort-icon { width: 11px; height: 11px; }
.chart-watch-section-row { position: relative; display: flex; align-items: center; min-width: 0; }
.chart-watch-list [role="group"] + [role="group"] > .chart-watch-section-row { border-top: var(--tx-hairline) solid var(--tx-line); }
.chart-watch-section-row > .chart-watch-section { flex: 1 1 auto; min-width: 0; gap: var(--tx-space-1-half); }
.chart-watch-section-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: var(--tx-size-xs); font-weight: var(--tx-weight-medium); color: var(--tx-text-2); }
.chart-watch-section-count { flex: none; font-family: var(--tx-font-mono); font-size: var(--tx-size-xs); letter-spacing: var(--tx-tracking-tight); color: var(--tx-text-4); }
.chart-watch-section-actions { position: absolute; right: var(--tx-space-1); top: 50%; transform: translateY(-50%); display: inline-flex; align-items: center; gap: var(--tx-space-half); opacity: 0; pointer-events: none; transition: opacity var(--tx-fast) var(--tx-ease); }
.chart-watch-section-row:hover > .chart-watch-section-actions, .chart-watch-section-row:focus-within > .chart-watch-section-actions { opacity: 1; pointer-events: auto; background: var(--tx-panel); padding-left: var(--tx-space-1); border-radius: var(--tx-radius-sm); }
.chart-watch-section-edit { flex: 1 1 auto; display: flex; align-items: center; gap: var(--tx-space-1); min-width: 0; padding: var(--tx-space-half) var(--tx-space-1-half); }
.chart-watch-section-edit > .tx-input { flex: 1 1 auto; min-width: 0; height: var(--tx-button-sm); }
.chart-watch-section-empty { display: flex; align-items: center; min-height: 24px; padding: var(--tx-space-half) var(--tx-space-3); font-size: var(--tx-size-xs); color: var(--tx-text-4); }
.chart-watch-item:focus-within > .tx-icon-btn { visibility: visible; }
.chart-watch-item[data-draggable] { cursor: grab; }
.chart-watch-item[data-draggable]:active { cursor: grabbing; }
.chart-watch-item[data-dragging] { opacity: 0.4; }
.chart-watch-item[data-drop="before"] { box-shadow: inset 0 2px 0 var(--tx-ember); }
.chart-watch-item[data-drop="after"] { box-shadow: inset 0 -2px 0 var(--tx-ember); }
.chart-watch-item[data-current][data-drop="before"] { box-shadow: inset 2px 0 0 var(--tx-ember), inset 0 2px 0 var(--tx-ember); }
.chart-watch-item[data-current][data-drop="after"] { box-shadow: inset 2px 0 0 var(--tx-ember), inset 0 -2px 0 var(--tx-ember); }
.chart-watch-section-row[data-drop="into"] { background: var(--tx-ember-wash); box-shadow: inset 0 -2px 0 var(--tx-ember); }
.chart-watch-section-empty[data-drop="into"] { background: var(--tx-ember-wash); color: var(--tx-text); box-shadow: inset 0 0 0 var(--tx-hairline) var(--tx-ember-line); }
.chart-watch-confirm { margin: 0; color: var(--tx-text-2); }
`;
