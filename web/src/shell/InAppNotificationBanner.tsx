import { useCallback, useEffect, useRef, useState } from "react";
import { intlLocale, translator, TxButton, TxIconButton, type Json, type Platform, type Subscription } from "@talyx/sdk";
import { platformRuntime } from "../kernel/runtime";
import { t } from "./i18n";
import type { PanelNavigation } from "./workspaceWindows";

export type InAppBannerItem = Platform.InAppBanner;

export const BANNER_DURATION_MS = 7000;
export const MAX_BANNERS = 50;
export const BANNER_WINDOW_CHANNEL = "talyx-banner-window";
export const ACTIVE_WINDOW_STORAGE_KEY = "talyx:active-banner-window";
export const BANNER_WINDOW_ACTIVE_EVENT = "talyx:window-active";

interface ActiveWindowClaim {
  id: string;
  ts: number;
}

export interface BannerWindowEnvironment {
  windowId: string;
  now: () => number;
  isVisible: () => boolean;
  hasFocus: () => boolean;
  readStorage: () => string | null;
  writeStorage: (value: string | null) => void;
  channel: Pick<BroadcastChannel, "postMessage" | "close"> & {
    onmessage: ((event: MessageEvent) => void) | null;
  } | null;
}

/** Coordinates active-window ownership across multiple TALYX windows/tabs so banners only appear once. */
export class ActiveBannerWindowGate {
  private activeId: string | null = null;

  constructor(private readonly env: BannerWindowEnvironment) {
    this.activeId = this.readStoredId();
    if (this.env.channel) {
      this.env.channel.onmessage = event => this.onChannelMessage(event.data);
    }
    if (this.env.isVisible() && (this.env.hasFocus() || this.activeId === null)) {
      this.claim();
    }
  }

  private readStoredId(): string | null {
    try {
      const raw = this.env.readStorage();
      if (!raw) return null;
      const parsed = JSON.parse(raw) as Partial<ActiveWindowClaim>;
      return typeof parsed.id === "string" && parsed.id ? parsed.id : null;
    } catch {
      return null;
    }
  }

  private onChannelMessage(data: unknown): void {
    if (!data || typeof data !== "object") return;
    const msg = data as { type?: string; id?: string };
    if (msg.type === "claim" && typeof msg.id === "string") {
      this.activeId = msg.id;
    } else if (msg.type === "release" && typeof msg.id === "string") {
      if (this.activeId === msg.id) {
        this.activeId = null;
        if (this.env.isVisible()) this.claim();
      }
    }
  }

  claim(): void {
    if (!this.env.isVisible()) return;
    const claim: ActiveWindowClaim = { id: this.env.windowId, ts: this.env.now() };
    this.activeId = claim.id;
    try {
      this.env.writeStorage(JSON.stringify(claim));
    } catch { /* storage unavailable */ }
    try {
      this.env.channel?.postMessage({ type: "claim", ...claim });
    } catch { /* channel closed */ }
  }

  release(): void {
    const stored = this.readStoredId();
    if (this.activeId === this.env.windowId) this.activeId = null;
    if (stored === this.env.windowId) {
      try {
        this.env.writeStorage(null);
      } catch { /* storage unavailable */ }
    }
    try {
      this.env.channel?.postMessage({ type: "release", id: this.env.windowId });
    } catch { /* channel closed */ }
  }

  onVisibilityChange(): void {
    if (!this.env.isVisible()) {
      this.release();
      return;
    }
    if (this.env.hasFocus() || this.activeId === null || this.readStoredId() === null) {
      this.claim();
    }
  }

  syncFromStorage(): void {
    const stored = this.readStoredId();
    if (stored !== null) {
      this.activeId = stored;
    } else {
      this.activeId = null;
      if (this.env.isVisible()) this.claim();
    }
  }

