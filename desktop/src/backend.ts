import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import path from "node:path";
import readline from "node:readline";
import WebSocket, { type RawData } from "ws";
import { isLoopbackHttpUrl, urlOrigin } from "./paths";

export interface RunningHostInfo {
  port: number;
  uiUrl: string;
}

export interface HostLaunchConfig {
  installRoot: string;
  dataRoot: string;
  backendPort: number;
  uiUrl: string;
  packaged: boolean;
  holdAppMutex: boolean;
  platform?: NodeJS.Platform;
  env?: NodeJS.ProcessEnv;
  nodeExecutable?: string;
}

export function pythonExecutable(installRoot: string, platform: NodeJS.Platform = process.platform): string {
  return platform === "win32"
    ? path.join(installRoot, ".venv", "Scripts", "python.exe")
    : path.join(installRoot, ".venv", "bin", "python");
}

export function venvBinDir(installRoot: string, platform: NodeJS.Platform = process.platform): string {
  return platform === "win32"
    ? path.join(installRoot, ".venv", "Scripts")
    : path.join(installRoot, ".venv", "bin");
}

function canListenOnPort(port: number): Promise<boolean> {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.unref();
    server.once("error", () => resolve(false));
    server.listen(port, "127.0.0.1", () => {
      server.close(() => resolve(true));
    });
  });
}

/** Pick `preferred` when available on 127.0.0.1, otherwise allocate an ephemeral loopback port. */
export async function pickBackendPort(preferred = 8000): Promise<number> {
  if (await canListenOnPort(preferred)) {
    return preferred;
  }
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.unref();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const address = server.address();
      if (!address || typeof address === "string") {
        server.close(() => reject(new Error("Failed to allocate free loopback port")));
        return;
      }
      const allocated = address.port;
      server.close(() => resolve(allocated));
    });
  });
}

function tryConnectLoopback(port: number, timeoutMs = 500): Promise<boolean> {
  return new Promise((resolve) => {
    const socket = net.createConnection({ host: "127.0.0.1", port });
    let settled = false;
    const finish = (ok: boolean): void => {
      if (settled) return;
      settled = true;
      socket.destroy();
      resolve(ok);
    };
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => finish(true));
    socket.once("timeout", () => finish(false));
    socket.once("error", () => finish(false));
  });
}

function isPidAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

function rawDataToString(data: RawData): string {
  if (Buffer.isBuffer(data)) return data.toString("utf8");
  if (Array.isArray(data)) return Buffer.concat(data).toString("utf8");
  if (data instanceof ArrayBuffer) return Buffer.from(data).toString("utf8");
  return String(data);
}

/** Verify `port` serves a live TALYX Host owning `desktopToken` via an authenticated `/ws/bridge` welcome handshake. */
function probeHostBridge(port: number, desktopToken: string, timeoutMs = 1500): Promise<boolean> {
  return new Promise((resolve) => {
    let settled = false;
    const sock = new WebSocket(`ws://127.0.0.1:${port}/ws/bridge`, {
      headers: { Authorization: `Bearer ${desktopToken}` },
      perMessageDeflate: false,
      handshakeTimeout: timeoutMs,
    });
    const finish = (ok: boolean): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      try {
        if (ok) {
          sock.close();
        } else {
          sock.terminate();
        }
      } catch (error) {
        console.warn("Failed to close Host probe socket:", error);
      }
      resolve(ok);
    };
    const timer = setTimeout(() => finish(false), timeoutMs);
    sock.once("message", (raw) => {
      const text = rawDataToString(raw);
      const nl = text.indexOf("\n");
      const head = nl >= 0 ? text.slice(0, nl) : text;
      try {
        const envelope = JSON.parse(head) as Record<string, unknown>;
        finish(envelope.t === "welcome" && typeof envelope.session === "string");
      } catch {
        finish(false);
      }
    });
    sock.once("unexpected-response", (req, res) => {
      res.destroy();
      req.destroy();
      finish(false);
    });
    sock.once("error", () => finish(false));
    sock.once("close", () => finish(false));
  });
}

