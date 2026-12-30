import crypto from "node:crypto";
import path from "node:path";
import type { BrowserWindow } from "electron";
import type { DesktopWindowState } from "../../web/src/kernel/desktop";
import { isAllowedExternalUrl, isSameOrigin } from "./paths";
import {
  computeInsetLeftPx,
  computeTrafficLightPosition,
  DARK_BACKGROUND,
  DEFAULT_LAYOUT_SCALE,
  validateZoomFactor,
} from "./theme";

export const MIN_WINDOW_WIDTH = 960;
export const MIN_WINDOW_HEIGHT = 600;
export const DEFAULT_WINDOW_WIDTH = 1280;
export const DEFAULT_WINDOW_HEIGHT = 800;

export interface ManagedWindow {
  id: string;
  webContentsId: number;
  window: BrowserWindow;
  ready: boolean;
  listeningExit: boolean;
  zoomFactor: number;
  targetWorkspaceId: string | null;
  revealOnReady: boolean;
}

export interface WindowManagerOptions {
  uiUrl: string;
  installRoot: string;
  preloadPath: string;
  isQuitting: () => boolean;
  onExitWindowReset: (windowId: string) => void;
  platform?: NodeJS.Platform;
  createBrowserWindow?: (options: Electron.BrowserWindowConstructorOptions) => BrowserWindow;
  openExternal?: (url: string) => Promise<void>;
  attachContextMenu?: (win: BrowserWindow) => void;
}

function isBuiltInZoomShortcut(input: Electron.Input, platform: NodeJS.Platform): boolean {
  if (input.type !== "keyDown") return false;
  const mod = platform === "darwin" ? input.meta : input.control;
  if (!mod || input.alt) return false;
  return (
    input.key === "+"
    || input.key === "="
    || input.key === "-"
    || input.key === "_"
    || input.key === "0"
    || input.code === "Equal"
    || input.code === "Minus"
    || input.code === "Digit0"
    || input.code === "NumpadAdd"
    || input.code === "NumpadSubtract"
    || input.code === "Numpad0"
  );
}

/** Owns all TALYX BrowserWindow instances across Windows and macOS. */
function loadElectron(): typeof import("electron") {
  // Lazy require keeps WindowManager unit-testable under plain Node with injected adapters.
  return require("electron") as typeof import("electron");
}

export class WindowManager {
  backgroundColor = DARK_BACKGROUND;
  zoomFactor = DEFAULT_LAYOUT_SCALE / 100;

  private readonly uiUrl: string;
  private readonly installRoot: string;
  private readonly preloadPath: string;
  private readonly isQuitting: () => boolean;
  private readonly onExitWindowReset: (windowId: string) => void;
  private readonly platform: NodeJS.Platform;
  private readonly createBrowserWindow: (options: Electron.BrowserWindowConstructorOptions) => BrowserWindow;
  private readonly openExternal: (url: string) => Promise<void>;
  private readonly attachContextMenu: (win: BrowserWindow) => void;
  private readonly windows = new Map<number, ManagedWindow>();
  private readonly openingByWorkspace = new Map<string, Promise<ManagedWindow>>();
  private lastActiveId: string | null = null;
  private pendingActivate = false;
  private pendingWorkspaceId: string | null = null;

  constructor(options: WindowManagerOptions) {
    this.uiUrl = options.uiUrl;
    this.installRoot = options.installRoot;
    this.preloadPath = options.preloadPath;
    this.isQuitting = options.isQuitting;
    this.onExitWindowReset = options.onExitWindowReset;
    this.platform = options.platform ?? process.platform;
    this.createBrowserWindow = options.createBrowserWindow ?? ((opts) => new (loadElectron().BrowserWindow)(opts));
    this.openExternal = options.openExternal ?? ((url) => loadElectron().shell.openExternal(url));
    this.attachContextMenu = options.attachContextMenu ?? (() => undefined);
  }

