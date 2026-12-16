export const pulseStyles = `
.mi-board .mp-content {max-width:1880px}
.mp {display:grid;gap:16px;font-variant-numeric:tabular-nums}
.mp .mp-head {display:flex;align-items:end;justify-content:space-between;flex-wrap:wrap;gap:6px;padding:0}
.mp-head h1,.mp h2 {margin:4px 0 0;line-height:1.2;letter-spacing:-.035em}
.mp-head h1 {font-size:clamp(24px,2.5cqw,38px)}
.mp-deck {display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px}
.mp-deck button {--accent:var(--tx-user-palette-4);position:relative;isolation:isolate;overflow:hidden;min-width:0;
  display:flex;flex-direction:column;align-items:flex-start;gap:7px;justify-content:center;min-height:122px;padding:17px 30% 17px 20px;
  border:1px solid var(--tx-line);border-radius:12px;background:linear-gradient(115deg,var(--tx-panel) 40%,color-mix(in srgb,var(--tx-ember) 11%,var(--tx-bg)));
  color:var(--tx-text);font:inherit;text-align:left;cursor:pointer}
.mp-deck [data-kind=today]{--accent:var(--tx-ember)}.mp-deck [data-kind=events]{--accent:var(--tx-user-palette-5)}
.mp-deck button:hover,.mp-deck button[aria-pressed=true]{border-color:color-mix(in srgb,var(--tx-ember) 72%,var(--tx-line))}
.mp-deck button[aria-pressed=true]{background:linear-gradient(105deg,color-mix(in srgb,var(--tx-ember) 13%,var(--tx-panel)),var(--tx-panel) 70%);box-shadow:inset 3px 0 var(--accent)}
.mp-label,.mp-kicker {color:var(--tx-text-2);font-size:12px;font-weight:600;letter-spacing:.07em}
.mp-deck [aria-pressed=true] .mp-label {color:var(--accent)}
.mp-deck strong {font-size:clamp(16px,1.5cqw,24px);line-height:1.25;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
.mp-art {position:absolute;z-index:-1;right:3%;bottom:12%;width:24%;height:70%;pointer-events:none;color:var(--accent)}
.art-today,.art-recent {display:flex;gap:5%;align-items:flex-end;transform:skewY(-12deg)}
.art-today i,.art-recent i {width:15%;height:30%;background:linear-gradient(115deg,currentColor,color-mix(in srgb,var(--tx-text) 12%,var(--tx-panel)));border-top:2px solid currentColor;border-radius:3px;opacity:.65}
.art-today i:nth-child(2){height:44%}.art-today i:nth-child(3){height:36%}.art-today i:nth-child(4){height:68%}.art-today i:nth-child(5){height:88%}
.art-recent {transform:rotate(-14deg) skewY(-7deg)}.art-recent i {position:absolute;height:45%;width:62%;transform:skewY(7deg);border:1px solid currentColor;background:linear-gradient(135deg,color-mix(in srgb,var(--tx-text) 35%,var(--tx-panel)),var(--tx-panel));opacity:1}
.art-recent i:nth-child(2){left:7%;bottom:9%}.art-recent i:nth-child(3){left:14%;bottom:18%}.art-recent i:nth-child(4){left:21%;bottom:27%}.art-recent i:nth-child(5){left:28%;bottom:36%}
.art-events {display:grid;place-items:center;transform:rotate(10deg)}
.art-events i {font-style:normal;font-size:clamp(22px,2.8cqw,40px);font-weight:650;border:1px solid currentColor;border-top:8px solid currentColor;border-radius:5px;padding:2px 13%;background:color-mix(in srgb,var(--tx-text) 12%,var(--tx-panel));box-shadow:3px 4px 0 color-mix(in srgb,var(--tx-text) 30%,var(--tx-panel))}
.mp-pair,.mp-lower {display:grid;grid-template-columns:minmax(0,1.4fr) minmax(0,1fr);gap:16px}
.mp-lower {align-items:start}
.mp .mp-panel {border:1px solid var(--tx-line);border-radius:12px;background:var(--tx-panel);padding:clamp(16px,1.8cqw,30px);min-width:0}
.mp .mp-feature {background:radial-gradient(ellipse at 100% 0%,color-mix(in srgb,var(--tx-ember) 8%,var(--tx-panel)),transparent 60%),var(--tx-panel)}
.mp-panel h2 {font-size:clamp(22px,2.4cqw,36px);line-height:1.35}.mp-panel h3 {margin:5px 0 14px}.mp-panel h4 {margin:0 0 6px;font-size:14px}
.mp-panel h4 small {font-weight:400;margin-left:6px}.mp-panel p {color:var(--tx-text-2);line-height:1.65;margin:8px 0}
.mp-quote {font-size:clamp(26px,3.5cqw,54px);font-weight:600;letter-spacing:-.04em}.mp .mp-quote small {font-size:15px;letter-spacing:0;font-weight:400}
.mp-divider {height:1px;background:var(--tx-line);margin:14px 0}.mp .mp-source {display:block;color:var(--tx-text-3);margin:8px 0}
.mp-range {margin:16px 4px 0}.mp-range div{display:flex;justify-content:space-between;gap:8px}
.mp-range i {position:relative;display:block;height:5px;border-radius:6px;margin:9px 0 7px;background:linear-gradient(90deg,var(--tx-line),color-mix(in srgb,var(--tx-ember) 70%,var(--tx-line)))}
.mp-range i>*{position:absolute;transform:translateX(-50%)}.mp-range u{top:-2px;height:9px;border-left:2px solid var(--tx-text-2)}.mp-range i b{top:-3px;width:11px;height:11px;border-radius:50%;background:var(--tx-ember);outline:2px solid var(--tx-panel)}
.mp-bars {display:grid;gap:3px}.mp-bars button,.mp-bar {display:grid;grid-template-columns:minmax(65px,1fr) minmax(40px,2fr) 65px;gap:10px;align-items:center;min-width:0;font:inherit;color:inherit;background:transparent;border:1px solid transparent;padding:6px 4px;text-align:left;border-radius:4px}
.mp-bars button,.mp-timeline button {cursor:pointer}.mp-bars button[aria-pressed=true],.mp-timeline button[aria-pressed=true]{background:color-mix(in srgb,var(--tx-ember) 9%,var(--tx-panel))}
.mp-bars button:hover,.mp-timeline button:hover {border-color:var(--tx-line)}.mp-bars strong {text-align:right}
.mp-bars i {height:8px;background:var(--tx-line);border-radius:2px}.mp-bars i b {display:block;height:100%;background:currentColor;color:var(--tx-ember);border-radius:2px}
.mp-line {display:flex;align-items:center;justify-content:space-between;gap:8px;border-top:1px solid var(--tx-line);padding:9px 0}.mp-line small {margin-left:8px}
.mp-days {display:flex;flex-wrap:wrap;gap:14px;margin:18px 0}.mp-days div {display:grid;gap:4px;border-left:2px solid var(--tx-ember);padding-left:8px}
.mp-calendar {display:inline-grid;text-align:center;margin:13px 0 4px;border:1px solid var(--tx-line);border-radius:7px;overflow:hidden}.mp-calendar span {background:var(--tx-ember);color:var(--tx-bg);padding:3px 10px}.mp-calendar b {font-size:30px}
.mp .mp-original {display:inline-block;color:var(--tx-ember);margin-top:12px}.mp-timeline {display:grid}
.mp-timeline button {display:grid;grid-template-columns:42px 1fr;gap:10px;color:inherit;font:inherit;background:none;border:1px solid transparent;border-top-color:var(--tx-line);padding:9px 4px;text-align:left;line-height:1.4}.mp-timeline time {color:var(--tx-text-2)}
@container intelligence (min-width:1750px){.mi-board .mp-content{max-width:2720px}.mp{gap:22px;grid-template-columns:minmax(0,1.15fr) minmax(0,1fr) minmax(0,1fr);align-items:start}.mp-head,.mp-deck{grid-column:1/-1}.mp-deck button{min-height:145px}.mp-pair,.mp-lower{display:contents}.mp-lower>.mi-block{grid-column:3;grid-row:3/span 2}.mp-lower>.mp-panel{grid-column:1/3}}
@container intelligence (max-width:730px){.mp-pair,.mp-lower{grid-template-columns:minmax(0,1fr)}.mp-deck{gap:6px}.mp-deck button{padding:12px;min-height:104px}.mp-art{opacity:.16}.mp-deck strong{font-size:16px}}
@container intelligence (max-width:440px){.mp-deck button{min-height:88px;padding:9px;gap:4px}.mp-deck small{display:none}.mp-deck strong{font-size:14px}.mp{gap:10px}.mp-art{display:none}.mp-timeline button{grid-template-columns:34px 1fr}.mp-bars button,.mp-bar{gap:5px;grid-template-columns:65px minmax(18px,1fr) 55px}}
`;