/** Detect an already-running TALYX Host bound to `dataRoot` via `<dataRoot>/host/instance.json` and `/ws/bridge` auth. */
export async function probeRunningHost(dataRoot: string, timeoutMs = 1500): Promise<RunningHostInfo | null> {
  const instanceFile = path.join(dataRoot, "host", "instance.json");
  let parsed: Record<string, unknown>;
  try {
    parsed = JSON.parse(fs.readFileSync(instanceFile, "utf8")) as Record<string, unknown>;
  } catch {
    return null;
  }
  const port = parsed.port;
  const uiUrl = parsed.uiUrl;
  const desktopToken = parsed.desktopToken;
  const pid = parsed.pid;
  if (
    typeof port !== "number"
    || !Number.isInteger(port)
    || port < 1
    || port > 65535
    || typeof uiUrl !== "string"
    || !isLoopbackHttpUrl(uiUrl)
    || typeof desktopToken !== "string"
    || !desktopToken
  ) {
    return null;
  }
  if (pid !== undefined && (typeof pid !== "number" || !isPidAlive(pid))) {
    return null;
  }
  const alive = await probeHostBridge(port, desktopToken, timeoutMs);
  return alive ? { port, uiUrl } : null;
}

/** Wait until a loopback TCP port accepts connections (used in `--attach` mode). */
export async function waitForTcpPort(port: number, timeoutMs = 120_000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await tryConnectLoopback(port, 1000)) {
      return;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  throw new Error(`The existing backend on port ${port} did not finish starting`);
}

function prependPathList(existing: string | undefined, entries: readonly string[], delimiter: string): string {
  const parts = existing ? existing.split(delimiter).filter(Boolean) : [];
  const merged: string[] = [];
  for (const item of [...entries, ...parts]) {
    if (item && !merged.includes(item)) {
      merged.push(item);
    }
  }
  return merged.join(delimiter);
}

/** True when `web/dist` contains both the shell (`index.html`) and compiled module bundles (`entries/`). */
export function hasCompleteWebDist(installRoot: string): boolean {
  const distDir = path.join(installRoot, "web", "dist");
  const indexHtml = path.join(distDir, "index.html");
  const entriesDir = path.join(distDir, "entries");
  return (
    fs.existsSync(indexHtml)
    && fs.statSync(indexHtml).isFile()
    && fs.existsSync(entriesDir)
    && fs.statSync(entriesDir).isDirectory()
  );
}

/** Build the Host process CLI arguments matching the platform desktop contract. */
export function buildHostArgs(config: HostLaunchConfig): string[] {
  const args = [
    "-B",
    "-X",
    "utf8",
    "-m",
    "host",
    "--desktop",
    "--data-dir",
    config.dataRoot,
    "--port",
    String(config.backendPort),
    "--ui-url",
    config.uiUrl,
  ];
  const distDir = path.join(config.installRoot, "web", "dist");
  const uiOrig = urlOrigin(config.uiUrl);
  const servesFromHost =
    uiOrig === `http://127.0.0.1:${config.backendPort}`
    || uiOrig === `http://localhost:${config.backendPort}`;
  if (servesFromHost && (config.packaged ? fs.existsSync(path.join(distDir, "index.html")) : hasCompleteWebDist(config.installRoot))) {
    args.push("--web-dist", distDir);
  }
  if (config.holdAppMutex && (config.platform ?? process.platform) === "win32") {
    args.push("--hold-app-mutex");
  }
  return args;
}