  all(): ManagedWindow[] {
    return Array.from(this.windows.values()).filter((item) => !item.window.isDestroyed());
  }

  byWebContentsId(webContentsId: number): ManagedWindow | undefined {
    const entry = this.windows.get(webContentsId);
    if (!entry || entry.window.isDestroyed()) return undefined;
    return entry;
  }

  consumePendingActivation(): { activate: boolean; workspaceId: string | null } {
    const result = { activate: this.pendingActivate, workspaceId: this.pendingWorkspaceId };
    this.pendingActivate = false;
    this.pendingWorkspaceId = null;
    return result;
  }

  queueActivation(workspaceId?: string | null): void {
    this.pendingActivate = true;
    if (workspaceId) this.pendingWorkspaceId = workspaceId;
  }

  getChromeState(managed: ManagedWindow): DesktopWindowState {
    const win = managed.window;
    const maximized = !win.isDestroyed() && win.isMaximized();
    const fullScreen = !win.isDestroyed() && win.isFullScreen();
    const insetLeftPx = computeInsetLeftPx(this.platform, managed.zoomFactor, fullScreen);
    return { maximized, fullScreen, insetLeftPx };
  }

  private emitWindowState(managed: ManagedWindow): void {
    if (managed.window.isDestroyed()) return;
    managed.window.webContents.send("talyx:window-state-changed", this.getChromeState(managed));
  }

  private applyZoomToWindow(managed: ManagedWindow, factor: number): void {
    if (managed.window.isDestroyed()) return;
    managed.zoomFactor = factor;
    const wc = managed.window.webContents;
    if (Math.abs(wc.getZoomFactor() - factor) > 0.0001) {
      wc.setZoomFactor(factor);
    }
    if (this.platform === "darwin") {
      managed.window.setWindowButtonPosition(computeTrafficLightPosition(factor));
    }
    this.emitWindowState(managed);
  }

  private handleNavigation(event: { preventDefault: () => void }, url: string, isMainFrame: boolean): void {
    if (!isMainFrame && url === "about:blank") {
      return;
    }
    if (isSameOrigin(url, this.uiUrl)) {
      return;
    }
    event.preventDefault();
    if (isAllowedExternalUrl(url)) {
      void this.openExternal(url).catch((error) => {
        console.warn(`Failed to open external URL ${url}:`, error);
      });
    }
  }

  /** Apply validated renderer zoom request to one window and sync macOS traffic lights + left inset. */
  setWindowZoom(webContentsId: number, rawFactor: unknown): void {
    const factor = validateZoomFactor(rawFactor);
    const managed = this.byWebContentsId(webContentsId);
    if (!managed) return;
    this.zoomFactor = factor;
    this.applyZoomToWindow(managed, factor);
  }

  /** Apply updated global settings (theme background / zoom) to all existing open windows. */
  applyGlobalAppearance(backgroundColor: string, zoomFactor: number): void {
    this.backgroundColor = backgroundColor;
    this.zoomFactor = zoomFactor;
    for (const managed of this.all()) {
      managed.window.setBackgroundColor(backgroundColor);
      if (managed.ready) {
        this.applyZoomToWindow(managed, zoomFactor);
      }
    }
  }

  /** Focus an existing window showing `workspaceId`, or open a new window targeting it. */
  async openWindow(workspaceId?: string | null, opts: { hidden?: boolean } = {}): Promise<ManagedWindow> {
    if (!workspaceId) {
      return this.createWindow(null, opts);
    }
    const inflight = this.openingByWorkspace.get(workspaceId);
    if (inflight) {
      const managed = await inflight;
      if (!managed.window.isDestroyed()) {
        if (!opts.hidden) {
          managed.revealOnReady = true;
          this.bringToFront(managed);
        }
        if (managed.ready) {
          managed.window.webContents.send("talyx:workspace-requested", workspaceId);
        }
        return managed;
      }
    }

    const task = this.openOrFocusWorkspaceWindow(workspaceId, opts);
    this.openingByWorkspace.set(workspaceId, task);
    try {
      return await task;
    } finally {
      if (this.openingByWorkspace.get(workspaceId) === task) {
        this.openingByWorkspace.delete(workspaceId);
      }
    }
  }

