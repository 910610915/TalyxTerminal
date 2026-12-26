import { t } from "../i18n";
/* Create or edit an alert (TradingView's alert dialog): Condition (the symbol's price, an indicator output on the
   chart, or a drawing; against a value or another source), Trigger, Expiration, Message and Notifications. A watchlist
   can stand in for the symbol: one alert watches every member. Delivery is the platform's notifications + local sound. */
import { useCallback, useEffect, useRef, useState } from "react";
import { Platform, TxButton, TxCheckbox, TxDialog, TxField, TxIcon, TxIconButton, TxInput, TxPopover, TxSelect, TxSlider, TxTextarea, type ModuleContext } from "@talyx/sdk";
import { post } from "../api";
import { message, openOverlay, useStore } from "../store";
import { derivedOperandLabel } from "../indicatorText";
import { overlayTool } from "../drawings/registry";
import { timeframeLabel, timeframeMs } from "../chart/timeframes";
import { useInstrumentCapabilities } from "../chart/capabilities";
import { isChartWatchlistEligible, watchlistAlertLabel, watchlistDisplayName } from "../rail/watchlists";
import { BRICK_TYPES, type Alert, type AlertSpec, type Condition, type Frequency, type Operand, type Scalar, type SoundEntry } from "../wire";
import { ConditionFields, NumericDraftInput, OPS, indicatorSources, matchOperandSource, type Sources } from "./conditions";
import { buildAlertPlaceholderGroups, insertPlaceholderAtCursor, type AlertPlaceholderGroup } from "./alertPlaceholders";
import { fileToWavBase64 } from "./audioEncode";

const FREQUENCIES: { value: Frequency; label: string }[] = [
  { value: "once", label: t("Only once") }, { value: "once_per_bar", label: t("Once per bar") },
  { value: "once_per_bar_close", label: t("Once per bar close") }, { value: "once_per_minute", label: t("Once per minute") },
];

const BUILTIN_SOUND_LABELS: Record<string, () => string> = {
  default: () => t("Default"),
  chime: () => t("Chime"),
  bell: () => t("Bell"),
  pulse: () => t("Pulse"),
  ping: () => t("Ping"),
};

const DURATION_PRESETS = [0, 3, 5, 10, 15, 30];

export const ALERT_TIMEFRAMES: readonly string[] = [
  "1m", "3m", "5m", "15m", "30m", "45m",
  "1h", "2h", "3h", "4h",
  "1d", "1w", "1mo", "3mo", "6mo", "12mo",
];

/** Canonicalize Market timeframe strings (`1M` -> `1mo`) for AlertDialog selection parity. */
export function normalizeAlertTimeframe(timeframe: string): string {
  const trimmed = timeframe.trim();
  if (/^[1-9]\d*M$/.test(trimmed)) return `${trimmed.slice(0, -1)}mo`;
  return trimmed.toLowerCase();
}

function isFootprintOperand(operand: Operand | null | undefined): boolean {
  return Boolean(
    operand
    && (operand.kind === "indicator" || operand.kind === "alertcondition")
    && operand.definition.source === "builtin"
    && operand.definition.id === "footprint",
  );
}

function conditionUsesFootprint(condition: Condition): boolean {
  return isFootprintOperand(condition.left) || isFootprintOperand(condition.right) || isFootprintOperand(condition.right2);
}

function stripDrawingOperands(conditions: readonly Condition[], last: number): Condition[] {
  return conditions.map(cond => {
    const leftDrawing = cond.left.kind === "drawing";
    const rightDrawing = cond.right?.kind === "drawing";
    const right2Drawing = cond.right2?.kind === "drawing";
    if (!leftDrawing && !rightDrawing && !right2Drawing) return cond;
    return {
      ...cond,
      left: leftDrawing ? { kind: "price", field: "close" } : cond.left,
      right: rightDrawing ? { kind: "value", value: last } : cond.right,
      right2: right2Drawing ? { kind: "value", value: last * 0.98 } : cond.right2,
    };
  });
}

/** Drawings an alert can watch: lines and channels. */
export const ALERT_TOOLS: string[] = ["trendline", "ray", "extended_line", "hline", "horizontal_ray", "parallel_channel"];

/** The fields of an alert that are its spec: an update takes these and nothing else. */
const specOf = ({ target, conditions, frequency, expiresAt, message, name, channels }: Alert): AlertSpec =>
  ({ target, conditions, frequency, expiresAt, message, name, channels: { ...channels } });

/** Build a creation spec cloned from an existing alert, clearing any past expiration so the clone starts active. */
export function cloneAlertSpec(alert: Alert, nowMs = Date.now()): AlertSpec {
  const spec = specOf(alert);
  const expiresAt = alert.state === "expired" || (spec.expiresAt != null && spec.expiresAt <= nowMs)
    ? null
    : (spec.expiresAt ?? null);
  return {
    ...spec,
    target: spec.target.kind === "series"
      ? { ...spec.target, series: { ...spec.target.series } }
      : { ...spec.target },
    conditions: spec.conditions.map(cond => ({ ...cond })),
    expiresAt,
    channels: { ...spec.channels },
  };
}

