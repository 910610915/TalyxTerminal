import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import type { BrowserWindow } from "electron";
import type { DesktopPanelCapture } from "../../web/src/kernel/desktop";
import { t } from "./i18n";

export const CAPTURE_BOUNDARY_TOLERANCE = 1.5;
export const CAPTURE_MOVE_TOLERANCE = 0.5;
const CAPTURE_TIMEOUT_MS = 10_000;
const CAPTURE_RETENTION_MS = 24 * 3600 * 1000;
const captureQueues = new WeakMap<BrowserWindow, Promise<void>>();

/** Raised when a panel is not capturable right now (hidden, moved mid-capture, etc.). */
export class PanelNotCapturableError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "PanelNotCapturable";
  }
}

/** Whether two measured panel rects match within subpixel tolerance. */
export function rectsClose(
  before: readonly number[],
  after: readonly number[] | null | undefined,
  tolerance = CAPTURE_MOVE_TOLERANCE,
): boolean {
  if (!after || after.length !== before.length) return false;
  for (let i = 0; i < before.length; i += 1) {
    if (Math.abs(before[i] - after[i]) > tolerance) return false;
  }
  return true;
}

/** Map CSS viewport coordinates `[vw, vh, left, top, right, bottom]` proportionally onto captured bitmap size. */
export function cropBox(
  sourceSize: { width: number; height: number },
  rect: readonly number[],
): { x: number; y: number; width: number; height: number } {
  const { width: sourceWidth, height: sourceHeight } = sourceSize;
  const [vw, vh, left, top, right, bottom] = rect;
  if (vw <= 0 || vh <= 0 || sourceWidth <= 0 || sourceHeight <= 0) {
    throw new PanelNotCapturableError(t("The window changed size during capture"));
  }
  const sx = sourceWidth / vw;
  const sy = sourceHeight / vh;
  if (Math.abs(sx - sy) / Math.max(sx, sy) > 0.03) {
    throw new PanelNotCapturableError(t("The window changed size during capture"));
  }
  const x0 = Math.max(0, Math.min(sourceWidth, Math.round(left * sx)));
  const y0 = Math.max(0, Math.min(sourceHeight, Math.round(top * sy)));
  const x1 = Math.max(0, Math.min(sourceWidth, Math.round(right * sx)));
  const y1 = Math.max(0, Math.min(sourceHeight, Math.round(bottom * sy)));
  if (x1 <= x0 || y1 <= y0) {
    throw new PanelNotCapturableError(t("Open the panel in the workspace window to capture it"));
  }
  return { x: x0, y: y0, width: x1 - x0, height: y1 - y0 };
}

/** Atomically save captured PNG bytes under `<dataDir>/platform/captures/` and prune files older than 24 hours. */
export function saveCapturePng(directory: string, pixels: Buffer): DesktopPanelCapture {
  fs.mkdirSync(directory, { recursive: true });
  const cutoffMs = Date.now() - CAPTURE_RETENTION_MS;
  for (const name of fs.readdirSync(directory)) {
    if (!name.endsWith(".png")) continue;
    const item = path.join(directory, name);
    try {
      if (fs.statSync(item).mtimeMs < cutoffMs) {
        fs.unlinkSync(item);
      }
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
        console.warn(`Failed to prune old capture ${item}:`, error);
      }
    }
  }
  const id = crypto.randomUUID().replaceAll("-", "");
  const tmpPath = path.join(directory, `.${id}.tmp`);
  const finalPath = path.join(directory, `${id}.png`);
  try {
    fs.writeFileSync(tmpPath, pixels, { flag: "wx" });
    fs.renameSync(tmpPath, finalPath);
  } catch (error) {
    try {
      fs.rmSync(tmpPath, { force: true });
    } catch (cleanupError) {
      console.warn(`Failed to clean up temp capture ${tmpPath}:`, cleanupError);
    }
    throw error;
  }
  return {
    path: path.resolve(finalPath),
    bytes: pixels.length,
    sha256: crypto.createHash("sha256").update(pixels).digest("hex"),
  };
}

function buildMeasurePanelScript(workspace: string, panel: string): string {
  const args = JSON.stringify([workspace, panel, CAPTURE_BOUNDARY_TOLERANCE]);
  return `(([workspace, panel, tol]) => {
    const frame = [...document.querySelectorAll('iframe[data-workspace-id]')]
      .find(f => f.dataset.workspaceId === workspace);
    const doc = frame ? frame.contentDocument : document;
    if (!doc || (!frame && new URL(location.href).searchParams.get('workspaceId') !== workspace)) return null;
    const element = [...doc.querySelectorAll('[data-talyx-panel]')].find(e => e.dataset.talyxPanel === panel);
    if (!element || !element.checkVisibility() || (frame && !frame.checkVisibility())) return null;
    const rect = element.getBoundingClientRect(), parent = frame?.getBoundingClientRect();
    const x = (parent?.x ?? 0) + rect.x, y = (parent?.y ?? 0) + rect.y;
    const vw = Math.max(innerWidth, document.documentElement.clientWidth, visualViewport?.width ?? 0);
    const vh = Math.max(innerHeight, document.documentElement.clientHeight, visualViewport?.height ?? 0);
    if (rect.width <= 0 || rect.height <= 0 || x < -tol || y < -tol ||
        x + rect.width > vw + tol || y + rect.height > vh + tol) return null;
    return [vw, vh, Math.max(0, x), Math.max(0, y), Math.min(vw, x + rect.width), Math.min(vh, y + rect.height)];
  })(${args})`;
}

