import { dataRootIdentity } from "./paths";

export interface LoginLaunchSettings {
  wasOpenedAtLogin?: boolean;
  wasOpenedAsHidden?: boolean;
}

/** Legacy Windows registry Run value name created by the pre-Electron `host/desktop/settings.py`. */
export function legacyWindowsRunValueName(dataRoot: string): string {
  return `TALYX-${dataRootIdentity(dataRoot, "win32").slice(0, 16)}`;
}

/** Build cross-platform `app.setLoginItemSettings` parameters for `launchOnLogin`. */
export function buildLoginItemSettings(opts: {
  enabled: boolean;
  platform?: NodeJS.Platform;
  packaged: boolean;
  execPath: string;
  mainScriptPath: string;
  dataRoot: string;
}): Electron.Settings {
  const platform = opts.platform ?? process.platform;
  if (platform === "darwin") {
    // macOS SMAppService ignores CLI args; hidden login launch is detected via app.getLoginItemSettings().
    return {
      openAtLogin: opts.enabled,
      openAsHidden: true,
    };
  }
  const trayArgs = ["--start-in-tray", "--data-root", opts.dataRoot];
  const args = opts.packaged ? trayArgs : [opts.mainScriptPath, ...trayArgs];
  return {
    openAtLogin: opts.enabled,
    path: opts.execPath,
    args,
  };
}

/** Decide whether the initial window should start hidden in tray / menu bar at launch. */
export function shouldStartHiddenAtLaunch(opts: {
  platform: NodeJS.Platform;
  startInTray: boolean;
  loginItemSettings?: LoginLaunchSettings | null;
  earlySecondInstanceActivate: boolean;
}): boolean {
  if (opts.earlySecondInstanceActivate) return false;
  if (opts.startInTray) return true;
  if (opts.platform === "darwin" && opts.loginItemSettings) {
    return Boolean(opts.loginItemSettings.wasOpenedAtLogin || opts.loginItemSettings.wasOpenedAsHidden);
  }
  return false;
}