/** Whether any alert condition references a chart drawing. */
export function alertHasDrawingOperand(alert: Pick<Alert, "conditions">): boolean {
  return alert.conditions.some(cond =>
    cond.left.kind === "drawing" || cond.right?.kind === "drawing" || cond.right2?.kind === "drawing",
  );
}

/** Footprint alerts support intraday and daily timeframes (1m to 1d; sub-minute is unsupported). */
export function supportsFootprintAlertTimeframe(timeframe: string): boolean {
  const ms = timeframeMs(timeframe);
  return Number.isFinite(ms) && ms >= 60_000 && ms <= 86_400_000;
}

/** Update the primary alert condition while preserving any additional conditions (e.g. multi-condition AI alerts). */
export function replacePrimaryCondition<T>(conditions: readonly T[], next: T): T[] {
  return [next, ...conditions.slice(1)];
}

/** Parse a `datetime-local` input string into UTC ms, returning `null` when cleared or invalid. */
export function parseExpiryInput(value: string): number | null {
  if (!value.trim()) return null;
  const ms = new Date(value).getTime();
  return Number.isFinite(ms) ? ms : null;
}

/** Whether at least one external notification channel is both configured and enabled. */
export function hasActiveNotificationChannel(
  channels: readonly Pick<Platform.Channel, "enabled" | "configured">[],
): boolean {
  return channels.some(item => item.enabled === true && item.configured === true);
}

/** Effective default for "Push via channels" on a new alert: Chart's alertMobile setting AND at least one active channel. */
export function resolveNewAlertMobileDefault(
  settings: { values?: { alertMobile?: { value?: unknown } } },
  channels: readonly Pick<Platform.Channel, "enabled" | "configured">[],
): boolean {
  const alertMobile = settings.values?.alertMobile?.value !== false;
  return alertMobile && hasActiveNotificationChannel(channels);
}

function soundDisplayName(sound: SoundEntry): string {
  return sound.builtin && BUILTIN_SOUND_LABELS[sound.id] ? BUILTIN_SOUND_LABELS[sound.id]() : sound.name;
}

function operandFallbackLabel(operand: Operand, priceSymbol: string): string {
  if (operand.kind === "price") return operand.field === "close" ? priceSymbol : `${priceSymbol} (${operand.field})`;
  if (operand.kind === "drawing") return t("Drawing");
  if (operand.kind === "alertcondition") return `${operand.definition.id}: ${operand.condition}`;
  if (operand.kind === "indicator") {
    if (operand.definition.source === "derived") return derivedOperandLabel(operand.definition, operand.params);
    return `${operand.definition.id}: ${operand.output}`;
  }
  return String(operand.value);
}

/** Ensure any existing alert operands that are not on the active chart remain selectable in the dropdown. */
function ensureExistingOperands(sources: Sources, existing: Alert | undefined, priceSymbol: string, isWatchlist: boolean): Sources {
  if (!existing) return sources;
  const merged = new Map(sources);
  for (const cond of existing.conditions) {
    for (const op of [cond.left, cond.right, cond.right2]) {
      if (!op || op.kind === "value") continue;
      if (isWatchlist && op.kind === "drawing") continue;
      if (matchOperandSource(op, merged) === "value") {
        merged.set(`existing:${merged.size}`, { label: operandFallbackLabel(op, priceSymbol), operand: op });
      }
    }
  }
  return merged;
}

