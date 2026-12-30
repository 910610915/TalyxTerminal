import { useEffect, useRef, useState } from "react";
import { intlLocale, language } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { t } from "../i18n";

type Market = "cn" | "crypto";
type Snapshot = { asOf: string; rows: { symbol: string; name: string; price: number; pct: number }[] };

type RankingProps = { onChart: (symbol: string) => void };

function Ranking({ market, onChart }: RankingProps & { market: Market }) {
  const body = useRef<HTMLDivElement>(null);
  const [count, setCount] = useState(0);
  const [visible, setVisible] = useState(false);
  const [data, setData] = useState<Snapshot | null>(null);
  const [error, setError] = useState(false);

  useEffect(() => {
    const el = body.current;
    if (!el) return;
    const size = new ResizeObserver(() => setCount(Math.floor(el.clientHeight / parseFloat(getComputedStyle(el).gridAutoRows))));
    size.observe(el);
    let intersects = false;
    const update = () => setVisible(intersects && document.visibilityState === "visible");
    const observer = new IntersectionObserver(([entry]) => { intersects = entry.isIntersecting; update(); });
    observer.observe(el);
    document.addEventListener("visibilitychange", update);
    return () => { size.disconnect(); observer.disconnect(); document.removeEventListener("visibilitychange", update); };
  }, []);

  useEffect(() => {
    if (!visible) return;
    const controller = new AbortController();
    let timer: number;
    const refresh = async () => {
      try {
        const response = await fetch("/m/market/panel", {
          method: "POST", headers: { "content-type": "application/json", "x-talyx-session": platformRuntime().kernel.sessionId },
          body: JSON.stringify({ op: "home_gainers", market, language: language() }), signal: controller.signal,
        });
        if (!response.ok) throw Error(String(response.status));
        const next: Snapshot = await response.json();
        if (!controller.signal.aborted) { setData(next); setError(false); }
      } catch {
        if (!controller.signal.aborted) setError(true);
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(refresh, 15000);
      }
    };
    void refresh();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [market, visible]);

  const cn = market === "cn";
  const title = cn ? t("A-share gainers") : t("Crypto gainers");
  const scope = cn ? t("Shanghai · Shenzhen · Beijing / vs previous close") : t("{venue} · USDT spot / 24h", { venue: "OKX" });
  const stamp = data && new Date(data.asOf).toLocaleTimeString(intlLocale(), {
    hourCycle: "h23", ...(cn ? { timeZone: "Asia/Shanghai" } : {}),
  });
  return <section className="talyx-home-card talyx-home-rank" aria-label={title}>
    <header className="talyx-rank-head">
      <strong>{title}</strong><small title={scope}>{scope}</small>
      <time dateTime={data?.asOf} title={cn && data ? t("Fetched at {time} (Beijing)", { time: stamp ?? "" }) : data?.asOf}>{error && data ? t("Update failed") + " · " : ""}{stamp}</time>
    </header>
    <div className="talyx-rank-list" ref={body}>
      {data?.rows.slice(0, count).map((row, index) => <button type="button" className="talyx-rank-row" key={row.symbol}
        title={row.symbol} onClick={() => onChart(cn ? row.symbol : `okx:${row.name}/USDT`)}>
        <small>{index + 1}</small>
        <span className="talyx-rank-security"><b>{row.name}</b>{cn && <small>{row.symbol}</small>}</span>
        <span title={cn ? "CNY" : "USDT"}>{cn ? row.price.toFixed(2) : row.price.toLocaleString(intlLocale(), { maximumSignificantDigits: 7 })}</span>
        <strong>+{row.pct.toFixed(2)}%</strong>
      </button>)}
      {!data || !data.rows.length ? <small className="talyx-rank-state">{!data ? error ? t("Quotes unavailable · retrying") : t("Loading…") : t("No gainers")}</small> : null}
    </div>
  </section>;
}

export function HomeRankings({ onChart }: RankingProps) {
  return <div className="talyx-home-rankings"><Ranking market="cn" onChart={onChart} /><Ranking market="crypto" onChart={onChart} /></div>;
}