  shouldAcceptBanner(): boolean {
    if (!this.env.isVisible()) return false;
    if (this.env.hasFocus()) {
      this.claim();
      return true;
    }
    const stored = this.readStoredId();
    const leader = stored ?? this.activeId;
    if (leader === null) {
      this.claim();
      return true;
    }
    this.activeId = leader;
    return leader === this.env.windowId;
  }

  dispose(): void {
    this.release();
    if (this.env.channel) {
      this.env.channel.onmessage = null;
      this.env.channel.close();
    }
  }
}

export interface TimedBanner {
  banner: InAppBannerItem;
  remainingMs: number;
}

export interface BannerQueueState {
  items: TimedBanner[];
  expanded: boolean;
  hovered: boolean;
  lastTickAt: number | null;
}

export function createBannerQueueState(): BannerQueueState {
  return { items: [], expanded: false, hovered: false, lastTickAt: null };
}

export function isBannerQueuePaused(state: BannerQueueState): boolean {
  return state.expanded || state.hovered || state.items.length === 0;
}

/** Deduct elapsed time when running, returning updated items (still un-filtered unless `prune` is true). */
export function advanceBannerQueue(state: BannerQueueState, now: number, prune = true): BannerQueueState {
  if (isBannerQueuePaused(state) || state.lastTickAt === null) {
    return { ...state, lastTickAt: isBannerQueuePaused(state) ? null : now };
  }
  const elapsed = Math.max(0, now - state.lastTickAt);
  let nextItems = state.items.map(entry => ({ ...entry, remainingMs: Math.max(0, entry.remainingMs - elapsed) }));
  if (prune) nextItems = nextItems.filter(entry => entry.remainingMs > 0);
  const nextExpanded = nextItems.length > 1 ? state.expanded : false;
  return {
    items: nextItems,
    expanded: nextExpanded,
    hovered: state.hovered,
    lastTickAt: nextItems.length > 0 && !nextExpanded && !state.hovered ? now : null,
  };
}

export function enqueueBanner(
  state: BannerQueueState,
  banner: InAppBannerItem,
  now: number,
  durationMs = BANNER_DURATION_MS,
): BannerQueueState {
  const advanced = advanceBannerQueue(state, now, true);
  if (advanced.items.some(entry => entry.banner.id === banner.id)) return advanced;
  const items = [{ banner, remainingMs: durationMs }, ...advanced.items].slice(0, MAX_BANNERS);
  return {
    ...advanced,
    items,
    lastTickAt: advanced.expanded || advanced.hovered ? null : now,
  };
}

export function dismissBanner(state: BannerQueueState, id: string, now: number): BannerQueueState {
  const advanced = advanceBannerQueue(state, now, false);
  const items = advanced.items.filter(entry => entry.banner.id !== id);
  const expanded = items.length > 1 ? advanced.expanded : false;
  return {
    items,
    expanded,
    hovered: items.length > 0 ? advanced.hovered : false,
    lastTickAt: items.length > 0 && !expanded && !advanced.hovered ? now : null,
  };
}

export function dismissAllBanners(): BannerQueueState {
  return createBannerQueueState();
}

export function setBannerExpanded(state: BannerQueueState, expanded: boolean, now: number): BannerQueueState {
  const advanced = advanceBannerQueue(state, now, false);
  const nextExpanded = expanded && advanced.items.length > 1;
  return {
    ...advanced,
    expanded: nextExpanded,
    lastTickAt: advanced.items.length > 0 && !nextExpanded && !advanced.hovered ? now : null,
  };
}

export function setBannerHovered(state: BannerQueueState, hovered: boolean, now: number): BannerQueueState {
  const advanced = advanceBannerQueue(state, now, false);
  return {
    ...advanced,
    hovered,
    lastTickAt: advanced.items.length > 0 && !advanced.expanded && !hovered ? now : null,
  };
}

