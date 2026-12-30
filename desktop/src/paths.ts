import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

export interface CliOptions {
  dataRoot?: string;
  uiUrl?: string;
  backendPort?: number;
  frontendPort: number;
  profile?: string;
  workspaceId?: string;
  startInTray: boolean;
  attach: boolean;
  nodePath?: string;
  remoteDebuggingPort?: number;
}

const DEFAULT_FRONTEND_PORT = 5173;

function readFlagValue(argv: readonly string[], index: number): { value: string | undefined; nextIndex: number } {
  const token = argv[index];
  const eq = token.indexOf("=");
  if (eq >= 0) {
    return { value: token.slice(eq + 1), nextIndex: index };
  }
  const next = argv[index + 1];
  if (next !== undefined && !next.startsWith("--")) {
    return { value: next, nextIndex: index + 1 };
  }
  return { value: undefined, nextIndex: index };
}

function parsePort(raw: string | undefined, flagName: string): number {
  if (!raw || !/^\d+$/.test(raw)) {
    throw new Error(`${flagName} must be an integer port`);
  }
  const port = Number.parseInt(raw, 10);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    throw new Error(`${flagName} must be between 1 and 65535`);
  }
  return port;
}

/** Parse TALYX desktop CLI flags from Electron/Node argv while ignoring Chromium internal switches. */
export function parseCliArgs(argv: readonly string[]): CliOptions {
  const options: CliOptions = {
    frontendPort: DEFAULT_FRONTEND_PORT,
    startInTray: false,
    attach: false,
  };
  for (let i = 1; i < argv.length; i += 1) {
    const token = argv[i];
    if (!token.startsWith("--")) continue;
    const eq = token.indexOf("=");
    const flag = eq >= 0 ? token.slice(0, eq) : token;
    switch (flag) {
      case "--data-root": {
        const res = readFlagValue(argv, i);
        if (res.value) options.dataRoot = res.value;
        i = res.nextIndex;
        break;
      }
      case "--ui-url": {
        const res = readFlagValue(argv, i);
        if (res.value) options.uiUrl = res.value;
        i = res.nextIndex;
        break;
      }
      case "--backend-port": {
        const res = readFlagValue(argv, i);
        options.backendPort = parsePort(res.value, "--backend-port");
        i = res.nextIndex;
        break;
      }
      case "--frontend-port": {
        const res = readFlagValue(argv, i);
        options.frontendPort = parsePort(res.value, "--frontend-port");
        i = res.nextIndex;
        break;
      }
      case "--profile": {
        const res = readFlagValue(argv, i);
        if (res.value) options.profile = res.value;
        i = res.nextIndex;
        break;
      }
      case "--workspace-id": {
        const res = readFlagValue(argv, i);
        if (res.value) options.workspaceId = res.value;
        i = res.nextIndex;
        break;
      }
      case "--node": {
        const res = readFlagValue(argv, i);
        if (res.value) options.nodePath = res.value;
        i = res.nextIndex;
        break;
      }
      case "--remote-debugging-port": {
        const res = readFlagValue(argv, i);
        if (res.value) options.remoteDebuggingPort = parsePort(res.value, "--remote-debugging-port");
        i = res.nextIndex;
        break;
      }
      case "--start-in-tray":
        options.startInTray = true;
        break;
      case "--attach":
        options.attach = true;
        break;
      default:
        break;
    }
  }
  return options;
}

/** Resolve the TALYX installation or repository root containing `host/`, `sdk/`, `.venv/`, and `desktop/`. */
export function resolveInstallRoot(baseDir: string = __dirname): string {
  const candidate = path.resolve(baseDir, "../..");
  if (fs.existsSync(path.join(candidate, "host", "__main__.py"))) {
    return candidate;
  }
  const cwd = process.cwd();
  if (fs.existsSync(path.join(cwd, "host", "__main__.py"))) {
    return cwd;
  }
  return candidate;
}

/** Whether this process runs from a packaged release rather than a source repository checkout. */
export function isPackagedInstall(
  installRoot: string,
  env: NodeJS.ProcessEnv = process.env,
  electronIsPackaged = false,
): boolean {
  if (env.TALYX_PACKAGED_INSTALL === "1" || Boolean(env.TALYX_RELEASE_LAUNCHER)) {
    return true;
  }
  if (fs.existsSync(path.join(installRoot, "dependencies.json"))) {
    return true;
  }
  if (electronIsPackaged && !fs.existsSync(path.join(installRoot, ".git"))) {
    return true;
  }
  return false;
}