/** The sources this alert can reference: from its own chart when matched, plus its own symbol & existing operands. */
function useSources(ctx: ModuleContext, chartId: string, existing: Alert | undefined, draftTf: string, isWatchlist: boolean): Sources {
  const targetChartId = existing?.target.kind === "series" && existing.target.chartId ? existing.target.chartId : chartId;
  const entry = useStore(state => state.charts[targetChartId] ?? state.charts[chartId]);
  const catalog = useStore(state => state.catalog);
  const chart = entry?.chart;
  const instrumentId = existing?.target.kind === "series"
    ? existing.target.instrument.instrumentId
    : chart?.document.instrument.instrumentId;
  const caps = useInstrumentCapabilities(ctx, instrumentId);
  const priceSymbol = existing?.target.kind === "series"
    ? existing.target.instrument.displaySymbol
    : chart?.document.instrument.displaySymbol ?? t("Price");

  const sources: Sources = new Map([["price", { label: priceSymbol, operand: { kind: "price", field: "close" } }]]);
  const chartMatchesTarget = Boolean(
    chart && (!existing
      || isWatchlist
      || existing.target.kind === "watchlist"
      || existing.target.instrument.instrumentId === chart.document.instrument.instrumentId),
  );
  if (chart && chartMatchesTarget) {
    for (const [k, v] of indicatorSources(entry, catalog, true)) sources.set(k, v);
  }
  if (caps.trades && supportsFootprintAlertTimeframe(draftTf)) {
    const fp = chart?.document.display.footprint ?? {};
    const fpParams: Record<string, Scalar> = {
      priceStep: fp.step ?? 0,
      imbalanceRatio: fp.imbalanceRatio ?? 3,
      minImbalanceRun: fp.minImbalanceRun ?? 3,
    };
    const fpDef = { source: "builtin" as const, id: "footprint" };
    sources.set("fp:stacked_buy", {
      label: t("Footprint: Stacked imbalance, buyers"),
      operand: { kind: "alertcondition", definition: fpDef, params: fpParams, condition: "stacked_buy" },
    });
    sources.set("fp:stacked_sell", {
      label: t("Footprint: Stacked imbalance, sellers"),
      operand: { kind: "alertcondition", definition: fpDef, params: fpParams, condition: "stacked_sell" },
    });
  }
  const isBrickChart = Boolean(chart && BRICK_TYPES.includes(chart.document.chartType));
  if (chart && chartMatchesTarget && !isWatchlist && !isBrickChart) {
    const drawingChartId = chart.chartId;
    for (const drawing of chart.document.drawings[chart.drawingGroup] ?? []) {
      if (ALERT_TOOLS.includes(drawing.tool)) {
        sources.set(`drw:${drawing.id}`, {
          label: drawing.name ?? overlayTool(drawing.tool).label,
          operand: { kind: "drawing", chartId: drawingChartId, drawingId: drawing.id },
        });
      }
    }
  }
  return ensureExistingOperands(sources, existing, priceSymbol, isWatchlist);
}

const wallOf = (ms: number) => new Date(ms - new Date(ms).getTimezoneOffset() * 60_000).toISOString().slice(0, 16);

function PlaceholderMenu({ groups, onSelect }: { groups: AlertPlaceholderGroup[]; onSelect: (token: string) => void }) {
  const listRef = useRef<HTMLDivElement | null>(null);
  const [cue, setCue] = useState({ up: false, down: false });
  const itemCount = groups.reduce((sum, group) => sum + group.items.length, 0);
  const syncCue = useCallback(() => {
    const el = listRef.current;
    if (!el) return;
    const up = el.scrollTop > 2;
    const down = el.scrollTop + el.clientHeight < el.scrollHeight - 2;
    setCue(prev => (prev.up === up && prev.down === down ? prev : { up, down }));
  }, []);
  useEffect(() => {
    syncCue();
    const el = listRef.current;
    if (!el) return;
    const frame = requestAnimationFrame(syncCue);
    const observer = typeof ResizeObserver !== "undefined" ? new ResizeObserver(syncCue) : null;
    observer?.observe(el);
    return () => {
      cancelAnimationFrame(frame);
      observer?.disconnect();
    };
  }, [itemCount, syncCue]);
  return <div className="chart-placeholder-wrap" data-scroll-up={cue.up ? "" : undefined} data-scroll-down={cue.down ? "" : undefined}>
    <div ref={listRef} className="chart-placeholder-menu" onScroll={syncCue}>
      {groups.map(group => (
        <div key={group.id} className="chart-placeholder-group">
          <div className="chart-placeholder-head">{group.label}</div>
          {group.items.map(item => (
            <div key={`${group.id}:${item.token}:${item.secondaryToken ?? ""}`} className="chart-placeholder-row">
              <TxButton variant="row" size="sm" type="button" className="chart-placeholder-btn" onClick={() => onSelect(item.token)}>
                <span className="chart-placeholder-label">{item.label}</span>
                <code className="chart-placeholder-code">{item.token}</code>
              </TxButton>
              {item.secondaryToken && (
                <TxButton variant="quiet" size="sm" type="button" className="chart-placeholder-alt" onClick={() => onSelect(item.secondaryToken!)}>
                  <code>{item.secondaryToken}</code>
                </TxButton>
              )}
            </div>
          ))}
        </div>
      ))}
    </div>
    {cue.down && <span className="chart-placeholder-more" aria-hidden="true"><TxIcon name="chevron-down" width={12} height={12} /></span>}
  </div>;
}