export function nextExpiryDelayMs(state: BannerQueueState): number | null {
  if (isBannerQueuePaused(state)) return null;
  let min = Infinity;
  for (const entry of state.items) {
    if (entry.remainingMs < min) min = entry.remainingMs;
  }
  return Number.isFinite(min) ? Math.max(0, min) : null;
}

function formatBannerTime(iso: string): string {
  const parsed = Date.parse(iso);
  if (!Number.isFinite(parsed)) return "";
  return new Date(parsed).toLocaleTimeString(intlLocale(), { hour: "2-digit", minute: "2-digit" });
}

function createWindowGate(): ActiveBannerWindowGate {
  const windowId = typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
    ? crypto.randomUUID()
    : `win-${Math.random().toString(36).slice(2)}`;
  let channel: BroadcastChannel | null = null;
  try {
    if (typeof BroadcastChannel !== "undefined") channel = new BroadcastChannel(BANNER_WINDOW_CHANNEL);
  } catch {
    channel = null;
  }
  return new ActiveBannerWindowGate({
    windowId,
    now: () => Date.now(),
    isVisible: () => typeof document === "undefined" || document.visibilityState === "visible",
    hasFocus: () => typeof document !== "undefined" && typeof document.hasFocus === "function" && document.hasFocus(),
    readStorage: () => (typeof localStorage !== "undefined" ? localStorage.getItem(ACTIVE_WINDOW_STORAGE_KEY) : null),
    writeStorage: value => {
      if (typeof localStorage === "undefined") return;
      if (value === null) localStorage.removeItem(ACTIVE_WINDOW_STORAGE_KEY);
      else localStorage.setItem(ACTIVE_WINDOW_STORAGE_KEY, value);
    },
    channel,
  });
}