  private async openOrFocusWorkspaceWindow(
    workspaceId: string,
    opts: { hidden?: boolean },
  ): Promise<ManagedWindow> {
    for (const managed of this.all()) {
      if (!managed.ready) {
        if (managed.targetWorkspaceId === workspaceId) {
          if (!opts.hidden) {
            managed.revealOnReady = true;
            this.bringToFront(managed);
          }
          return managed;
        }
        continue;
      }
      try {
        const identities: unknown = await managed.window.webContents.executeJavaScript(
          "[new URL(location.href).searchParams.get('workspaceId'),...Array.from(document.querySelectorAll('iframe[data-workspace-id]'),f=>f.dataset.workspaceId)]",
          false,
        );
        if (Array.isArray(identities) && identities.includes(workspaceId)) {
          if (!opts.hidden) {
            this.bringToFront(managed);
          }
          managed.window.webContents.send("talyx:workspace-requested", workspaceId);
          return managed;
        }
      } catch (error) {
        console.warn("Failed to inspect window workspaces:", error);
      }
    }
    return this.createWindow(workspaceId, opts);
  }

  private async createWindow(
    workspaceId: string | null,
    opts: { hidden?: boolean },
  ): Promise<ManagedWindow> {
    const targetUrl = new URL(this.uiUrl);
    if (workspaceId) {
      targetUrl.searchParams.set("workspaceId", workspaceId);
    }
    targetUrl.hash = "";

    const isMac = this.platform === "darwin";
    const winIcon =
      this.platform === "win32"
        ? path.join(this.installRoot, "desktop", "assets", "talyx.ico")
        : undefined;

    const win = this.createBrowserWindow({
      title: "TALYX-Fork",
      width: DEFAULT_WINDOW_WIDTH,
      height: DEFAULT_WINDOW_HEIGHT,
      minWidth: MIN_WINDOW_WIDTH,
      minHeight: MIN_WINDOW_HEIGHT,
      show: false,
      backgroundColor: this.backgroundColor,
      ...(winIcon ? { icon: winIcon } : {}),
      ...(isMac
        ? {
            titleBarStyle: "hidden",
            trafficLightPosition: computeTrafficLightPosition(this.zoomFactor),
          }
        : {
            frame: false,
          }),
      webPreferences: {
        preload: this.preloadPath,
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        backgroundThrottling: true,
      },
    });

    const managed: ManagedWindow = {
      id: crypto.randomUUID().replaceAll("-", ""),
      webContentsId: win.webContents.id,
      window: win,
      ready: false,
      listeningExit: false,
      zoomFactor: this.zoomFactor,
      targetWorkspaceId: workspaceId,
      revealOnReady: !opts.hidden,
    };
    this.windows.set(managed.webContentsId, managed);

    let revealedOnce = false;

    const wc = win.webContents;
    this.attachContextMenu(win);

    wc.on("before-input-event", (event, input) => {
      if (isBuiltInZoomShortcut(input, this.platform)) {
        event.preventDefault();
      }
    });

    wc.on("will-navigate", (event, url) => {
      this.handleNavigation(event, url, true);
    });

    wc.on("will-frame-navigate", (details) => {
      this.handleNavigation(details, details.url, details.isMainFrame);
    });

    wc.setWindowOpenHandler(({ url }) => {
      if (isAllowedExternalUrl(url)) {
        void this.openExternal(url).catch((error) => {
          console.warn(`Failed to open external URL ${url}:`, error);
        });
      }
      return { action: "deny" };
    });

    wc.on("did-start-navigation", (_event, url, isInPlace, isMainFrame) => {
      if (!isMainFrame || isInPlace) return;
      if (!isSameOrigin(url, this.uiUrl)) return;
      managed.ready = false;
      managed.listeningExit = false;
      this.onExitWindowReset(managed.id);
    });

    wc.on("dom-ready", () => {
      if (win.isDestroyed()) return;
      void wc.setVisualZoomLevelLimits(1, 1).catch((error) => {
        console.warn("Failed to lock visual zoom limits:", error);
      });
      this.applyZoomToWindow(managed, this.zoomFactor);
    });

    wc.on("did-finish-load", () => {
      if (win.isDestroyed()) return;
      if (!isSameOrigin(wc.getURL(), this.uiUrl)) return;
      managed.ready = true;
      this.applyZoomToWindow(managed, managed.zoomFactor);
    });

    win.once("ready-to-show", () => {
      if (win.isDestroyed()) return;
      if (managed.revealOnReady && !revealedOnce) {
        revealedOnce = true;
        win.show();
      }
    });

    win.on("focus", () => {
      this.lastActiveId = managed.id;
    });

    win.on("maximize", () => this.emitWindowState(managed));
    win.on("unmaximize", () => this.emitWindowState(managed));
    win.on("enter-full-screen", () => this.emitWindowState(managed));
    win.on("leave-full-screen", () => this.emitWindowState(managed));

    win.on("close", (event) => {
      if (this.isQuitting()) {
        return;
      }
      // Closing a secondary window destroys it; closing the last window hides to background (tray / Dock).
      if (this.all().length <= 1) {
        event.preventDefault();
        win.hide();
      }
    });

    win.on("closed", () => {
      managed.ready = false;
      managed.listeningExit = false;
      this.windows.delete(managed.webContentsId);
      this.onExitWindowReset(managed.id);
    });

    await win.loadURL(targetUrl.href);
    return managed;
  }

