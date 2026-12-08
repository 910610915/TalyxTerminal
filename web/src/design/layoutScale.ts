/* Layout scale: how large the whole window's layout is drawn (Settings › General › Appearance).
   The value is the platform's global setting `layoutScale` (80–150%, 100% standard); this module only applies it.

   The desktop app is scaled by the window's own web view (WebView2 `ZoomFactor`): that is a real page zoom, so text
   and the chart's canvas stay crisp and `100dvh`-sized layouts keep fitting the window. The desktop host pre-applies
   the saved `ZoomFactor` before loading the UI so there is no startup flash or double-zoom. A workspace frame inherits
   its window's zoom, so only the top window applies it (a detached workspace window is such a top window too).
   In a plain browser (the dev preview) there is no native page-zoom API, so the document root is scaled with CSS zoom
   and `--tx-ui-scale` lets viewport-sized surfaces compensate cleanly. */
import { reportFrontendError } from "../applicationErrorDiagnostics";

export const LAYOUT_SCALE_SETTING = "layoutScale";
export const DEFAULT_LAYOUT_SCALE = 100;
export const MIN_LAYOUT_SCALE = 80;
export const MAX_LAYOUT_SCALE = 150;

/** The setting as the declaration bounds it: a whole percentage in range, anything else the default. */
export function clampLayoutScale(value: unknown): number {
  const number = typeof value === "number" && Number.isFinite(value) ? Math.round(value) : DEFAULT_LAYOUT_SCALE;
  return Math.min(MAX_LAYOUT_SCALE, Math.max(MIN_LAYOUT_SCALE, number));
}

type DesktopWindowLike = {
  talyxDesktop?: { setZoom?: (factor: number) => Promise<unknown> };
  pywebview?: unknown;
  chrome?: { webview?: unknown };
};

/** The desktop bridge when this document belongs to a top-level window (a workspace frame inherits its window). */
function desktopWindow(): { setZoom?: (factor: number) => Promise<unknown> } | undefined {
  if (typeof window === "undefined" || window.top !== window) return undefined;
  return (window as unknown as DesktopWindowLike).talyxDesktop;
}

/** True when hosted inside the desktop WebView2 shell, even before adapter.js injects `window.talyxDesktop`. */
function isDesktopWebView(): boolean {
  if (typeof window === "undefined" || window.top !== window) return false;
  const win = window as unknown as DesktopWindowLike;
  return Boolean(win.talyxDesktop?.setZoom || win.pywebview || win.chrome?.webview);
}

/** Whether this document itself takes the zoom (true for a top-level window). */
function scalesOwnDocument(): boolean {
  return typeof window === "undefined" || window.top === window;
}

let current = DEFAULT_LAYOUT_SCALE;
let synced = false;
let attachedWindow: Window | null = null;

export function layoutScale(): number {
  return current;
}

/** Applies a value to this window; a workspace frame does nothing, because the window showing it scales it. */
export function applyLayoutScale(raw: unknown): number {
  const scale = clampLayoutScale(raw);
  current = scale;
  synced = true;
  if (typeof document === "undefined" || !scalesOwnDocument()) return scale;
  const factor = scale / 100;
  const desktop = desktopWindow();
  if (desktop?.setZoom) {
    // The window's web view zooms the page itself; clear any CSS fallback so the two never multiply.
    const root = document.documentElement;
    root.style.removeProperty("zoom");
    root.style.removeProperty("--tx-ui-scale");
    delete root.dataset.uiScale;
    void desktop.setZoom(factor).catch((error: unknown) => {
      reportFrontendError("bootstrap", error, { layoutScale: scale });
    });
    return scale;
  }
  if (isDesktopWebView()) {
    // Desktop WebView2 already pre-applied ZoomFactor before page load; wait for talyx-desktop-ready instead of
    // stacking CSS zoom on top of WebView2 ZoomFactor.
    const root = document.documentElement;
    root.style.removeProperty("zoom");
    root.style.removeProperty("--tx-ui-scale");
    delete root.dataset.uiScale;
    return scale;
  }
  // Dev preview in a plain browser: approximate the page zoom with CSS on the root. The scale variable lets
  // full-window surfaces size themselves against the still-unscaled viewport units.
  const root = document.documentElement;
  root.style.setProperty("--tx-ui-scale", String(factor));
  if (scale === DEFAULT_LAYOUT_SCALE) {
    root.style.removeProperty("zoom");
    delete root.dataset.uiScale;
  } else {
    root.style.zoom = String(factor);
    root.dataset.uiScale = "";
  }
  return scale;
}

/** Registers the desktop bridge listener and initializes plain-browser CSS defaults without clobbering
    WebView2's pre-applied ZoomFactor before the Host's saved setting arrives. */
export function initLayoutScale(): void {
  if (typeof window !== "undefined" && attachedWindow !== window) {
    attachedWindow = window;
    window.addEventListener("talyx-desktop-ready", () => {
      if (synced) applyLayoutScale(current);
    });
  }
  if (!isDesktopWebView()) {
    current = DEFAULT_LAYOUT_SCALE;
    if (typeof document !== "undefined" && scalesOwnDocument()) {
      const root = document.documentElement;
      root.style.setProperty("--tx-ui-scale", "1");
      root.style.removeProperty("zoom");
      delete root.dataset.uiScale;
    }
  }
}

type Bridge = {
  call(name: string, input: unknown): Promise<unknown>;
  subscribe(name: string, params: unknown, callback: (item: unknown) => void): Promise<unknown>;
  onReconnect?(listener: () => void): () => void;
};

/** Follows the setting in this window; only a top-level window applies it (a workspace frame inherits it). */
export async function followLayoutScale(bridge: Bridge, workspaceId: string | null): Promise<void> {
  if (typeof document === "undefined" || !scalesOwnDocument()) return;
  const layer = workspaceId ?? "global";
  const read = async () => {
    const result = await bridge.call("platform.settings.read", {
      module: "platform",
      keys: [LAYOUT_SCALE_SETTING],
      workspaceId: layer,
    }) as { values: { layoutScale?: { value: unknown } } };
    applyLayoutScale(result.values.layoutScale?.value);
  };
  const safeRead = () => {
    void read().catch((error: unknown) => reportFrontendError("bootstrap", error));
  };
  await bridge.subscribe("platform.settings.changes", {}, item => {
    const change = item as { module: string; workspaceId: string; keys: string[] };
    if (change.module === "platform" && change.keys.includes(LAYOUT_SCALE_SETTING)
      && (change.workspaceId === "global" || change.workspaceId === layer)) safeRead();
  });
  bridge.onReconnect?.(safeRead);
  await read();
}