/** Build the Host process environment with all packaged/dev platform contracts (Section 3.2B). */
export function buildHostEnv(config: HostLaunchConfig): NodeJS.ProcessEnv {
  const platform = config.platform ?? process.platform;
  const delimiter = platform === "win32" ? ";" : ":";
  const baseEnv: NodeJS.ProcessEnv = { ...(config.env ?? process.env) };
  // Never leak ELECTRON_RUN_AS_NODE into Python children; language server opts in via TALYX_NODE_RUN_AS_NODE.
  delete baseEnv.ELECTRON_RUN_AS_NODE;

  const venvRoot = path.join(config.installRoot, ".venv");
  const binDir = venvBinDir(config.installRoot, platform);
  const sdkDir = path.join(config.installRoot, "sdk");
  const uvCache = config.packaged
    ? path.join(config.dataRoot, "cache", "uv")
    : (baseEnv.UV_CACHE_DIR || path.join(config.dataRoot, "cache", "uv"));
  const uvPython = config.packaged
    ? path.join(config.dataRoot, "runtime", "python")
    : (baseEnv.UV_PYTHON_INSTALL_DIR || path.join(config.dataRoot, "runtime", "python"));

  const env: NodeJS.ProcessEnv = {
    ...baseEnv,
    TALYX_DATA_DIR: config.dataRoot,
    TALYX_UI_URL: config.uiUrl,
    TALYX_NODE_EXECUTABLE: config.nodeExecutable ?? process.execPath,
    TALYX_NODE_RUN_AS_NODE: "1",
    UV_PROJECT_ENVIRONMENT: venvRoot,
    UV_CACHE_DIR: uvCache,
    UV_PYTHON_INSTALL_DIR: uvPython,
    PYTHONUTF8: "1",
    PYTHONNOUSERSITE: "1",
    PYTHONDONTWRITEBYTECODE: "1",
    PYTHONPATH: prependPathList(baseEnv.PYTHONPATH, [config.installRoot, sdkDir], delimiter),
    PATH: prependPathList(baseEnv.PATH, [binDir], delimiter),
  };

  if (config.packaged) {
    env.TALYX_PACKAGED_INSTALL = "1";
    if (platform === "win32") {
      env.TALYX_RELEASE_LAUNCHER = baseEnv.TALYX_RELEASE_LAUNCHER || path.join(config.installRoot, "launch.py");
    } else if (platform === "darwin") {
      const libDir = path.join(config.installRoot, "lib");
      env.TALYX_LIBOMP_PATH = path.join(libDir, "libomp.dylib");
      const fallbackBase = baseEnv.DYLD_FALLBACK_LIBRARY_PATH || "/usr/local/lib:/usr/lib";
      env.DYLD_FALLBACK_LIBRARY_PATH = prependPathList(fallbackBase, [libDir], ":");
    }
  }
  return env;
}

export interface SpawnedHost {
  child: ChildProcess;
  uiUrl: string;
}

/** Spawn the TALYX Host process and await its `TALYX UI: ` handoff line on stdout. */
export async function spawnHost(config: HostLaunchConfig, timeoutMs = 600_000): Promise<SpawnedHost> {
  const platform = config.platform ?? process.platform;
  const executable = pythonExecutable(config.installRoot, platform);
  if (!fs.existsSync(executable)) {
    throw new Error(`TALYX Python executable not found: ${executable}`);
  }
  const args = buildHostArgs(config);
  const env = buildHostEnv(config);
  const child = spawn(executable, args, {
    cwd: config.installRoot,
    env,
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
    detached: platform !== "win32",
  });

  const stderrTail: string[] = [];
  const pushTail = (line: string): void => {
    stderrTail.push(line);
    if (stderrTail.length > 40) stderrTail.shift();
  };

  return new Promise<SpawnedHost>((resolve, reject) => {
    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      void stopHost(child, 5_000, platform);
      reject(new Error(`Host did not announce TALYX UI within ${Math.round(timeoutMs / 1000)}s`));
    }, timeoutMs);

    const finish = (err: Error | null, handoffUrl?: string): void => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      if (err) {
        reject(err);
      } else {
        resolve({ child, uiUrl: handoffUrl || config.uiUrl });
      }
    };

    if (child.stdout) {
      const rlOut = readline.createInterface({ input: child.stdout });
      rlOut.on("line", (line) => {
        if (!settled && line.startsWith("TALYX UI: ")) {
          finish(null, line.slice("TALYX UI: ".length).trim());
          return;
        }
        process.stdout.write(`${line}\n`);
      });
    }

    if (child.stderr) {
      const rlErr = readline.createInterface({ input: child.stderr });
      rlErr.on("line", (line) => {
        pushTail(line);
        process.stderr.write(`${line}\n`);
      });
    }

    child.once("error", (error) => {
      finish(new Error(`Failed to spawn Host: ${error.message}`));
    });

    child.once("exit", (code, signal) => {
      if (!settled) {
        const detail = stderrTail.length > 0 ? `\n${stderrTail.join("\n")}` : "";
        finish(new Error(`Backend exited before launch handoff (code=${code}, signal=${signal})${detail}`));
      }
    });
  });
}

