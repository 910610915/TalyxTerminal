import { contextBridge, ipcRenderer } from "electron";
import type {
  DesktopExitRequest,
  DesktopPanelCapture,
  DesktopPlatform,
  DesktopWindowState,
  PathPickOptions,
  TalyxDesktop,
} from "../../web/src/kernel/desktop";

type CaptureIpcResponse =
  | { ok: true; capture: DesktopPanelCapture }
  | { ok: false; kind: "PanelNotCapturable" | "Error"; message: string };

const PANEL_NOT_CAPTURABLE_PREFIX = "PanelNotCapturable: ";

const workspaceListeners = new Set<(workspaceId: string) => void>();
const exitListeners = new Set<(request: DesktopExitRequest) => void>();
const windowStateListeners = new Set<(state: DesktopWindowState) => void>();

function dispatchListeners<T>(
  listeners: Set<(payload: T) => void>,
  payload: T,
  channel: string,
): void {
  for (const listener of [...listeners]) {
    try {
      listener(payload);
    } catch (error) {
      // A workspace iframe that tore down abnormally can leave a freed callback on window.top;
      // isolate and drop broken listeners so live frames continue receiving desktop events.
      console.warn(`Desktop ${channel} listener failed; removing stale listener:`, error);
      listeners.delete(listener);
    }
  }
}

ipcRenderer.on("talyx:workspace-requested", (_event, workspaceId: unknown) => {
  if (typeof workspaceId !== "string" || !workspaceId) return;
  dispatchListeners(workspaceListeners, workspaceId, "workspace-requested");
});

ipcRenderer.on("talyx:exit-requested", (_event, request: unknown) => {
  if (!request || typeof request !== "object") return;
  dispatchListeners(exitListeners, request as DesktopExitRequest, "exit-requested");
});

ipcRenderer.on("talyx:window-state-changed", (_event, state: unknown) => {
  if (!state || typeof state !== "object") return;
  dispatchListeners(windowStateListeners, state as DesktopWindowState, "window-state-changed");
});

ipcRenderer.on("talyx:open-settings", () => {
  const visibleFrame = Array.from(
    document.querySelectorAll<HTMLIFrameElement>("iframe[data-workspace-id]"),
  ).find((frame) => frame.style.display !== "none");
  const targetWindow = visibleFrame?.contentWindow ?? window;
  targetWindow.dispatchEvent(new CustomEvent("talyx:settings", { detail: null }));
});

const platform: DesktopPlatform = process.platform === "darwin" ? "darwin" : "win32";

const api: TalyxDesktop = Object.freeze({
  platform,
  setZoom: (factor: number): Promise<void> => ipcRenderer.invoke("talyx:set-zoom", factor),
  openWorkspaceWindow: (workspaceId: string): Promise<void> =>
    ipcRenderer.invoke("talyx:open-workspace-window", workspaceId),
  onWorkspaceRequested: (callback: (workspaceId: string) => void): (() => void) => {
    workspaceListeners.add(callback);
    return () => {
      workspaceListeners.delete(callback);
    };
  },
  onExitRequested: (callback: (request: DesktopExitRequest) => void): (() => void) => {
    exitListeners.add(callback);
    void ipcRenderer
      .invoke("talyx:listen-exit", true)
      .then((pending: unknown) => {
        if (pending && typeof pending === "object" && exitListeners.has(callback)) {
          callback(pending as DesktopExitRequest);
        }
      })
      .catch((error: unknown) => {
        console.error("Failed to register desktop exit listener", error);
      });
    return () => {
      exitListeners.delete(callback);
      if (exitListeners.size === 0) {
        void ipcRenderer.invoke("talyx:listen-exit", false).catch((error: unknown) => {
          console.error("Failed to unregister desktop exit listener", error);
        });
      }
    };
  },
  minimizeWindow: (): Promise<void> => ipcRenderer.invoke("talyx:minimize-window"),
  capturePanel: async (workspace: string, panel: string): Promise<DesktopPanelCapture> => {
    const response = (await ipcRenderer.invoke(
      "talyx:capture-panel",
      workspace,
      panel,
    )) as CaptureIpcResponse;
    if (!response || !response.ok) {
      const message =
        response && typeof response.message === "string"
          ? response.message
          : "Panel capture failed";
      if (response && response.kind === "PanelNotCapturable") {
        // Electron's contextBridge clones rejected Errors and resets custom Error.name to "Error";
        // preserve the structured kind in the message prefix so web/src/kernel/runtime.ts strips it cleanly.
        const err = new Error(`${PANEL_NOT_CAPTURABLE_PREFIX}${message}`);
        err.name = "PanelNotCapturable";
        throw err;
      }
      throw new Error(message);
    }
    return response.capture;
  },
  toggleMaximizeWindow: (): Promise<void> => ipcRenderer.invoke("talyx:toggle-maximize-window"),
  closeWindow: (): Promise<void> => ipcRenderer.invoke("talyx:close-window"),
  isWindowMaximized: (): Promise<boolean> => ipcRenderer.invoke("talyx:is-window-maximized"),
  getWindowChrome: (): Promise<DesktopWindowState> => ipcRenderer.invoke("talyx:get-window-chrome"),
  onWindowStateChanged: (callback: (state: DesktopWindowState) => void): (() => void) => {
    windowStateListeners.add(callback);
    return () => {
      windowStateListeners.delete(callback);
    };
  },
  openFolder: (targetPath: string): Promise<void> => ipcRenderer.invoke("talyx:open-folder", targetPath),
  openExternal: (url: string): Promise<void> => ipcRenderer.invoke("talyx:open-external", url),
  pickPath: (options: PathPickOptions): Promise<string | null> =>
    ipcRenderer.invoke("talyx:pick-path", options ?? {}),
  requestExit: (): Promise<void> => ipcRenderer.invoke("talyx:request-exit"),
  installUpdate: (): Promise<void> => ipcRenderer.invoke("talyx:install-update"),
  confirmExit: (requestId: string): Promise<void> => ipcRenderer.invoke("talyx:confirm-exit", requestId),
  cancelExit: (requestId: string): Promise<void> => ipcRenderer.invoke("talyx:cancel-exit", requestId),
});

contextBridge.exposeInMainWorld("talyxDesktop", api);