  /** Close or hide a specific window according to platform semantics. */
  closeWindow(webContentsId: number): void {
    const managed = this.byWebContentsId(webContentsId);
    if (!managed) return;
    if (this.all().length > 1) {
      managed.window.close();
      return;
    }
    managed.window.hide();
  }

  minimizeWindow(webContentsId: number): void {
    const managed = this.byWebContentsId(webContentsId);
    if (!managed) return;
    managed.window.minimize();
  }

  toggleMaximizeWindow(webContentsId: number): void {
    const managed = this.byWebContentsId(webContentsId);
    if (!managed) return;
    if (managed.window.isMaximized()) {
      managed.window.unmaximize();
    } else {
      managed.window.maximize();
    }
  }

  bringToFront(managed: ManagedWindow): void {
    const win = managed.window;
    if (win.isDestroyed()) return;
    if (win.isMinimized()) {
      win.restore();
    }
    if (!win.isVisible()) {
      win.show();
    }
    win.focus();
    this.lastActiveId = managed.id;
  }

  /** Bring existing windows forward (last active on top), or create one if all were closed. */
  async openInterface(workspaceId?: string | null): Promise<ManagedWindow | null> {
    if (workspaceId) {
      return this.openWindow(workspaceId, { hidden: false });
    }
    const existing = this.all();
    if (existing.length === 0) {
      this.queueActivation(workspaceId);
      return this.openWindow(undefined, { hidden: false });
    }
    const target = existing.find((item) => item.id === this.lastActiveId) ?? existing[existing.length - 1];
    for (const item of existing) {
      if (item !== target) this.bringToFront(item);
    }
    this.bringToFront(target);
    return target;
  }

  async openSettingsInFrontWindow(): Promise<void> {
    const target = await this.openInterface();
    if (!target || target.window.isDestroyed()) return;
    target.window.webContents.send("talyx:open-settings");
  }

  destroyAll(): void {
    for (const managed of this.all()) {
      managed.window.destroy();
    }
    this.windows.clear();
  }
}