export function AlertDialog({ ctx, panelId, chartId, alertId, cloneFromAlertId, initialError, price, drawingId }: {
  ctx: ModuleContext;
  panelId: string;
  chartId: string;
  alertId?: string;
  cloneFromAlertId?: string;
  initialError?: string;
  price?: number;
  drawingId?: string;
}) {
  const existing = useStore(state => alertId ? state.alerts[alertId] : undefined);
  const cloneSource = useStore(state => !alertId && cloneFromAlertId ? state.alerts[cloneFromAlertId] : undefined);
  const templateAlert = existing ?? cloneSource;
  const preferredChartId = templateAlert?.target.kind === "series" && templateAlert.target.chartId
    ? templateAlert.target.chartId
    : chartId;
  const entry = useStore(state => state.charts[preferredChartId] ?? state.charts[chartId]);
  const chart = entry?.chart;
  const alertsLoaded = useStore(state => state.health !== null || Object.keys(state.alerts).length > 0);
  const defaults = useStore(state => state.alertDefaults);
  const watchlists = useStore(state => state.watchlists);
  const catalog = useStore(state => state.catalog);
  const templateInstrumentId = templateAlert?.target.kind === "series"
    ? templateAlert.target.instrument.instrumentId
    : undefined;
  const initialMatchingEntry = !templateInstrumentId || chart?.document.instrument.instrumentId === templateInstrumentId
    ? entry
    : undefined;
  const initialLast = initialMatchingEntry?.feed.bars.close[initialMatchingEntry.feed.bars.close.length - 1] ?? 0;

  const [spec, setSpec] = useState<AlertSpec | null>(() => {
    if (alertId) return existing ? specOf(existing) : null;
    if (cloneFromAlertId) return cloneSource ? cloneAlertSpec(cloneSource) : null;
    if (!chart) return null;
    const isBrick = BRICK_TYPES.includes(chart.document.chartType);
    const useDrawing = Boolean(drawingId && !isBrick);
    return {
      target: { kind: "series", instrument: chart.document.instrument, series: chart.document.series, chartId },
      conditions: [{ left: useDrawing ? { kind: "drawing", chartId, drawingId: drawingId! } : { kind: "price", field: "close" }, op: "crossing", right: useDrawing ? { kind: "price", field: "close" } : { kind: "value", value: price ?? initialLast } }],
      frequency: "once", expiresAt: null, message: "", name: null,
      channels: {
        toast: defaults?.toast ?? true,
        sound: defaults?.sound ?? true,
        mobile: defaults?.mobile ?? false,
        soundId: defaults?.soundId ?? "default",
        soundDuration: defaults?.soundDuration ?? 0,
        soundVolume: defaults?.soundVolume ?? 80,
      },
    };
  });
  const targetInstrumentId = spec?.target.kind === "series"
    ? spec.target.instrument.instrumentId
    : templateInstrumentId;
  const matchingEntry = !targetInstrumentId || chart?.document.instrument.instrumentId === targetInstrumentId
    ? entry
    : undefined;
  const last = matchingEntry?.feed.bars.close[matchingEntry.feed.bars.close.length - 1] ?? 0;
  const [openEnded, setOpenEnded] = useState<boolean>(() => !spec?.expiresAt);
  const [expiryDraft, setExpiryDraft] = useState<string>(() => spec?.expiresAt ? wallOf(spec.expiresAt) : "");
  const [sounds, setSounds] = useState<SoundEntry[]>([]);
  const [uploading, setUploading] = useState(false);
  const [playingPreview, setPlayingPreview] = useState(false);
  const [busy, setBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(() => initialError ?? null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const messageRef = useRef<HTMLTextAreaElement | null>(null);
  const messageSelectionRef = useRef<{ start: number; end: number } | null>(null);
  const [placeholdersOpen, setPlaceholdersOpen] = useState(false);
  const previewTimerRef = useRef<number | null>(null);
  const initializedRef = useRef<boolean>(spec !== null);
  const initialRevisionRef = useRef<number | null>(existing?.revision ?? null);
  const mobileTouchedRef = useRef(false);
  const resolvedMobileRef = useRef<boolean | null>(null);
  const draftTfForSources = spec
    ? (spec.target.kind === "series" ? (spec.target.series.timeframe ?? chart?.document.series.timeframe ?? "1d") : spec.target.timeframe)
    : templateAlert
      ? (templateAlert.target.kind === "series" ? (templateAlert.target.series.timeframe ?? "1d") : templateAlert.target.timeframe)
      : (chart?.document.series.timeframe ?? "1d");
  const draftIsWatchlist = spec ? spec.target.kind === "watchlist" : templateAlert?.target.kind === "watchlist";
  const sources = useSources(ctx, chartId, templateAlert, draftTfForSources, Boolean(draftIsWatchlist));
  const clearPreviewTimer = () => {
    if (previewTimerRef.current !== null) {
      window.clearTimeout(previewTimerRef.current);
      previewTimerRef.current = null;
    }
  };

  // Handle openTarget ("alert:<id>") arriving before workspace snapshot populates state.alerts.
  useEffect(() => {
    if (initializedRef.current) return;
    if (alertId && existing) {
      initializedRef.current = true;
      initialRevisionRef.current = existing.revision;
      const next = specOf(existing);
      setSpec(next);
      setOpenEnded(!next.expiresAt);
      setExpiryDraft(next.expiresAt ? wallOf(next.expiresAt) : "");
    } else if (!alertId && cloneFromAlertId && cloneSource) {
      initializedRef.current = true;
      const next = cloneAlertSpec(cloneSource);
      setSpec(next);
      setOpenEnded(!next.expiresAt);
      setExpiryDraft(next.expiresAt ? wallOf(next.expiresAt) : "");
    } else if (!alertId && !cloneFromAlertId && chart) {
      initializedRef.current = true;
      const isBrick = BRICK_TYPES.includes(chart.document.chartType);
      const useDrawing = Boolean(drawingId && !isBrick);
      setSpec({
        target: { kind: "series", instrument: chart.document.instrument, series: chart.document.series, chartId },
        conditions: [{ left: useDrawing ? { kind: "drawing", chartId, drawingId: drawingId! } : { kind: "price", field: "close" }, op: "crossing", right: useDrawing ? { kind: "price", field: "close" } : { kind: "value", value: price ?? last } }],
        frequency: "once", expiresAt: null, message: "", name: null,
        channels: {
          toast: defaults?.toast ?? true,
          sound: defaults?.sound ?? true,
          mobile: resolvedMobileRef.current ?? defaults?.mobile ?? false,
          soundId: defaults?.soundId ?? "default",
          soundDuration: defaults?.soundDuration ?? 0,
          soundVolume: defaults?.soundVolume ?? 80,
        },
      });
    }
  }, [alertId, cloneFromAlertId, cloneSource, existing, chart, chartId, drawingId, price, last, defaults]);

  useEffect(() => {
    if (alertId || cloneFromAlertId) return;
    let cancelled = false;
    const workspaceId = ctx.workspace.identity.get()?.workspaceId ?? "global";
    const platform = Platform.createClient(ctx);
    void Promise.all([
      platform["notifications.channels"]({}),
      platform["settings.read"]({ module: "chart", workspaceId, keys: ["alertMobile"] }),
    ]).then(([channels, settings]) => {
      const nextMobile = resolveNewAlertMobileDefault(settings, channels);
      resolvedMobileRef.current = nextMobile;
      if (cancelled || mobileTouchedRef.current) return;
      setSpec(cur => cur && cur.channels.mobile !== nextMobile
        ? { ...cur, channels: { ...cur.channels, mobile: nextMobile } }
        : cur);
    }, () => undefined);
    return () => { cancelled = true; };
  }, [ctx, alertId, cloneFromAlertId]);

  useEffect(() => {
    setConfirmDelete(false);
  }, [spec, openEnded, expiryDraft]);

  useEffect(() => {
    post(ctx, "/sounds/list", {}).then(res => setSounds(res.sounds), () => undefined);
    return () => {
      clearPreviewTimer();
      void post(ctx, "/sounds/stop", {}).catch(() => undefined);
    };
  }, [ctx]);

  const close = () => {
    clearPreviewTimer();
    void post(ctx, "/sounds/stop", {}).catch(() => undefined);
    openOverlay(panelId, null);
  };

  if ((alertId && !existing) || (cloneFromAlertId && !spec && !cloneSource)) {
    const missingTitle = alertId ? t("Edit alert") : t("Alert");
    if (!alertsLoaded) {
      return <TxDialog open onOpenChange={open => { if (!open) close(); }} title={missingTitle}
        footer={<TxButton size="sm" onClick={close}>{t("Cancel")}</TxButton>}>
        <p className="chart-muted">{t("Loading…")}</p>
      </TxDialog>;
    }
    return <TxDialog open onOpenChange={open => { if (!open) close(); }} title={missingTitle}
      footer={<TxButton size="sm" onClick={close}>{t("Close")}</TxButton>}>
      <p className="chart-alert-error" role="alert">{t("Alert was not found")}</p>
    </TxDialog>;
  }
  if (!spec) return null;
  const condition = spec.conditions[0];
  const shape = OPS.find(item => item.op === condition.op)!;

  // Use the alert's OWN target symbol & timeframe when editing; fall back to chart when creating.
  const targetSymbol = spec.target.kind === "series"
    ? spec.target.instrument.displaySymbol
    : (watchlists[spec.target.watchlistId] ? watchlistDisplayName(watchlists[spec.target.watchlistId].name) : t("Watchlist"));
  const targetTfRaw = spec.target.kind === "series"
    ? (spec.target.series.timeframe ?? chart?.document.series.timeframe ?? "1d")
    : spec.target.timeframe;
  const targetTfNorm = normalizeAlertTimeframe(targetTfRaw);
  const timeframeOptions = ALERT_TIMEFRAMES.includes(targetTfNorm)
    ? ALERT_TIMEFRAMES
    : [targetTfNorm, ...ALERT_TIMEFRAMES];
  const autoMessage = `${targetSymbol} ${shape.label}`;
  const isWatchlist = spec.target.kind === "watchlist";
  const seriesOptionLabel = templateAlert?.target.kind === "series"
    ? templateAlert.target.instrument.displaySymbol
    : (chart?.document.instrument.displaySymbol ?? targetSymbol);

  const rawSoundId = spec.channels.soundId ?? defaults?.soundId ?? "default";
  const selectedSound = sounds.find(item => item.id === rawSoundId);
  const effectiveSoundId = sounds.length > 0 && !selectedSound ? "default" : rawSoundId;
  const effectiveDuration = spec.channels.soundDuration ?? defaults?.soundDuration ?? 0;
  const effectiveVolume = spec.channels.soundVolume ?? defaults?.soundVolume ?? 80;

  const previewSound = () => {
    clearPreviewTimer();
    if (playingPreview) {
      setPlayingPreview(false);
      void post(ctx, "/sounds/stop", {}).catch(() => undefined);
      return;
    }
    setPlayingPreview(true);
    setError(null);
    void post(ctx, "/sounds/preview", { soundId: effectiveSoundId, volume: effectiveVolume, duration: effectiveDuration })
      .then(() => {
        const ms = effectiveDuration > 0 ? effectiveDuration * 1000 : Math.max(800, Math.round((selectedSound?.duration ?? 1) * 1000));
        previewTimerRef.current = window.setTimeout(() => {
          previewTimerRef.current = null;
          setPlayingPreview(false);
        }, ms);
      }, failed => { setPlayingPreview(false); setError(message(failed)); });
  };

  const uploadCustomSound = async (file: File) => {
    setUploading(true);
    setError(null);
    try {
      const data = await fileToWavBase64(file);
      const baseName = file.name.replace(/\.[^.]+$/, "").slice(0, 80) || t("Custom sound");
      const created = await post(ctx, "/sounds/upload", { name: baseName, data });
      setSounds(prev => [...prev, created]);
      setSpec(cur => cur ? { ...cur, channels: { ...cur.channels, sound: true, soundId: created.id } } : cur);
    } catch (failed) {
      setError(message(failed));
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const deleteCustomSound = (soundId: string) => {
    setError(null);
    void post(ctx, "/sounds/delete", { soundId }).then(() => {
      setSounds(prev => prev.filter(item => item.id !== soundId));
      setSpec(cur => cur ? { ...cur, channels: { ...cur.channels, soundId: "default" } } : cur);
    }, failed => setError(message(failed)));
  };

  const save = () => {
    if (busy || deleting) return;
    setBusy(true); setError(null);
    const expiresAt = openEnded ? null : parseExpiryInput(expiryDraft);
    if (!openEnded && expiresAt === null) {
      setBusy(false);
      setError(t("Choose a valid expiration date and time"));
      return;
    }
    if (!supportsFootprintAlertTimeframe(targetTfNorm) && spec.conditions.some(conditionUsesFootprint)) {
      setBusy(false);
      setError(t("Footprint alerts support intraday and daily timeframes only"));
      return;
    }
    // Watchlist alerts leave empty message empty so backend fills each firing symbol dynamically.
    const msg = spec.message.trim() ? spec.message : (isWatchlist ? "" : autoMessage);
    const channels = effectiveSoundId !== rawSoundId ? { ...spec.channels, soundId: effectiveSoundId } : spec.channels;
    const body: AlertSpec = { ...spec, channels, expiresAt, message: msg };
    const revision = initialRevisionRef.current ?? existing?.revision;
    (existing ? post(ctx, "/alerts/update", { alertId: existing.id, revision: revision!, spec: body }) : post(ctx, "/alerts/create", { spec: body }))
      .then(close, failed => { setBusy(false); setError(message(failed)); });
  };

  // Deleting takes a second click on the button (the first asks for confirmation), matching TradingView's chart alert flow.
  const remove = () => {
    if (!existing || busy || deleting) return;
    if (!confirmDelete) { setConfirmDelete(true); return; }
    setDeleting(true); setError(null);
    post(ctx, "/alerts/delete", { alertId: existing.id }).then(close, failed => { setDeleting(false); setError(message(failed)); });
  };

  const eligibleWatchlists = Object.values(watchlists).filter(isChartWatchlistEligible);
  const watchlistId = spec.target.kind === "watchlist" ? spec.target.watchlistId : "";
  const seriesTargetForRevert = templateAlert?.target.kind === "series"
    ? templateAlert.target
    : chart ? { kind: "series" as const, instrument: chart.document.instrument, series: chart.document.series, chartId } : null;

  return <TxDialog open onOpenChange={open => { if (!open) close(); }}
    title={existing ? t("Edit alert on {symbol}", { symbol: targetSymbol }) : t("Create alert on {symbol}", { symbol: targetSymbol })}
    footer={<>{existing && <TxButton size="sm" variant="quiet" className="chart-alert-delete" disabled={busy} loading={deleting} onClick={remove}>{confirmDelete ? t("Delete alert?") : t("Delete")}</TxButton>}
      <span className="chart-alert-error chart-alert-footer-error" role={error ? "alert" : undefined}>{error}</span><TxButton size="sm" onClick={close}>{t("Cancel")}</TxButton>
      <TxButton size="sm" variant="primary" loading={busy} disabled={deleting} onClick={save}>{existing ? t("Save") : t("Create")}</TxButton></>}>
    <div className="chart-form chart-settings-form chart-alert-form">
      {(eligibleWatchlists.length > 0 || isWatchlist) && <TxField label={t("Symbols")} layout="inline">
        <TxSelect aria-label={t("Symbols")} value={watchlistId} onChange={event => {
          const val = event.target.value;
          if (val) {
            setSpec({
              ...spec,
              target: { kind: "watchlist", watchlistId: val, timeframe: targetTfNorm },
              conditions: stripDrawingOperands(spec.conditions, last),
            });
          } else if (seriesTargetForRevert) {
            setSpec({
              ...spec,
              target: {
                ...seriesTargetForRevert,
                series: { ...seriesTargetForRevert.series, timeframe: targetTfNorm },
              },
            });
          }
        }}>
          {seriesTargetForRevert && <option value="">{seriesOptionLabel}</option>}
          {eligibleWatchlists.map(list => <option key={list.id} value={list.id}>{watchlistAlertLabel(list.name)}</option>)}
        </TxSelect>
      </TxField>}
      <TxField label={t("Condition")} layout="inline">
        <ConditionFields condition={condition} sources={sources} last={last} onChange={next => { setError(null); setSpec({ ...spec, conditions: replacePrimaryCondition(spec.conditions, next) }); }} />
        {spec.conditions.length > 1 && <span className="chart-muted">{t("+{count} additional condition(s) preserved", { count: spec.conditions.length - 1 })}</span>}
      </TxField>
      <TxField label={t("Interval")} layout="inline">
        <TxSelect aria-label={t("Interval")} title={t("The interval sets the bar length. With incoming quotes, the open bar can change before it closes.")} value={targetTfNorm} onChange={event => {
          const nextTf = event.target.value;
          setError(null);
          const nextTarget = spec.target.kind === "series"
            ? { ...spec.target, series: { ...spec.target.series, timeframe: nextTf } }
            : { ...spec.target, timeframe: nextTf };
          const dropFootprint = !supportsFootprintAlertTimeframe(nextTf) && conditionUsesFootprint(spec.conditions[0]);
          const nextConditions = dropFootprint
            ? replacePrimaryCondition(spec.conditions, { left: { kind: "price", field: "close" }, op: "crossing", right: { kind: "value", value: last } })
            : spec.conditions;
          setSpec({ ...spec, target: nextTarget, conditions: nextConditions });
        }}>
          {timeframeOptions.map(tf => <option key={tf} value={tf}>{timeframeLabel(tf)}</option>)}
        </TxSelect>
      </TxField>
      <TxField label={t("Trigger")} layout="inline">
        <TxSelect aria-label={t("Trigger")} value={spec.frequency} onChange={event => setSpec({ ...spec, frequency: event.target.value as Frequency })}>
          {FREQUENCIES.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}
        </TxSelect>
      </TxField>
      <TxField label={t("Expiration")} layout="inline"><div className="chart-style-row">
        <TxCheckbox label={t("Open-ended")} checked={openEnded} onCheckedChange={checked => {
          setError(null);
          setOpenEnded(checked);
          if (checked) {
            setSpec({ ...spec, expiresAt: null });
          } else {
            const nextMs = spec.expiresAt ?? (Date.now() + 30 * 86_400_000);
            setExpiryDraft(wallOf(nextMs));
            setSpec({ ...spec, expiresAt: nextMs });
          }
        }} />
        {!openEnded && <TxInput type="datetime-local" aria-label={t("Expires")} value={expiryDraft} onChange={event => {
          const raw = event.target.value;
          setError(null);
          setExpiryDraft(raw);
          const parsed = parseExpiryInput(raw);
          if (parsed !== null) setSpec({ ...spec, expiresAt: parsed });
        }} />}
      </div></TxField>
      <TxField label={t("Alert name")} layout="inline"><TxInput value={spec.name ?? ""} placeholder={autoMessage} onChange={event => setSpec({ ...spec, name: event.target.value || null })} /></TxField>
      <TxField label={t("Message")} layout="inline"><div className="chart-message-field">
        <TxTextarea ref={messageRef} rows={3} value={spec.message} placeholder={isWatchlist ? t("Auto per firing symbol") : autoMessage}
          onChange={event => {
            messageSelectionRef.current = { start: event.target.selectionStart, end: event.target.selectionEnd };
            setSpec({ ...spec, message: event.target.value });
          }}
          onSelect={event => {
            const el = event.currentTarget;
            messageSelectionRef.current = { start: el.selectionStart, end: el.selectionEnd };
          }}
          onKeyUp={event => {
            const el = event.currentTarget;
            messageSelectionRef.current = { start: el.selectionStart, end: el.selectionEnd };
          }}
          onClick={event => {
            const el = event.currentTarget;
            messageSelectionRef.current = { start: el.selectionStart, end: el.selectionEnd };
          }}
          onBlur={event => {
            const el = event.currentTarget;
            messageSelectionRef.current = { start: el.selectionStart, end: el.selectionEnd };
          }} />
        <div className="chart-placeholder-bar">
          <TxPopover open={placeholdersOpen} onOpenChange={setPlaceholdersOpen} label={t("Insert placeholder")} align="start" className="chart-placeholder-pop"
            trigger={<TxButton size="sm" variant="quiet" type="button" aria-label={t("Insert placeholder")}>{t("Insert placeholder")}<TxIcon name="chevron-down" width={12} height={12} /></TxButton>}>
            <PlaceholderMenu
              groups={buildAlertPlaceholderGroups(spec.conditions, matchingEntry, catalog)}
              onSelect={token => {
                const next = insertPlaceholderAtCursor(spec.message, token, messageSelectionRef.current);
                messageSelectionRef.current = { start: next.cursor, end: next.cursor };
                setSpec(cur => cur ? { ...cur, message: next.value } : cur);
                setPlaceholdersOpen(false);
                requestAnimationFrame(() => {
                  const el = messageRef.current;
                  if (el) {
                    el.focus();
                    el.setSelectionRange(next.cursor, next.cursor);
                  }
                });
              }}
            />
          </TxPopover>
        </div>
      </div></TxField>
      <TxField label={t("Notifications")} layout="inline"
        hint={t("Sends via configured notification channels in Settings → Notifications.")}>
        <div className="chart-style-row">
          <TxCheckbox label={t("Show popup")} checked={spec.channels.toast} onCheckedChange={toast => setSpec({ ...spec, channels: { ...spec.channels, toast } })} />
          <TxCheckbox label={t("Play sound")} checked={spec.channels.sound} onCheckedChange={sound => setSpec({ ...spec, channels: { ...spec.channels, sound } })} />
          <TxCheckbox label={t("Push via channels")} checked={spec.channels.mobile} onCheckedChange={mobile => {
            mobileTouchedRef.current = true;
            setSpec({ ...spec, channels: { ...spec.channels, mobile } });
          }} />
        </div>
      </TxField>
      {spec.channels.sound && <>
        <TxField label={t("Alert sound")} layout="inline">
          <div className="chart-sound-row">
            <TxSelect aria-label={t("Alert sound")} value={effectiveSoundId}
              onChange={event => setSpec({ ...spec, channels: { ...spec.channels, soundId: event.target.value } })}>
              {(sounds.length ? sounds : [{ id: "default", name: "Default", builtin: true, duration: 0.6 }]).map(item =>
                <option key={item.id} value={item.id}>{soundDisplayName(item)}</option>)}
            </TxSelect>
            <TxButton size="sm" onClick={previewSound}>{playingPreview ? t("Stop") : t("Preview")}</TxButton>
            <TxButton size="sm" loading={uploading} onClick={() => fileInputRef.current?.click()}>{t("Upload…")}</TxButton>
            {selectedSound && !selectedSound.builtin && (
              <TxIconButton size="sm" icon="trash" label={t("Delete sound")} onClick={() => deleteCustomSound(selectedSound.id)} />
            )}
            <TxInput ref={fileInputRef} type="file" hidden accept="audio/*"
              onChange={event => { const file = event.target.files?.[0]; if (file) void uploadCustomSound(file); }} />
          </div>
        </TxField>
        <TxField label={t("Sound duration")} layout="inline">
          <div className="chart-sound-duration-row">
            <TxSelect aria-label={t("Sound duration")} value={DURATION_PRESETS.includes(effectiveDuration) ? String(effectiveDuration) : "custom"}
              onChange={event => {
                const raw = event.target.value;
                if (raw === "custom") return;
                setSpec({ ...spec, channels: { ...spec.channels, soundDuration: Number(raw) } });
              }}>
              <option value="0">{t("Play once")}</option>
              <option value="3">{t("{n} seconds", { n: 3 })}</option>
              <option value="5">{t("{n} seconds", { n: 5 })}</option>
              <option value="10">{t("{n} seconds", { n: 10 })}</option>
              <option value="15">{t("{n} seconds", { n: 15 })}</option>
              <option value="30">{t("{n} seconds", { n: 30 })}</option>
              {!DURATION_PRESETS.includes(effectiveDuration) && <option value="custom">{t("{n} seconds", { n: effectiveDuration })}</option>}
            </TxSelect>
            <NumericDraftInput value={effectiveDuration} min={0} max={60} integer ariaLabel={t("Sound duration (seconds)")} suffix={t("s")}
              onCommit={next => setSpec({ ...spec, channels: { ...spec.channels, soundDuration: next } })} />
          </div>
        </TxField>
        <TxField label={t("Sound volume")} layout="inline">
          <TxSlider min={0} max={100} step={1} suffix="%" value={effectiveVolume}
            onValueChange={soundVolume => setSpec({ ...spec, channels: { ...spec.channels, soundVolume } })} />
        </TxField>
      </>}
    </div>
  </TxDialog>;
}
