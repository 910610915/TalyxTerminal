export const insightLayout = `
.mi-board .mi-content{grid-template-columns:minmax(0,1fr);max-width:1760px;padding:clamp(12px,1.8cqw,30px);text-align:left}
.mi-board .mi-content>*,.mi-board .mi-content article>*{min-width:0}
.mi-board .fy-tabs{padding:0 0 18px;gap:12px}
.mi-board .fy-tabs details{background:linear-gradient(115deg,var(--tx-panel),color-mix(in srgb,var(--tx-text) 3%,var(--tx-panel)));flex-basis:160px}
.mi-board .fy-tabs summary{display:grid;grid-template-columns:1fr auto;align-items:center;gap:7px;padding:13px 16px;text-align:left}
.mi-board .fy-tabs summary:hover{text-decoration:none}
.mi-board .fy-tabs summary::after{content:"⌄";color:var(--tx-text-2);grid-area:1 / 2}
.mi-board .fy-tabs details[open] summary::after{content:"⌃";color:var(--tx-ember)}
.mi-board .fy-tabs summary strong{font-size:21px;font-variant-numeric:tabular-nums;grid-area:2 / 1}
.mi-board .fy-tabs summary small{grid-area:2 / 2;justify-self:end}
.mi-board .fy-tabs summary>span{font-size:12px;color:var(--tx-text-2)}
.mi-board .fy-tabs summary:hover>span,.mi-board .fy-tabs details[open] summary>span{color:var(--tx-ember-text)}
.mi-board :is(.mi-story,.mi-item,.ev22,.fund-filings,.mp-timeline,.mf-topic-detail) :is(a,button,p,summary,strong),
.mi-board button:is(.mi-link,.mi-stock-link),.mi-board article,.mi-board .mp-deck button{
  text-align:left;white-space:normal;overflow-wrap:anywhere;justify-content:flex-start;line-height:1.55;height:auto;min-width:0
}
.mi-board .mp-deck button{display:flex;align-items:flex-start;justify-content:center}
.mi-board :is(.mp-bars,.mf-filters,.mp-timeline) button,.mi-board .fund-stock{height:auto;white-space:normal;text-align:left}
.mi-board .mp-bars button,.mi-board .fund-stock{display:grid}
.mi-board .mp-deck .mp-art{width:min(22%,110px);right:5%;bottom:16%;height:64%}
.mi-board .mp-deck button{border:1px solid var(--tx-line);background-color:var(--tx-panel)}
.mi-board .mp-deck button[aria-pressed=true]{border-color:color-mix(in srgb,var(--tx-ember) 60%,var(--tx-line))}
.mi-board .mp-deck strong{color:var(--tx-text)}
.mi-board .mp-members{max-height:245px;overflow:auto;scrollbar-gutter:stable}
.mi-board .mp-members .mp-line span{min-width:0}
.mi-board .mp-members .mp-line b{flex:none}
.mi-board .mf-filters button{min-height:64px;justify-content:space-between}
.mi-board .mf-period{flex-wrap:wrap}
.mi-board .mf-reader{align-items:start;grid-template-columns:minmax(0,1fr) minmax(0,1.2fr)}
.mf-reader>.mf-heading,.mf-reader>.mi-query22{grid-column:1/-1}
.mi-board .mf-reader>.mi-query22{padding:0}
.mf-reader .mf-news-grid{display:contents}
.mi-board .mf-heat{display:grid;gap:3px}
.mi-board .mf-heat button,.mi-board .mf-capital button{
  display:grid;grid-template-columns:2em minmax(0,1fr) auto;gap:6px 10px;align-items:center;
  width:100%;height:auto;white-space:normal;text-align:left;padding:10px 8px;
  font:inherit;line-height:1.55;color:inherit;border-radius:6px
}
.mi-board .mf-heat button>span,.mi-board .mf-capital strong{overflow-wrap:anywhere;min-width:0;font-weight:550}
.mf-heat b,.mf-capital small{color:var(--tx-text-3);font-size:12px}
.mi-board :is(.mf-heat,.mf-capital) button:nth-child(-n+3)>:first-child{color:var(--tx-ember-text)}
.mi-board .mf-heat button[aria-pressed=true]{background:var(--tx-ember-wash)}
.mf-heat i,.mf-capital i{grid-column:2/4;height:3px;background:var(--tx-line);border-radius:4px;overflow:hidden}
.mf-heat u,.mf-capital u{display:block;height:100%;background:var(--tx-ember);opacity:.75;border-radius:inherit}
.mf-capital u{background:currentColor}
.mi-board .mf-capital button{grid-template-columns:2em minmax(5em,1fr) minmax(24px,1.4fr) auto}
.mf-capital i{grid-column:auto;height:7px}
.mi-board .mf-legend{display:grid;gap:12px;flex:1}
.mf-legend>div{display:flex;justify-content:space-between;gap:8px}
.mi-board .mf-ring{width:clamp(108px,10cqw,156px)}
.mi-board .mf-ring b{font-size:clamp(17px,1.8cqw,25px)}
.mi-board .mf-topic-detail{display:grid;gap:6px;margin-top:14px;border-top:1px solid var(--tx-line);padding-top:14px;overflow-wrap:anywhere}
.mi-board .mf-topic-detail a{color:var(--tx-ember-text);justify-self:start}
.mi-board .mf-news-grid .mi-story{position:relative;padding:10px 0 12px 20px;border:0;border-left:1px solid var(--tx-line);margin-left:5px}
.mi-board .mi-story::before{content:"";position:absolute;top:15px;left:-4px;width:7px;height:7px;background:var(--tx-text-3);border-radius:50%}
.mi-board .mi-story:first-of-type::before{background:var(--tx-ember);box-shadow:0 0 0 4px var(--tx-ember-wash)}
.mi-board .mi-story:first-of-type time{color:var(--tx-ember-text)}
.mi-board .mi-story time{font-size:12px}
.mi-board .mi-story p{margin:0;color:var(--tx-text-2)}
.mi-board .fund-total{display:flex;align-items:end;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:16px 0;padding:12px 0;border-block:1px solid var(--tx-line)}
.fund-total strong{display:block;font-size:clamp(19px,2cqw,30px);margin-top:5px}
.fund-total>div:last-child{height:46px;width:38%;display:flex;align-items:end;gap:3px}
.fund-total i{flex:1;background:var(--tx-up);opacity:.7;border-radius:2px 2px 0 0}
.mi-board .mi-item{grid-template-columns:minmax(0,1fr) minmax(0,max-content)}
@container intelligence (min-width:1220px){
 .mi-board .mf-reader{grid-template-columns:minmax(0,1fr) minmax(0,1.2fr) minmax(0,1fr)}
 .mf-reader>.mf-heading{grid-column:1/3}.mi-board .mf-reader>.mi-query22{grid-area:1/3;justify-content:end}
 .mf-reader .mf-topics{grid-area:2/1}.mf-reader .mf-news-grid>.mi-block:first-child{grid-area:2/2}
 .mf-reader .ev22{grid-area:2/3}.mf-reader .mf-news-grid>.mi-block:nth-child(2){grid-area:3/1}
}
@container intelligence (min-width:741px) and (max-width:1219px){
 .mf-reader .mf-topics{grid-area:3/1}.mf-reader .mf-news-grid>.mi-block:first-child{grid-area:3/2}
}
@container intelligence (max-width:740px){
 .mi-board .mf-reader{grid-template-columns:minmax(0,1fr)}
 .mi-board .fy-tabs{gap:6px}.mi-board .fy-tabs details{flex-basis:130px}
 .mi-board .fy-tabs summary{padding:9px 10px}.mi-board .fy-tabs summary strong{font-size:17px}
 .mi-board .mf-filters button{display:grid;gap:4px;align-content:center}
 .mi-board .mi-toolbar{overflow:auto}
}
@container intelligence (max-width:470px){
 .mi-board .mf-capital button{grid-template-columns:1.7em minmax(0,1fr) auto}
 .mi-board .mf-capital i{grid-column:2/-1;grid-row:2;height:4px}
 .mi-board .mf-distribution{flex-wrap:wrap}
 .mi-board .mf-legend{min-width:128px}
 .mi-board .fund-filings article{grid-template-columns:1fr;gap:5px}
 .mi-board .mi-item{grid-template-columns:minmax(0,1fr)}
}
`;