async function waitPaintFrame(win: BrowserWindow): Promise<void> {
  await win.webContents.executeJavaScript(
    "new Promise(r => { void document.body.offsetHeight; let done = false; const finish = () => { if (!done) { done = true; r(true); } }; setTimeout(finish, 150); requestAnimationFrame(() => requestAnimationFrame(finish)); })",
    false,
  );
  await new Promise((resolve) => setTimeout(resolve, 80));
}

async function capturePageWithTimeout(win: BrowserWindow): Promise<Electron.NativeImage> {
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      win.webContents.capturePage(undefined, { stayHidden: true }),
      new Promise<never>((_resolve, reject) => {
        timer = setTimeout(() => {
          reject(new PanelNotCapturableError(t("Timed out capturing the panel; try again")));
        }, CAPTURE_TIMEOUT_MS);
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

async function measureRect(win: BrowserWindow, script: string): Promise<number[] | null> {
  const result: unknown = await win.webContents.executeJavaScript(script, false);
  if (!Array.isArray(result) || result.length !== 6) return null;
  if (!result.every((value) => typeof value === "number" && Number.isFinite(value))) return null;
  return result as number[];
}

/** Capture a single panel from a BrowserWindow (serialized per window; works while visible, minimized, or hidden). */
export async function capturePanelFromWindow(
  win: BrowserWindow,
  workspace: string,
  panel: string,
  capturesDir: string,
): Promise<DesktopPanelCapture> {
  const previous = captureQueues.get(win) ?? Promise.resolve();
  let release!: () => void;
  const current = new Promise<void>((resolve) => {
    release = resolve;
  });
  const tail = previous.then(() => current);
  captureQueues.set(win, tail);
  await previous;
  try {
    return await capturePanelFromWindowUnlocked(win, workspace, panel, capturesDir);
  } finally {
    release();
    if (captureQueues.get(win) === tail) {
      captureQueues.delete(win);
    }
  }
}

async function capturePanelFromWindowUnlocked(
  win: BrowserWindow,
  workspace: string,
  panel: string,
  capturesDir: string,
): Promise<DesktopPanelCapture> {
  if (win.isDestroyed()) {
    throw new PanelNotCapturableError(t("Open the panel in the workspace window to capture it"));
  }
  const script = buildMeasurePanelScript(workspace, panel);
  const wasVisible = win.isVisible();
  const wasMinimized = win.isMinimized();

  const tryDirectCapture = async (): Promise<Buffer | null> => {
    const before = await measureRect(win, script);
    if (!before) return null;
    const image = await capturePageWithTimeout(win);
    if (image.isEmpty()) return null;
    const size = image.getSize();
    if (size.width <= 0 || size.height <= 0) return null;
    const after = await measureRect(win, script);
    if (!rectsClose(before, after)) {
      throw new PanelNotCapturableError(t("The panel moved while the window was being captured"));
    }
    const box = cropBox(size, before);
    return image.crop(box).toPNG();
  };

  // Fast path only when the window is already visible and non-minimized.
  // Minimized or hidden-to-tray windows briefly surface at opacity=0 + non-focusable so Chromium composites a fresh
  // frame cleanly without flicker, focus steal, or CopyFromSurface stalls on hidden Windows surfaces.
  if (wasVisible && !wasMinimized) {
    const directPng = await tryDirectCapture();
    if (!directPng) {
      throw new PanelNotCapturableError(t("Open the panel in the workspace window to capture it"));
    }
    return saveCapturePng(capturesDir, directPng);
  }

  // Background fallback for minimized or uncomposited hidden windows:
  // temporarily make the surface transparent and non-focusable, composite one frame, crop, then restore cleanly.
  const prevOpacity = win.getOpacity();
  const prevFocusable = win.isFocusable();
  let modifiedSurface = false;
  try {
    win.setOpacity(0);
    win.setFocusable(false);
    modifiedSurface = true;
    if (!wasVisible) {
      win.showInactive();
    }
    if (wasMinimized || win.isMinimized()) {
      win.restore();
    }
    if (!win.isVisible()) {
      win.showInactive();
    }
    await waitPaintFrame(win);
    const before = await measureRect(win, script);
    if (!before) {
      throw new PanelNotCapturableError(t("Open the panel in the workspace window to capture it"));
    }
    const image = await capturePageWithTimeout(win);
    if (image.isEmpty()) {
      throw new PanelNotCapturableError(t("Open the panel in the workspace window to capture it"));
    }
    const after = await measureRect(win, script);
    if (!rectsClose(before, after)) {
      throw new PanelNotCapturableError(t("The panel moved while the window was being captured"));
    }
    const box = cropBox(image.getSize(), before);
    const png = image.crop(box).toPNG();
    return saveCapturePng(capturesDir, png);
  } finally {
    if (modifiedSurface && !win.isDestroyed()) {
      if (wasMinimized && !wasVisible) {
        win.minimize();
        win.hide();
      } else if (!wasVisible) {
        win.hide();
      } else if (wasMinimized) {
        win.minimize();
      }
      win.setFocusable(prevFocusable);
      win.setOpacity(prevOpacity);
    }
  }
}
