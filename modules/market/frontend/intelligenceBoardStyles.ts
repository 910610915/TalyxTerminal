export const intelligenceBoardStyles = `
.mi-board {container: intelligence / inline-size; background:var(--tx-bg); font-variant-numeric:tabular-nums}
.mi-board .mi-toolbar {z-index:2;border-bottom:1px solid var(--tx-line)}
.mi-board .mi-content {max-width:1240px;margin:auto;padding:clamp(12px,2.5cqw,32px);display:grid;gap:16px}
.mi-board .mi-block {min-width:0;padding:clamp(14px,1.8cqw,24px);background:var(--tx-panel);border:1px solid var(--tx-line);border-radius:var(--tx-radius-lg,10px)}
.mi-block>header,.mi-board .mi-stock-head {padding:0 0 16px}
.mi-board h3 {font-size:clamp(15px,1.4cqw,19px);font-weight:600;line-height:1.4}
.mi-block header small,.mi-muted,.mi-time,.mi-code,.mi-legend,.mi-board figcaption {color:var(--tx-text-3)}
.mi-block header small,.mi-code {display:block;margin-top:4px}
.mi-board .mi-notice {color:var(--tx-text-2);border-left:2px solid var(--tx-ember);padding-left:8px}
.mi-board button.mi-stock-link,.mi-board a {background:none;border:none;font:inherit;color:inherit;padding:0;text-align:left;cursor:pointer}
.mi-board button.mi-stock-link:hover,.mi-board a:hover {text-decoration:underline}
.mi-rank-row {display:grid;grid-template-columns:3em minmax(0,1fr) minmax(90px,.75fr) minmax(95px,.7fr);align-items:center;gap:12px;min-height:40px;padding:5px 0;border-bottom:1px solid var(--tx-line)}
.mi-rank-row>* {min-width:0;overflow-wrap:anywhere}.mi-rank-row>:nth-child(n+3) {text-align:right}
.mi-board .mi-legend {font-size:var(--tx-size-xs);min-height:28px}
.mi-percent {position:relative;padding:5px 6px}
.mi-percent i {position:absolute;inset:0 0 0 auto;background:currentColor;opacity:.12;border-radius:2px}
.mi-percent b {position:relative}
.mi-news-layout {display:grid;grid-template-columns:minmax(230px,.85fr) minmax(320px,1.6fr);gap:14px;align-items:start}
.mi-news-layout>div {display:grid;gap:14px}
.mi-topic {display:grid;grid-template-columns:2.2em 1fr;align-items:baseline;padding:10px 0;border-top:1px solid var(--tx-line)}
.mi-topic>small {color:var(--tx-text-3)}.mi-topic details {margin-top:4px;color:var(--tx-text-2)}
.mi-story {border-top:1px solid var(--tx-line);padding:13px 0;display:grid;gap:5px}
.mi-story strong {font-weight:500;line-height:1.5}.mi-time {font-size:var(--tx-size-xs)}
.mi-leaders,.mi-horizons {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-bottom:14px}
.mi-leaders>button {display:grid;gap:6px;align-content:start;text-align:left;color:var(--tx-text);font:inherit;background:var(--tx-bg);border:1px solid var(--tx-line);border-radius:7px;padding:14px;cursor:pointer}
.mi-leaders>button:hover {border-color:var(--tx-text-3)}
.mi-leaders>button b,.mi-flow-stat b {font-size:clamp(18px,2.2cqw,29px);font-weight:550;letter-spacing:-.04em}
.mi-leaders strong {font-size:var(--tx-size)}
.mi-board form {padding:0}.mi-board form label {display:flex;align-items:center;gap:8px;white-space:nowrap;max-width:100%}.mi-board form input {width:clamp(110px,20cqw,185px)}
.mi-board .mi-stock-head {font-size:16px;padding-bottom:10px}
.mi-detail-actions {display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap}
.mi-flow-layout {display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px;align-items:start}
.mi-flow-stat {display:flex;align-items:baseline;gap:12px;flex-wrap:wrap}.mi-horizons {grid-template-columns:repeat(4,minmax(0,1fr));gap:6px;margin:0}
.mi-horizons>* {display:grid;gap:5px}.mi-plot {position:relative;display:grid;grid-template-columns:auto minmax(0,1fr);gap:4px 8px;margin:20px 0 14px}
.mi-plot svg {display:block;width:100%;height:140px;overflow:visible}
.mi-plot path {fill:none;vector-effect:non-scaling-stroke}
.mi-axis,.mi-plot figcaption {display:flex;justify-content:space-between}.mi-axis {flex-direction:column;padding:5px 0;align-items:flex-end}
.mi-plot figcaption {grid-column:2;font-size:var(--tx-size-xs)}.mi-grid {stroke:var(--tx-line);stroke-dasharray:3 4}.mi-zero {stroke:var(--tx-text-3);opacity:.5}.mi-line {stroke:var(--tx-ember);stroke-width:1.7}
.mi-board summary {cursor:pointer;color:var(--tx-text-2)}
.mi-ledger {border-top:1px solid var(--tx-line);padding-top:10px}.mi-ledger-row {display:flex;gap:8px;padding:6px 0;border-bottom:1px solid var(--tx-line)}
.mi-ledger-row>* {flex:1;text-align:right}.mi-ledger-row>:first-child {text-align:left;flex:1.5}
@container intelligence (max-width:740px) {.mi-flow-layout,.mi-news-layout {grid-template-columns:1fr}.mi-news-layout>div {grid-template-columns:repeat(2,minmax(0,1fr))}}
@container intelligence (max-width:480px) {.mi-news-layout>div,.mi-leaders {grid-template-columns:1fr}.mi-leaders>button {grid-template-columns:1fr auto;align-items:baseline}.mi-leaders>button>small:first-child {grid-column:1/-1}
.mi-rank-row {grid-template-columns:2em minmax(0,1fr) minmax(54px,.7fr) minmax(54px,.7fr);gap:5px}.mi-horizons {grid-template-columns:1fr 1fr}.mi-content .mi-block{padding:12px}}
.mi-board .mf-content {max-width:2400px;min-width:0}
.mf-page,.mf-news-grid,.mf-buy-grid,.mf-flow-summary,.mf-filters {display:grid;gap:16px;min-width:0}
.mf-page>*,.mf-news-grid>*,.mf-buy-grid>*,.mf-flow-summary>* {min-width:0}
.mi-board .mf-heading {display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:0}
.mf-heading h1 {margin:0;font-size:clamp(24px,2.5cqw,38px);line-height:1.25;letter-spacing:-.035em}
.mf-news-grid,.mf-buy-grid,.mf-flow-summary,.mf-content .mi-news-detail {grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);align-items:start}
.mf-flow-summary,.mf-buy-grid {align-items:stretch}
.mi-board .mf-card,.mf-content .mi-news-detail>section {padding:clamp(16px,1.8cqw,28px);border:1px solid var(--tx-line);border-radius:12px;background:var(--tx-panel)}
.mi-board .mf-focus {background:radial-gradient(ellipse at top right,color-mix(in srgb,var(--tx-ember) 9%,var(--tx-panel)),transparent 64%),var(--tx-panel)}
.mf-card h2 {margin:5px 0 16px;font-size:clamp(17px,1.6cqw,23px);line-height:1.35}
.mf-card p,.mf-muted {line-height:1.65;color:var(--tx-text-2)}
.mf-orbit {display:flex;align-items:center;gap:clamp(8px,1cqw,18px);overflow-x:auto;padding:5px 2px 12px;}
.mf-orbit button {flex:0 0 clamp(100px,8.9cqw,154px);aspect-ratio:1;display:grid;align-content:center;justify-items:center;gap:6px;border-radius:50%;padding:8px;
  color:var(--tx-text);font:inherit;text-align:center;border:1px solid var(--tx-line);cursor:pointer;background:radial-gradient(ellipse at 35% 20%,color-mix(in srgb,var(--tx-user-palette-6) 16%,var(--tx-panel)),var(--tx-panel) 75%)}
.mf-orbit button span {font-weight:600;line-height:1.35;display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;overflow:hidden}
.mf-orbit button[aria-pressed=true] {border-color:var(--tx-ember);background:radial-gradient(ellipse at 35% 15%,color-mix(in srgb,var(--tx-ember) 32%,var(--tx-panel)),var(--tx-panel) 90%)}
.mf-orbit button:hover,.mf-filters button:hover,.mf-cluster>button:hover .mf-bubble {border-color:var(--tx-ember)}
.mf-topic-detail {margin-top:6px;display:flex;align-items:center;justify-content:space-between;gap:20px;border-top:1px solid var(--tx-line);padding-top:16px}
.mf-topic-detail h2 {margin:5px 0 9px}.mf-topic-detail strong {display:block;font-size:clamp(18px,2.3cqw,34px);letter-spacing:-.04em}
.mi-board .mf-topic-detail a {color:var(--tx-ember)}.mf-topic-detail>div:last-child {flex-shrink:0}
.mf-news-grid .mi-story {position:relative;grid-template-columns:8em minmax(0,1fr);align-items:baseline;gap:6px 15px;line-height:1.5}
.mf-news-grid .mi-time {font-size:11px}.mf-news-grid .mi-story p {grid-column:2}
.mf-filters {grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.mf-filters button {position:relative;overflow:hidden;display:flex;align-items:center;justify-content:space-between;gap:6px;padding:16px;border:1px solid var(--tx-line);border-radius:10px;background:var(--tx-panel);color:var(--tx-text);font:inherit;cursor:pointer;text-align:left}
.mf-filters button[aria-pressed=true],.mf-period button[aria-pressed=true] {border-color:var(--tx-ember);background:color-mix(in srgb,var(--tx-ember) 9%,var(--tx-panel))}
.mf-filters button i {position:absolute;bottom:0;left:0;height:3px;background:var(--tx-ember);opacity:.6}.mf-filters b {font-size:24px}.mf-filters b small {font-size:12px}
.mi-board .mf-cluster {display:flex;align-items:center;justify-content:center;gap:8px;min-height:140px;margin:0}
.mi-board .mf-cluster>button {display:flex;flex-basis:0;min-width:0;flex-direction:column;align-items:center;justify-content:center;text-align:center;background:none;border:none;padding:2px;gap:8px}
.mf-cluster .mf-bubble {display:grid;place-items:center;min-width:0;max-width:148px;aspect-ratio:1;border:1px solid color-mix(in srgb,var(--tx-text) 50%,var(--tx-panel));border-radius:50%;background:radial-gradient(ellipse at 30% 24%,color-mix(in srgb,var(--tx-text) 22%,var(--tx-panel)),var(--tx-panel));padding:4px;box-sizing:border-box}
.mf-bubble strong {font-size:clamp(12px,1.1cqw,18px);color:var(--tx-text);overflow-wrap:anywhere}
.mi-board .mf-cluster>button b {font-size:clamp(12px,1.2cqw,19px);font-weight:600}
.mf-number {font-size:clamp(32px,3.4cqw,54px);font-weight:600;letter-spacing:-.04em}
.mf-meter {height:8px;border-radius:8px;overflow:hidden;background:var(--tx-line);margin:8px 0 14px}.mf-meter i {display:block;height:100%;background:var(--tx-ember)}
.mf-period {display:flex;gap:5px;margin-bottom:12px}.mf-period button {padding:4px 10px;border:1px solid var(--tx-line);border-radius:15px;color:var(--tx-text);background:var(--tx-bg);font:inherit;cursor:pointer}
.mf-distribution {display:flex;align-items:center;gap:clamp(14px,2cqw,32px);margin:14px 0}
.mf-ring {display:grid;place-items:center;width:clamp(92px,9.5cqw,158px);flex:none;aspect-ratio:1;border-radius:50%}
.mf-ring>b {display:grid;place-content:center;justify-items:center;gap:2px;width:76%;height:76%;border-radius:50%;background:var(--tx-panel);font-size:clamp(20px,2.4cqw,34px)}
.mf-ring small {font-size:11px;font-weight:400}.mf-tag {display:block;margin-bottom:4px}.mf-tag:before {content:"";display:inline-block;width:7px;height:7px;background:currentColor;border-radius:50%;margin-right:7px}
.mf-move {display:grid;grid-template-columns:4em 1fr auto;gap:8px;align-items:baseline;border-top:1px solid var(--tx-line);padding:10px 0}.mf-move time {color:var(--tx-text-2)}.mf-move:last-of-type {margin-bottom:8px}
.mf-content .mi-news-detail {display:grid;gap:16px}.mf-content .mi-news-detail>header {grid-column:1/-1}
.mf-content .mi-plot svg {height:clamp(145px,13cqw,240px)}
@container intelligence (min-width:1650px) {
  .mf-page:has(>.mf-topics) {grid-template-columns:minmax(0,1.2fr) minmax(0,1fr) minmax(0,.75fr);align-items:start}
  .mf-page:has(>.mf-topics) .mf-heading {grid-column:1/-1}.mf-news-grid {display:contents}
  .mf-topics .mf-orbit {flex-wrap:wrap}.mf-topics .mf-orbit button {flex-basis:clamp(96px,5.5cqw,148px)}
  .mf-page:has(>.mf-filters) {grid-template-columns:minmax(0,1.2fr) minmax(0,1fr);align-items:start}
  .mf-page:has(>.mf-filters)>.mf-heading,.mf-filters {grid-column:1/-1}.mf-buy-grid {grid-template-columns:1fr}
}
@container intelligence (max-width:740px) {
  .mf-buy-grid,.mf-news-grid,.mf-flow-summary,.mf-content .mi-news-detail {grid-template-columns:minmax(0,1fr)}
  .mf-filters button {display:grid;padding:10px}.mf-filters b {font-size:18px}.mf-filters {gap:6px}
  .mf-orbit button {flex-basis:90px}.mf-topic-detail {flex-wrap:wrap;gap:8px}
}
@container intelligence (max-width:460px) {
  .mi-board .mf-cluster {flex-wrap:wrap}.mi-board .mf-cluster>button {flex:0 0 28%!important}
  .mf-news-grid .mi-story {grid-template-columns:1fr}.mf-news-grid .mi-story p{grid-column:auto}.mf-move {grid-template-columns:3em 1fr auto}
}
`;
