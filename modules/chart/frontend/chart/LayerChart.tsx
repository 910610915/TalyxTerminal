import { t } from "../i18n";
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { TxButton, TxEmpty, TxFailure, TxIcon, watchTheme, type ModuleContext } from "@talyx/sdk";
import { createClient, type ContractTypes, type ResearchMarker } from "../../public/ts/types";
import { ChartView, DEFAULT_WHEEL_ZOOM } from "../engine/ChartView";
import { checkLayerSize, drawResearch, layerPanes, type ResearchDrawHandle } from "../engine/researchLayer";
import { chartColors, watchUpColor } from "../engine/theme";
import { upperBound } from "../engine/timeMap";
import { post } from "../api";
import { message } from "../store";
import type { StoredResearchLayer } from "../wire";
import { computeViewportSliceBounds, hasExternalMarkers, MARKER_SLICE_DEBOUNCE_MS, MARKER_SLICE_LIMIT } from "./bindingOverlays";
import { isDailyOrLonger, isSubMinuteTimeframe } from "./timeframes";
import { watchWheelZoom } from "./wheelZoomSetting";

export type LayerProps = ContractTypes["view:layer_chart"];

function focus(view: ChartView, times: number[], time: string | undefined) {
  if (!time) return;
  const index = upperBound(times, Date.parse(time)) - 1;
  if (index >= 0) {
    // When the whole run fits, zoom just enough to keep candles on either side of the fill.
    const range = view.visibleRange();
    const half = Math.min(range ? (range.to - range.from) / 2 : times.length / 2,
      Math.max(1, index + 0.5), Math.max(1, times.length - index - 0.5));
    view.chart.timeScale().setVisibleLogicalRange({ from: index - half, to: index + half });
    view.schedule(() => view.showCrosshairAt(times[index]));
  }
}