/** Floating top-right in-app notification banner stack mounted in the outer WorkspaceWindows shell. */
export function InAppNotificationBanner({ onNavigate }: { onNavigate: (target: PanelNavigation) => void }) {
  const [queue, setQueue] = useState<BannerQueueState>(createBannerQueueState);
  const gateRef = useRef<ActiveBannerWindowGate | null>(null);

  useEffect(() => {
    const gate = createWindowGate();
    gateRef.current = gate;
    const claim = () => gate.claim();
    const onStorage = (event: StorageEvent) => {
      if (event.key === ACTIVE_WINDOW_STORAGE_KEY || event.key === null) gate.syncFromStorage();
    };
    const visibility = () => gate.onVisibilityChange();
    const unload = () => gate.release();
    window.addEventListener("focus", claim);
    window.addEventListener("pointerdown", claim, true);
    window.addEventListener(BANNER_WINDOW_ACTIVE_EVENT, claim);
    window.addEventListener("storage", onStorage);
    document.addEventListener("visibilitychange", visibility);
    window.addEventListener("beforeunload", unload);
    return () => {
      window.removeEventListener("focus", claim);
      window.removeEventListener("pointerdown", claim, true);
      window.removeEventListener(BANNER_WINDOW_ACTIVE_EVENT, claim);
      window.removeEventListener("storage", onStorage);
      document.removeEventListener("visibilitychange", visibility);
      window.removeEventListener("beforeunload", unload);
      gate.dispose();
      gateRef.current = null;
    };
  }, []);

  useEffect(() => {
    const runtime = platformRuntime();
    let closed = false;
    let subscription: Subscription | null = null;
    void (async () => {
      await runtime.ready();
      if (closed) return;
      const sub = await runtime.bridge.subscribe("platform.notifications.banners", {}, item => {
        if (closed) return;
        if (gateRef.current && !gateRef.current.shouldAcceptBanner()) return;
        const banner = item as unknown as InAppBannerItem;
        setQueue(current => enqueueBanner(current, banner, Date.now()));
      });
      if (closed) {
        await sub.close();
      } else {
        subscription = sub;
      }
    })().catch(() => undefined);
    return () => {
      closed = true;
      void subscription?.close();
    };
  }, []);

  const delayMs = nextExpiryDelayMs(queue);
  useEffect(() => {
    if (delayMs === null) return;
    const timer = window.setTimeout(() => {
      setQueue(current => advanceBannerQueue(current, Date.now(), true));
    }, delayMs);
    return () => window.clearTimeout(timer);
  }, [delayMs, queue.lastTickAt, queue.items.length, queue.expanded, queue.hovered]);

  const handleDismiss = useCallback((id: string) => {
    setQueue(current => dismissBanner(current, id, Date.now()));
  }, []);

  const handleDismissAll = useCallback(() => {
    setQueue(dismissAllBanners());
  }, []);

  const handleOpen = useCallback((item: InAppBannerItem) => {
    if (!item.navigation) return;
    setQueue(current => dismissBanner(current, item.id, Date.now()));
    onNavigate({
      workspaceId: item.navigation.workspaceId,
      panel: item.navigation.panel,
      state: item.navigation.state as Json,
    });
  }, [onNavigate]);

  if (queue.items.length === 0) return null;

  const visible = queue.expanded ? queue.items : queue.items.slice(0, 1);
  const extraCount = queue.items.length - 1;

  return (
    <aside
      className="tx-root talyx-banner-stack"
      role="region"
      aria-label={t("Notifications")}
      data-expanded={queue.expanded ? "true" : "false"}
      onMouseEnter={() => setQueue(current => setBannerHovered(current, true, Date.now()))}
      onMouseLeave={() => setQueue(current => setBannerHovered(current, false, Date.now()))}
    >
      {queue.expanded && (
        <div className="talyx-banner-bar tx-glass">
          <span className="talyx-banner-count">{t("{count} notifications", { count: queue.items.length })}</span>
          <div className="talyx-banner-bar-actions">
            <TxButton size="sm" variant="quiet" onClick={() => setQueue(current => setBannerExpanded(current, false, Date.now()))}>
              {t("Collapse")}
            </TxButton>
            <TxButton size="sm" variant="quiet" onClick={handleDismissAll}>
              {t("Dismiss all")}
            </TxButton>
          </div>
        </div>
      )}
      <div className="talyx-banner-list" data-scrollable={queue.expanded ? "true" : undefined}>
        {visible.map(({ banner }) => {
          const moduleLabel = translator(banner.module)(banner.moduleName);
          const timeText = formatBannerTime(banner.createdAt);
          const clickable = Boolean(banner.navigation);
          const content = <>
            <div className="talyx-banner-meta">
              <span className="talyx-banner-module">{moduleLabel}</span>
              {timeText && <span className="talyx-banner-time">{timeText}</span>}
            </div>
            <div className="talyx-banner-title" title={banner.title}>{banner.title}</div>
            {banner.message && <div className="talyx-banner-message" title={banner.message}>{banner.message}</div>}
          </>;
          return (
            <div
              key={banner.id}
              className="talyx-banner-card tx-glass"
              data-clickable={clickable ? "true" : undefined}
              data-module={banner.module}
            >
              {clickable ? (
                <button type="button" className="talyx-banner-body" onClick={() => handleOpen(banner)}>
                  {content}
                </button>
              ) : (
                <div className="talyx-banner-body">{content}</div>
              )}
              <TxIconButton
                className="talyx-banner-close"
                size="sm"
                icon="close"
                label={t("Dismiss")}
                onClick={() => handleDismiss(banner.id)}
              />
            </div>
          );
        })}
      </div>
      {!queue.expanded && extraCount > 0 && (
        <div className="talyx-banner-bar tx-glass">
          <TxButton
            size="sm"
            variant="quiet"
            aria-expanded={false}
            onClick={() => setQueue(current => setBannerExpanded(current, true, Date.now()))}
          >
            +{extraCount}
          </TxButton>
          <TxButton size="sm" variant="quiet" onClick={handleDismissAll}>
            {t("Dismiss all")}
          </TxButton>
        </div>
      )}
    </aside>
  );
}