/** Force-kill a Host process tree when graceful stdin shutdown times out (anti-orphan contract). */
export function forceKillProcessTree(
  child: ChildProcess,
  platform: NodeJS.Platform = process.platform,
): void {
  const pid = child.pid;
  if (!pid) return;
  if (platform === "win32") {
    const sysRoot = process.env.SystemRoot || process.env.SYSTEMROOT || "C:\\Windows";
    const taskkill = path.join(sysRoot, "System32", "taskkill.exe");
    const cmd = fs.existsSync(taskkill) ? taskkill : "taskkill.exe";
    spawnSync(cmd, ["/PID", String(pid), "/T", "/F"], { windowsHide: true, stdio: "ignore" });
    return;
  }
  try {
    process.kill(-pid, "SIGKILL");
  } catch (error) {
    const code = (error as NodeJS.ErrnoException).code;
    if (code !== "ESRCH") {
      console.warn(`Failed to kill process group -${pid}:`, error);
    }
    try {
      child.kill("SIGKILL");
    } catch (innerError) {
      if ((innerError as NodeJS.ErrnoException).code !== "ESRCH") {
        console.warn(`Failed to kill process ${pid}:`, innerError);
      }
    }
  }
}

/** Request graceful Host shutdown by closing stdin, then force-kill the process tree after `timeoutMs`. */
export async function stopHost(
  child: ChildProcess | null,
  timeoutMs = 90_000,
  platform: NodeJS.Platform = process.platform,
): Promise<number> {
  if (!child) return 0;
  if (child.exitCode !== null || child.signalCode !== null) {
    return child.exitCode ?? 1;
  }
  try {
    child.stdin?.end();
  } catch (error) {
    console.warn("Failed to close Host stdin:", error);
  }
  const exited = await new Promise<{ exited: boolean; code: number }>((resolve) => {
    let done = false;
    const finish = (didExit: boolean, code: number): void => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      resolve({ exited: didExit, code });
    };
    const timer = setTimeout(() => finish(false, 1), timeoutMs);
    child.once("exit", (code) => finish(true, code ?? 1));
  });
  if (exited.exited) {
    return exited.code;
  }
  console.warn(`Host process ${child.pid ?? "unknown"} did not exit within ${timeoutMs}ms; force-killing process tree`);
  forceKillProcessTree(child, platform);
  await new Promise<void>((resolve) => {
    const timer = setTimeout(resolve, 10_000);
    child.once("exit", () => {
      clearTimeout(timer);
      resolve();
    });
  });
  return child.exitCode ?? 1;
}

