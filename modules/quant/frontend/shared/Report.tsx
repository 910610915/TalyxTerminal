import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { TxButton, TxSelect } from "@talyx/sdk";
import { t } from "../i18n";
import "./report.css";

type Chapter<K extends string> = {value: K; label: string};

/** A short final chapter may never reach the top of the viewport. */
export function chapterAt(tops: number[], top: number, max: number): number {
  if (max > 1 && top >= max - 1) return tops.length - 1;
  let index = 0;
  while (index + 1 < tops.length && tops[index + 1] <= top + 1) index++;
  return index;
}

/** Mount expensive additional data only when its section is first read. */
export function useReportVisit<T extends HTMLElement = HTMLElement>() {
  const ref = useRef<T>(null);
  const [visited, setVisited] = useState(false);
  useEffect(() => {
    const section = ref.current;
    if (!section) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisited(true);
      return;
    }
    const observer = new IntersectionObserver(entries => {
      if (entries.some(entry => entry.isIntersecting)) {
        observer.disconnect();
        setVisited(true);
      }
    }, {root: section.closest(".qr-scroll")});
    observer.observe(section);
    return () => observer.disconnect();
  }, []);
  return {ref, visited};
}

export function Report<K extends string>({items, section, onSection, header, children, busy, label}: {
  items: Chapter<K>[];
  section?: K;
  onSection(id: K): void;
  header?: ReactNode;
  children: ReactNode;
  busy?: boolean;
  label?: string;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const nav = useRef<HTMLElement>(null);
  const active = items.find(item => item.value === section)?.value ?? items[0]?.value;
  const current = useRef<K | undefined>(undefined);
  const target = useRef<number | null>(null);
  const go = (id: K) => {
    const root = scroller.current!;
    const node = Array.from(root.querySelectorAll<HTMLElement>("[data-report-section]"))
      .find(element => element.dataset.reportSection === id);
    if (!node) return;
    current.current = id;
    root.scrollTop = node.offsetTop;
    target.current = root.scrollTop;
  };
  const revealActive = () => {
    const rail = nav.current!;
    const item = rail.querySelector<HTMLElement>('[aria-current="true"]');
    if (!item || !rail.clientHeight) return;
    const bottom = item.offsetTop + item.offsetHeight;
    if (item.offsetTop < rail.scrollTop) rail.scrollTop = item.offsetTop;
    else if (bottom > rail.scrollTop + rail.clientHeight) rail.scrollTop = bottom - rail.clientHeight;
  };
  useLayoutEffect(() => {
    if (active && active !== current.current) go(active);
    revealActive();
  }, [active]);

  const select = (id: K) => {
    go(id);
    onSection(id);
  };
  const follow = () => {
    const root = scroller.current!;
    if (root.scrollTop === target.current) return;
    target.current = null;
    const nodes = Array.from(root.querySelectorAll<HTMLElement>("[data-report-section]"));
    const pos = chapterAt(nodes.map(node => node.offsetTop), root.scrollTop, root.scrollHeight - root.clientHeight);
    const id = items.find(item => item.value === nodes[pos]?.dataset.reportSection)?.value;
    if (id && id !== current.current) {
      current.current = id;
      onSection(id);
    }
  };

  // A late table can move a later heading; preserve explicit jumps until the
  // reader scrolls, then recompute the active chapter from the new geometry.
  const latest = useRef(follow);
  latest.current = follow;
  const order = items.map(item => item.value).join("/");
  useLayoutEffect(() => {
    const root = scroller.current!;
    const resize = new ResizeObserver(() => {
      if (!root.clientHeight) return;
      if (target.current !== null && current.current) go(current.current);
      else latest.current();
      revealActive();
    });
    root.querySelectorAll("[data-report-section]").forEach(node => resize.observe(node));
    resize.observe(root);
    resize.observe(nav.current!);
    return () => resize.disconnect();
  }, [order]);

  return <div className="qr-report">
    <nav className="qr-nav" aria-label={label ?? t("Sections")} ref={nav}>
      {items.map(item => <TxButton key={item.value} variant="row"
        aria-current={active === item.value ? "true" : undefined}
        onClick={() => select(item.value)}>{item.label}</TxButton>)}
    </nav>
    <div className="qr-main">
      <div className="qr-picker">
        <TxSelect aria-label={t("Section")} value={active}
          onChange={event => select(event.target.value as K)}>
          {items.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
        </TxSelect>
      </div>
      {header}
      <div className="qr-scroll" ref={scroller} onScroll={follow} aria-busy={busy || undefined}>
        {children}
      </div>
    </div>
  </div>;
}

export function LegacyCalcBar({ onRerun, rerunning }: { onRerun?(): void; rerunning?: boolean }) {
  return (
    <div className="qr-legacy-bar" role="status">
      <span>{t("Earlier calculation version — methodology updated")}</span>
      {onRerun && (
        <TxButton size="sm" variant="quiet" disabled={rerunning} onClick={onRerun}>
          {t("Re-run")}
        </TxButton>
      )}
    </div>
  );
}

export function ChapterBody<K extends string>({items, content}: {
  items: Chapter<K>[];
  content: Record<K, ReactNode>;
}) {
  return <>{items.map(({value, label}) =>
    <section className="qr-chapter" data-report-section={value} key={value} aria-label={label}>
      <h3>{label}</h3>
      {content[value] ?? <p className="fx-why">{t("This section was not built")}</p>}
    </section>
  )}</>;
}