export function LayerChart({ ctx, layer, focusTime, showOpen = true }: LayerProps & { ctx: ModuleContext }) {
  const canvas = useRef<HTMLDivElement>(null), focused = useRef(focusTime);
  const active = useRef<{ view: ChartView; times: number[] } | null>(null);
  const [error, setError] = useState(""), [markerError, setMarkerError] = useState(""), [ready, setReady] = useState(false), [busy, setBusy] = useState(false);
  const [empty, setEmpty] = useState(false), [axis, setAxis] = useState(0);
  const retryMarkersRef = useRef<(() => void) | null>(null);
  focused.current = focusTime;
  useEffect(() => {
    let disposed = false, release: (() => void) | undefined;
    let wheelZoom = DEFAULT_WHEEL_ZOOM;
    const stopWheelZoom = watchWheelZoom(ctx, value => {
      wheelZoom = value;
      active.current?.view.setWheelZoom(value);
    });
    setReady(false); setError(""); setMarkerError(""); setEmpty(false);
    retryMarkersRef.current = null;
    async function render() {
      const data: StoredResearchLayer = "path" in layer ? await post(ctx, "/layers/file", layer) : layer;
      if (disposed) return;
      checkLayerSize(data);
      const { instrumentId, timeframe, adjustment, window } = data;
      const { bars, zone, priceFormat } = await post(ctx, "/layers/history", { instrumentId, timeframe, adjustment, window });
      if (disposed) return;
      if (!bars.time.length) { setEmpty(true); return; }
      const view = new ChartView(canvas.current!, {
        zone: { zone, dateOnly: isDailyOrLonger(timeframe), showSeconds: isSubMinuteTimeframe(timeframe) },
        type: "candles",
        format: priceFormat, colors: chartColors(), magnet: false, box: null, snapshot: true,
      }, bars);
      view.setWheelZoom(wheelZoom);
      const panes = layerPanes([{ id: "price", height: 3, collapsed: false }], [data]);
      view.layoutPanes(panes);
      view.fitSnapshot(!!data.markers?.length || !!data.markerFile);
      let handle: ResearchDrawHandle = drawResearch(view, [data], panes, bars.time, bars.closeTime);
      let cachedSlicedMarkers: ResearchMarker[] | null = null;
      let markerTimer: ReturnType<typeof setTimeout> | null = null;
      let markerSeq = 0;
      let lastSliceKey = "";

      const fetchMarkers = async () => {
        if (disposed || !data.markerFile) return;
        const bounds = computeViewportSliceBounds(view, bars.time);
        if (!bounds) return;
        const key = `${bounds.start}:${bounds.end}`;
        if (key === lastSliceKey) return;
        lastSliceKey = key;
        const seq = ++markerSeq;
        try {
          const res = await post(ctx, "/layers/markers", {
            markerFile: data.markerFile,
            start: bounds.start,
            end: bounds.end,
            limit: MARKER_SLICE_LIMIT,
          });
          if (disposed || seq !== markerSeq) return;
          cachedSlicedMarkers = res.markers;
          handle.setMarkers(res.markers);
          setMarkerError("");
        } catch (err) {
          if (seq === markerSeq) lastSliceKey = "";
          if (!disposed) setMarkerError(message(err));
        }
      };

      const scheduleMarkers = (immediate = false) => {
        if (!hasExternalMarkers(data) || !data.markerFile) return;
        if (markerTimer !== null) { clearTimeout(markerTimer); markerTimer = null; }
        if (immediate) void fetchMarkers();
        else markerTimer = setTimeout(() => { markerTimer = null; void fetchMarkers(); }, MARKER_SLICE_DEBOUNCE_MS);
      };
      retryMarkersRef.current = () => {
        lastSliceKey = "";
        setMarkerError("");
        scheduleMarkers(true);
      };

      const stopRange = hasExternalMarkers(data) && data.markerFile
        ? view.onVisibleRange(() => scheduleMarkers(false))
        : undefined;
      scheduleMarkers(true);

      const restyle = () => {
        handle();
        view.restyle(chartColors());
        handle = drawResearch(view, [data], panes, bars.time, bars.closeTime);
        if (cachedSlicedMarkers) handle.setMarkers(cachedSlicedMarkers);
      };
      const stopUp = watchUpColor(restyle);
      const stopTheme = watchTheme(restyle);
      active.current = { view, times: bars.time };
      view.schedule(() => { focus(view, bars.time, focused.current); setAxis(view.axisWidth()); });
      release = () => {
        active.current = null;
        if (markerTimer !== null) clearTimeout(markerTimer);
        stopRange?.();
        stopUp();
        stopTheme();
        handle();
        view.dispose();
      };
      setReady(true);
    }
    void render().catch(cause => { if (!disposed) setError(message(cause)); });
    return () => { disposed = true; stopWheelZoom(); release?.(); };
  }, [ctx, "path" in layer ? layer.sha256 : layer]);
  useEffect(() => { if (active.current) focus(active.current.view, active.current.times, focusTime); }, [focusTime]);
  async function open() {
    setBusy(true); setError("");
    try {
      const result = await createClient(ctx).write_chart({ operation: { op: "create", layers: [layer] } });
      const objectId = `chart:${result.chartId}`;
      await ctx.platform.panels.openTarget({ module: "chart", panelType: "main", objectId, tabKey: objectId });
    } catch (cause) { setError(message(cause)); } finally { setBusy(false); }
  }
  return <section className="chart-research" aria-label={t("Research chart")} style={{ "--chart-research-axis": `${axis}px` } as CSSProperties}>
    {showOpen && <div className="chart-research-head">
      <TxButton size="sm" variant="quiet" disabled={busy} onClick={() => void open()}><TxIcon name="arrow-up-right" />{t("Open in Chart")}</TxButton>
    </div>}
    {markerError && <div className="chart-research-marker-error" role="status">
      <span>{markerError}</span>
      <TxButton size="sm" variant="quiet" onClick={() => retryMarkersRef.current?.()}>{t("Retry")}</TxButton>
    </div>}
    {error && <TxFailure title={t("Chart unavailable")} message={error} />}
    {!ready && !error && <TxEmpty title={empty ? t("No bars in this period") : t("Loading chart…")} />}
    <div className="chart-research-canvas" ref={canvas} />
  </section>;
}