/** Stop a spawned development Vite frontend quickly without waiting on stdin-EOF timeouts. */
export async function stopDevFrontend(
  child: ChildProcess | null,
  timeoutMs = 3_000,
  platform: NodeJS.Platform = process.platform,
): Promise<void> {
  if (!child || child.exitCode !== null || child.signalCode !== null) {
    return;
  }
  const waitExit = (limitMs: number): Promise<boolean> =>
    new Promise((resolve) => {
      if (child.exitCode !== null || child.signalCode !== null) {
        resolve(true);
        return;
      }
      let done = false;
      const finish = (exited: boolean): void => {
        if (done) return;
        done = true;
        clearTimeout(timer);
        child.off("exit", onExit);
        resolve(exited);
      };
      const onExit = (): void => finish(true);
      const timer = setTimeout(() => finish(false), limitMs);
      child.once("exit", onExit);
    });

  if (platform === "win32") {
    forceKillProcessTree(child, platform);
    await waitExit(timeoutMs);
    return;
  }

  const pid = child.pid;
  if (pid) {
    try {
      process.kill(-pid, "SIGTERM");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "ESRCH") {
        try {
          child.kill("SIGTERM");
        } catch (innerError) {
          if ((innerError as NodeJS.ErrnoException).code !== "ESRCH") {
            console.warn(`Failed to send SIGTERM to dev frontend ${pid}:`, innerError);
          }
        }
      }
    }
  }
  if (await waitExit(timeoutMs)) {
    return;
  }
  forceKillProcessTree(child, platform);
  await waitExit(2_000);
}

function waitForHttp200(
  url: string,
  child: ChildProcess,
  timeoutMs = 60_000,
  stderrTail?: readonly string[],
): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const check = (): void => {
      if (child.exitCode !== null) {
        const detail = stderrTail && stderrTail.length > 0 ? `\n${stderrTail.join("\n")}` : "";
        reject(new Error(`Desktop frontend exit code: ${child.exitCode}${detail}`));
        return;
      }
      if (Date.now() >= deadline) {
        reject(new Error("Desktop frontend did not listen in time"));
        return;
      }
      const req = http.get(url, { timeout: 2000 }, (res) => {
        res.resume();
        if (res.statusCode === 200) {
          resolve();
        } else {
          setTimeout(check, 150);
        }
      });
      req.on("error", () => setTimeout(check, 150));
      req.on("timeout", () => {
        req.destroy();
        setTimeout(check, 150);
      });
    };
    check();
  });
}

/** Spawn the local Vite frontend in an unbuilt source checkout when `--ui-url` is not supplied. */
export async function spawnDevFrontend(opts: {
  installRoot: string;
  frontendPort: number;
  backendPort: number;
  nodePath?: string;
}): Promise<{ child: ChildProcess; uiUrl: string }> {
  const viteBin = path.join(opts.installRoot, "web", "node_modules", "vite", "bin", "vite.js");
  if (!fs.existsSync(viteBin)) {
    throw new Error(`Development frontend entry not found: ${viteBin}`);
  }
  const executable = opts.nodePath ? path.resolve(opts.nodePath) : process.execPath;
  const env: NodeJS.ProcessEnv = {
    ...process.env,
    TALYX_DEV_BACKEND: `http://127.0.0.1:${opts.backendPort}`,
    ...(opts.nodePath ? {} : { ELECTRON_RUN_AS_NODE: "1" }),
  };
  const uiUrl = `http://127.0.0.1:${opts.frontendPort}/`;
  const child = spawn(
    executable,
    [viteBin, "--host", "127.0.0.1", "--port", String(opts.frontendPort), "--strictPort"],
    {
      cwd: path.join(opts.installRoot, "web"),
      env,
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      detached: process.platform !== "win32",
    },
  );
  const stderrTail: string[] = [];
  if (child.stdout) {
    const rlOut = readline.createInterface({ input: child.stdout });
    rlOut.on("line", (line) => {
      process.stdout.write(`${line}\n`);
    });
  }
  if (child.stderr) {
    const rlErr = readline.createInterface({ input: child.stderr });
    rlErr.on("line", (line) => {
      stderrTail.push(line);
      if (stderrTail.length > 40) stderrTail.shift();
      process.stderr.write(`${line}\n`);
    });
  }
  try {
    await waitForHttp200(uiUrl, child, 60_000, stderrTail);
  } catch (error) {
    await stopDevFrontend(child, 3_000, process.platform);
    throw error;
  }
  return { child, uiUrl };
}
