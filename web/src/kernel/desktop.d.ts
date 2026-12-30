import type { PathPickFilter, PathPickOptions, Platform } from "@talyx/sdk";

export type { PathPickFilter, PathPickOptions };

export type DesktopPlatform = "win32" | "darwin";

export interface DesktopWindowState {
  maximized: boolean;
  fullScreen: boolean;
  insetLeftPx: number;
}

export interface DesktopExitRequest {
  requestId: string;
  /** What quitting stops: each open workspace (platform.workspace.list_open) with what runs for it (platform.activity.list). */
  preview: { workspaces: { workspace: Platform.OpenRecord; activities: Platform.Activity[] }[] };
}

export type DesktopPanelCapture = {
  path: string;
  bytes: number;
  sha256: string;
};

export interface TalyxDesktop {
  readonly platform: DesktopPlatform;
  /** Page zoom of this window (1 = 100%), as the browser's own zoom: crisp text and canvas, layouts sized to the window. */
  setZoom(factor: number): Promise<void>;
  /** Loads the same UI with ?workspaceId=<encoded id>, or brings the existing window showing it to the front. */
  openWorkspaceWindow(workspaceId: string): Promise<void>;
  onWorkspaceRequested(callback: (workspaceId: string) => void): () => void;
  /** Subscribing also delivers a pending exit request; returns unsubscribe. */
  onExitRequested(callback: (request: DesktopExitRequest) => void): () => void;
  minimizeWindow(): Promise<void>;
  /** Captures one panel as a PNG file; user-fixable failures reject with `PanelNotCapturable` (or a `"PanelNotCapturable: "` message prefix across contextBridge). */
  getWorkspacePreview?(id: string): Promise<string | null>;
  saveWorkspacePreview?(id: string): Promise<boolean>;
  capturePanel(workspace: string, panel: string): Promise<DesktopPanelCapture>;
  toggleMaximizeWindow(): Promise<void>;
  /** Closes or hides the window according to platform behavior. */
  closeWindow(): Promise<void>;
  isWindowMaximized(): Promise<boolean>;
  getWindowChrome(): Promise<DesktopWindowState>;
  onWindowStateChanged(callback: (state: DesktopWindowState) => void): () => void;
  /** Opens an existing folder in the system file manager. */
  openFolder(path: string): Promise<void>;
  /** Opens an http: or https: URL in the system default browser. */
  openExternal(url: string): Promise<void>;
  /** Opens a native file, folder, or save-file picker without blocking other desktop windows. */
  pickPath(options: PathPickOptions): Promise<string | null>;
  /** The interface's Exit: the same path as the tray/menu, previewing before any exit. */
  requestExit(): Promise<void>;
  /** Quits as requestExit does (previewing what stops), then installs the downloaded, checked update (platform.updates.download)
   * and opens TALYX again. Fails when no download is ready. */
  installUpdate(): Promise<void>;
  confirmExit(requestId: string): Promise<void>;
  cancelExit(requestId: string): Promise<void>;
}

declare global {
  interface Window {
    talyxDesktop?: TalyxDesktop;
  }
}