/** Canonical default packaged data root (never Electron's `app.getPath("appData")` which is Roaming on Windows). */
export function defaultPackagedDataRoot(
  platform: NodeJS.Platform = process.platform,
  env: NodeJS.ProcessEnv = process.env,
  homeDir: string = os.homedir(),
): string {
  if (platform === "win32") {
    const localAppData = env.LOCALAPPDATA?.trim() || path.join(homeDir, "AppData", "Local");
    return path.resolve(localAppData, "TALYX-Fork", "Data");
  }
  if (platform === "darwin") {
    return path.resolve(homeDir, "Library", "Application Support", "TALYX-Fork", "Data");
  }
  return path.resolve(homeDir, ".local", "share", "talyx");
}

/** Resolve canonical TALYX data root: `--data-root` > `TALYX_DATA_DIR` > packaged default > checkout `data/store`. */
export function resolveDataRoot(opts: {
  cliDataRoot?: string;
  env?: NodeJS.ProcessEnv;
  platform?: NodeJS.Platform;
  installRoot: string;
  packaged: boolean;
  homeDir?: string;
}): string {
  const env = opts.env ?? process.env;
  const explicit = opts.cliDataRoot?.trim() || env.TALYX_FORK_DATA_DIR?.trim();
  if (!opts.packaged) return path.resolve(explicit || env.TALYX_DATA_DIR?.trim() || path.join(opts.installRoot, "data", "store"));
  const normal = defaultPackagedDataRoot(opts.platform ?? process.platform, env, opts.homeDir ?? os.homedir());
  const chosen = path.resolve(explicit || normal);
  // Resolve existing ancestors too, in case a parent is a directory junction.
  const canonical = (dir: string): string => fs.existsSync(dir) ? fs.realpathSync.native(dir)
    : path.dirname(dir) === dir ? dir : path.join(canonical(path.dirname(dir)), path.basename(dir));
  const relative = path.relative(canonical(path.resolve(normal, "../../TALYX")), canonical(chosen));
  if (!relative || (!path.isAbsolute(relative) && relative !== ".." && !relative.startsWith(".." + path.sep))) {
    throw new Error("Reserved TALYX data directory");
  }
  return chosen;
}

/** Resolve the Electron userData directory for this data root (or explicit `--profile` override). */
export function resolveUserDataDir(dataRoot: string, cliProfile?: string): string {
  if (cliProfile && cliProfile.trim()) {
    return path.resolve(cliProfile.trim());
  }
  return path.join(dataRoot, "desktop");
}

/** Compute the exact SHA-256 identity hash used by `host/instance.py` and legacy Windows login entries. */
export function dataRootIdentity(dataRoot: string, platform: NodeJS.Platform = process.platform): string {
  const resolved = path.resolve(dataRoot);
  const normalized = platform === "win32" ? resolved.replaceAll("/", "\\").toLowerCase() : resolved;
  return crypto.createHash("sha256").update(normalized, "utf8").digest("hex");
}

/** Whether the Host should hold the Windows installer AppMutex (`TALYX-Fork.Desktop`). */
export function shouldHoldAppMutex(opts: {
  platform?: NodeJS.Platform;
  packaged: boolean;
  dataRoot: string;
  installRoot: string;
}): boolean {
  const platform = opts.platform ?? process.platform;
  if (platform !== "win32") return false;
  if (opts.packaged) return true;
  const repoDefault = path.resolve(opts.installRoot, "data", "store");
  return dataRootIdentity(opts.dataRoot, "win32") === dataRootIdentity(repoDefault, "win32");
}

export function isLoopbackHttpUrl(candidate: string): boolean {
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== "http:") return false;
    return (
      parsed.hostname === "127.0.0.1"
      || parsed.hostname === "localhost"
      || parsed.hostname === "::1"
      || parsed.hostname === "[::1]"
    );
  } catch {
    return false;
  }
}

export function urlOrigin(candidate: string): string | null {
  try {
    const parsed = new URL(candidate);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    return parsed.origin;
  } catch {
    return null;
  }
}

export function isSameOrigin(candidate: string, reference: string): boolean {
  const left = urlOrigin(candidate);
  const right = urlOrigin(reference);
  return left !== null && right !== null && left === right;
}

export function isAllowedExternalUrl(candidate: string): boolean {
  try {
    const parsed = new URL(candidate);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}
