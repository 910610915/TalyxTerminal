import path from "node:path";
import { Menu, Tray, nativeImage, type BrowserWindow, type MenuItemConstructorOptions } from "electron";
import { t } from "./i18n";

export interface MenuHandlers {
  onOpen: () => void;
  onOpenSettings: () => void;
  onQuit: () => void;
}

export function trayIconPath(installRoot: string, platform: NodeJS.Platform = process.platform): string {
  const assetsDir = path.join(installRoot, "desktop", "assets");
  return platform === "darwin"
    ? path.join(assetsDir, "tray-template.png")
    : path.join(assetsDir, "talyx.ico");
}

export function createDesktopTray(installRoot: string, handlers: MenuHandlers): Tray {
  const iconFile = trayIconPath(installRoot, process.platform);
  const icon = nativeImage.createFromPath(iconFile);
  if (process.platform === "darwin") {
    icon.setTemplateImage(true);
  }
  const tray = new Tray(icon);
  tray.setToolTip("TALYX-Fork");
  updateTrayMenu(tray, handlers);
  if (process.platform === "win32") {
    tray.on("click", () => handlers.onOpen());
    tray.on("double-click", () => handlers.onOpen());
  }
  return tray;
}

export function updateTrayMenu(tray: Tray | null, handlers: MenuHandlers): void {
  if (!tray || tray.isDestroyed()) return;
  const menu = Menu.buildFromTemplate([
    { label: t("Open TALYX"), click: () => handlers.onOpen() },
    { type: "separator" },
    { label: t("Quit"), click: () => handlers.onQuit() },
  ]);
  tray.setContextMenu(menu);
}

/** Configure the minimal standard macOS application menu (or hide menu bar on Windows). */
export function syncApplicationMenu(handlers: MenuHandlers): void {
  if (process.platform !== "darwin") {
    Menu.setApplicationMenu(null);
    return;
  }
  const template: MenuItemConstructorOptions[] = [
    {
      label: "TALYX-Fork",
      submenu: [
        { role: "about", label: t("About TALYX") },
        { type: "separator" },
        {
          label: t("Settings…"),
          accelerator: "CmdOrCtrl+,",
          click: () => handlers.onOpenSettings(),
        },
        { type: "separator" },
        { role: "hide", label: t("Hide TALYX") },
        { role: "hideOthers", label: t("Hide Others") },
        { role: "unhide", label: t("Show All") },
        { type: "separator" },
        {
          label: t("Quit TALYX"),
          accelerator: "CmdOrCtrl+Q",
          click: () => handlers.onQuit(),
        },
      ],
    },
    {
      label: t("Edit"),
      submenu: [
        { role: "undo", label: t("Undo") },
        { role: "redo", label: t("Redo") },
        { type: "separator" },
        { role: "cut", label: t("Cut") },
        { role: "copy", label: t("Copy") },
        { role: "paste", label: t("Paste") },
        { role: "selectAll", label: t("Select All") },
      ],
    },
    {
      label: t("Window"),
      role: "windowMenu",
      submenu: [
        { role: "minimize", label: t("Minimize") },
        { role: "zoom", label: t("Zoom") },
        { type: "separator" },
        { role: "front", label: t("Bring All to Front") },
      ],
    },
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

/** Attach localized native Cut/Copy/Paste/Select All context menu for editable fields and text selections. */
export function attachEditableContextMenu(win: BrowserWindow): void {
  win.webContents.on("context-menu", (_event, params) => {
    if (win.isDestroyed()) return;
    if (params.isEditable) {
      const menu = Menu.buildFromTemplate([
        { role: "cut", label: t("Cut"), enabled: params.editFlags.canCut },
        { role: "copy", label: t("Copy"), enabled: params.editFlags.canCopy },
        { role: "paste", label: t("Paste"), enabled: params.editFlags.canPaste },
        { type: "separator" },
        { role: "selectAll", label: t("Select All"), enabled: params.editFlags.canSelectAll },
      ]);
      menu.popup({ window: win });
      return;
    }
    if (params.selectionText.trim().length > 0) {
      const menu = Menu.buildFromTemplate([
        { role: "copy", label: t("Copy"), enabled: params.editFlags.canCopy },
      ]);
      menu.popup({ window: win });
    }
  });
}
