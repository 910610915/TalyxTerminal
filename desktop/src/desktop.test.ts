import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { EventEmitter } from "node:events";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { after, before, describe, it } from "node:test";
import type { BrowserWindow } from "electron";
import { WebSocketServer, type WebSocket } from "ws";
import { buildHostArgs, buildHostEnv, pickBackendPort, probeRunningHost, stopDevFrontend } from "./backend";
import { BridgeError, HostBridge } from "./bridge";
import { frontendBuildStamp, invalidateStaleWebCache } from "./cache";
import { capturePanelFromWindow, cropBox, PanelNotCapturableError, rectsClose, saveCapturePng } from "./capture";
import { DesktopEffectsController } from "./effects";
import { buildLoginItemSettings, legacyWindowsRunValueName, shouldStartHiddenAtLaunch } from "./loginItem";
import { WindowManager } from "./windows";
import {
  dataRootIdentity,
  isAllowedExternalUrl,
  isLoopbackHttpUrl,
  isSameOrigin,
  parseCliArgs,
  resolveDataRoot,
  resolveUserDataDir,
  shouldHoldAppMutex,
} from "./paths";
import { normalizePickOptions } from "./pickOptions";
import {
  computeInsetLeftPx,
  computeTrafficLightPosition,
  DARK_BACKGROUND,
  layoutScaleToZoom,
  LIGHT_BACKGROUND,
  resolveThemeBackground,
  validateZoomFactor,
} from "./theme";
import { buildWindowsInstallScript, resolveRelaunchCommand } from "./updateInstall";

function findRepoRoot(startDir = __dirname): string {
  for (const seed of [startDir, process.cwd()]) {
    let dir = path.resolve(seed);
    while (true) {
      if (
        fs.existsSync(path.join(dir, "pyproject.toml"))
        && fs.existsSync(path.join(dir, "desktop", "package.json"))
      ) {
        return dir;
      }
      const parent = path.dirname(dir);
      if (parent === dir) break;
      dir = parent;
    }
  }
  return path.resolve(startDir, "../..");
}

function makeTempDir(prefix: string): string {
  const base = path.join(findRepoRoot(), "output", "tmp");
  fs.mkdirSync(base, { recursive: true });
  return fs.mkdtempSync(path.join(base, prefix));
}

describe("paths and CLI contract", () => {
  it("parses all supported desktop CLI flags and ignores Chromium flags", () => {
    const parsed = parseCliArgs([
      "TALYX.exe",
      "--allow-file-access-from-files",
      "--data-root",
      "C:\\Data\\TALYX",
      "--ui-url=http://127.0.0.1:8751/",
      "--backend-port",
      "8751",
      "--profile",
      "C:\\Data\\profile",
      "--workspace-id=ws-42",
      "--start-in-tray",
      "--attach",
      "--remote-debugging-port=9222",
    ]);
    assert.equal(parsed.dataRoot, "C:\\Data\\TALYX");
    assert.equal(parsed.uiUrl, "http://127.0.0.1:8751/");
    assert.equal(parsed.backendPort, 8751);
    assert.equal(parsed.profile, "C:\\Data\\profile");
    assert.equal(parsed.workspaceId, "ws-42");
    assert.equal(parsed.startInTray, true);
    assert.equal(parsed.attach, true);
    assert.equal(parsed.remoteDebuggingPort, 9222);
  });

  it("resolves canonical dataRoot in strict priority without using Windows Roaming AppData", () => {
    const installRoot = path.resolve("/opt/talyx");
    const winEnv = {
      LOCALAPPDATA: "C:\\Users\\Alice\\AppData\\Local",
      APPDATA: "C:\\Users\\Alice\\AppData\\Roaming",
    };
    assert.equal(
      resolveDataRoot({
        cliDataRoot: "/custom/data",
        env: { ...winEnv, TALYX_DATA_DIR: "/env/data" },
        platform: "win32",
        installRoot,
        packaged: true,
      }),
      path.resolve("/custom/data"),
    );
    assert.equal(
      resolveDataRoot({
        env: { ...winEnv, TALYX_DATA_DIR: "/env/data" },
        platform: "win32",
        installRoot,
        packaged: true,
      }),
      path.resolve("/env/data"),
    );
    assert.equal(
      resolveDataRoot({
        env: winEnv,
        platform: "win32",
        installRoot,
        packaged: true,
      }),
      path.resolve("C:\\Users\\Alice\\AppData\\Local", "TALYX", "Data"),
    );
    assert.equal(
      resolveDataRoot({
        env: {},
        platform: "darwin",
        homeDir: "/Users/alice",
        installRoot,
        packaged: true,
      }),
      path.resolve("/Users/alice", "Library", "Application Support", "TALYX", "Data"),
    );
    assert.equal(
      resolveDataRoot({
        env: {},
        platform: "win32",
        installRoot,
        packaged: false,
      }),
      path.resolve(installRoot, "data", "store"),
    );
  });

  it("derives userDataDir and AppMutex policy correctly", () => {
    const installRoot = path.resolve("/repo");
    const dataRoot = path.resolve("/repo/data/store");
    assert.equal(resolveUserDataDir(dataRoot), path.join(dataRoot, "desktop"));
    assert.equal(resolveUserDataDir(dataRoot, "/custom/profile"), path.resolve("/custom/profile"));
    assert.equal(shouldHoldAppMutex({ platform: "win32", packaged: true, dataRoot: "/trial", installRoot }), true);
    assert.equal(shouldHoldAppMutex({ platform: "win32", packaged: false, dataRoot, installRoot }), true);
    assert.equal(shouldHoldAppMutex({ platform: "win32", packaged: false, dataRoot: "/trial", installRoot }), false);
    assert.equal(shouldHoldAppMutex({ platform: "darwin", packaged: true, dataRoot, installRoot }), false);
  });

  it("validates loopback HTTP, same-origin, and external URL whitelists", () => {
    assert.equal(isLoopbackHttpUrl("http://127.0.0.1:8000/"), true);
    assert.equal(isLoopbackHttpUrl("http://localhost:5173/"), true);
    assert.equal(isLoopbackHttpUrl("https://127.0.0.1:8000/"), false);
    assert.equal(isLoopbackHttpUrl("http://example.com/"), false);

    assert.equal(isSameOrigin("http://127.0.0.1:8000/foo?workspaceId=1", "http://127.0.0.1:8000/"), true);
    assert.equal(isSameOrigin("http://127.0.0.1:8001/", "http://127.0.0.1:8000/"), false);
    assert.equal(isSameOrigin("file:///C:/Windows/win.ini", "http://127.0.0.1:8000/"), false);

    assert.equal(isAllowedExternalUrl("https://github.com/TalyxTerminal/TalyxTerminal"), true);
    assert.equal(isAllowedExternalUrl("http://127.0.0.1:8000/"), true);
    assert.equal(isAllowedExternalUrl("file:///etc/passwd"), false);
    assert.equal(isAllowedExternalUrl("javascript:alert(1)"), false);
  });
});

describe("theme, zoom, and macOS traffic light geometry", () => {
  it("resolves theme polarity and custom background hex", () => {
    assert.deepEqual(resolveThemeBackground(null, "dark"), { color: DARK_BACKGROUND, polarity: "dark" });
    assert.deepEqual(resolveThemeBackground(null, "light"), { color: LIGHT_BACKGROUND, polarity: "light" });
    assert.deepEqual(resolveThemeBackground("#fff", "dark"), { color: "#ffffff", polarity: "light" });
    assert.deepEqual(resolveThemeBackground("#101214", "light"), { color: "#101214", polarity: "dark" });
  });

  it("clamps layoutScale and computes dynamic macOS traffic light position and insetLeftPx", () => {
    assert.equal(layoutScaleToZoom(100), 1);
    assert.equal(layoutScaleToZoom(50), 0.8);
    assert.equal(layoutScaleToZoom(200), 1.5);
    assert.equal(layoutScaleToZoom("bad"), 1);
    assert.throws(() => validateZoomFactor(3.0));
    assert.throws(() => validateZoomFactor(Number.NaN));

    assert.deepEqual(computeTrafficLightPosition(1.0), { x: 16, y: 18 });
    assert.deepEqual(computeTrafficLightPosition(1.5), { x: 16, y: 30 });
    assert.deepEqual(computeTrafficLightPosition(0.8), { x: 16, y: 13 });

    assert.equal(computeInsetLeftPx("win32", 1.0, false), 0);
    assert.equal(computeInsetLeftPx("darwin", 1.0, true), 0);
    assert.equal(computeInsetLeftPx("darwin", 1.0, false), 78);
    assert.equal(computeInsetLeftPx("darwin", 1.5, false), 52);
    assert.equal(computeInsetLeftPx("darwin", 0.8, false), 98);
  });
});

describe("web cache invalidation", () => {
  it("clears only HTTP/code caches on web/dist change and preserves user storage", () => {
    const tmp = makeTempDir("cache-");
    try {
      const dist = path.join(tmp, "web", "dist");
      const userData = path.join(tmp, "desktop");
      fs.mkdirSync(path.join(dist, "entries"), { recursive: true });
      fs.writeFileSync(path.join(dist, "index.html"), "<html>v1</html>");
      fs.writeFileSync(path.join(dist, "entries", "main.js"), "console.log(1);");

      fs.mkdirSync(path.join(userData, "Cache"), { recursive: true });
      fs.mkdirSync(path.join(userData, "Code Cache"), { recursive: true });
      fs.mkdirSync(path.join(userData, "Local Storage"), { recursive: true });
      fs.writeFileSync(path.join(userData, "Cache", "stale.bin"), "old");
      fs.writeFileSync(path.join(userData, "Code Cache", "stale.js"), "old");
      fs.writeFileSync(path.join(userData, "Local Storage", "keep.ldb"), "user-data");

      const stamp1 = frontendBuildStamp(dist);
      assert.ok(stamp1);
      assert.equal(invalidateStaleWebCache(userData, dist), true);
      assert.equal(fs.existsSync(path.join(userData, "Cache")), false);
      assert.equal(fs.existsSync(path.join(userData, "Code Cache")), false);
      assert.equal(fs.readFileSync(path.join(userData, "Local Storage", "keep.ldb"), "utf8"), "user-data");

      // Second startup with identical stamp does not clear newly populated cache.
      fs.mkdirSync(path.join(userData, "Cache"), { recursive: true });
      fs.writeFileSync(path.join(userData, "Cache", "fresh.bin"), "new");
      assert.equal(invalidateStaleWebCache(userData, dist), false);
      assert.equal(fs.existsSync(path.join(userData, "Cache", "fresh.bin")), true);

      // Updating web/dist triggers invalidation again.
      fs.writeFileSync(path.join(dist, "entries", "main.js"), "console.log(2);");
      assert.notEqual(frontendBuildStamp(dist), stamp1);
      assert.equal(invalidateStaleWebCache(userData, dist), true);
      assert.equal(fs.existsSync(path.join(userData, "Cache")), false);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe("Host launch env, args, and update install handoff", () => {
  it("injects full packaged environment contract for both win32 and darwin", () => {
    const tmp = makeTempDir("host-env-");
    try {
      const distDir = path.join(tmp, "web", "dist");
      fs.mkdirSync(distDir, { recursive: true });
      fs.writeFileSync(path.join(distDir, "index.html"), "<!doctype html>");

      const winArgs = buildHostArgs({
        installRoot: tmp,
        dataRoot: path.join(tmp, "data"),
        backendPort: 8123,
        uiUrl: "http://127.0.0.1:8123/",
        packaged: true,
        holdAppMutex: true,
        platform: "win32",
      });
      assert.ok(winArgs.includes("--desktop"));
      assert.ok(winArgs.includes("--web-dist"));
      assert.ok(winArgs.includes("--hold-app-mutex"));

      const winEnv = buildHostEnv({
        installRoot: tmp,
        dataRoot: path.join(tmp, "data"),
        backendPort: 8123,
        uiUrl: "http://127.0.0.1:8123/",
        packaged: true,
        holdAppMutex: true,
        platform: "win32",
        nodeExecutable: "C:\\App\\electron\\TALYX.exe",
        env: { PATH: "C:\\Windows\\System32", ELECTRON_RUN_AS_NODE: "1" },
      });
      assert.equal(winEnv.TALYX_PACKAGED_INSTALL, "1");
      assert.equal(winEnv.TALYX_NODE_EXECUTABLE, "C:\\App\\electron\\TALYX.exe");
      assert.equal(winEnv.TALYX_NODE_RUN_AS_NODE, "1");
      assert.equal(winEnv.ELECTRON_RUN_AS_NODE, undefined);
      assert.equal(winEnv.TALYX_RELEASE_LAUNCHER, path.join(tmp, "launch.py"));

      const macEnv = buildHostEnv({
        installRoot: "/Applications/TALYX.app/Contents/Resources",
        dataRoot: "/Users/alice/Library/Application Support/TALYX/Data",
        backendPort: 8123,
        uiUrl: "http://127.0.0.1:8123/",
        packaged: true,
        holdAppMutex: true,
        platform: "darwin",
        nodeExecutable: "/Applications/TALYX.app/Contents/MacOS/TALYX",
        env: { PATH: "/usr/bin:/bin" },
      });
      assert.equal(macEnv.TALYX_PACKAGED_INSTALL, "1");
      assert.equal(macEnv.TALYX_LIBOMP_PATH, path.join("/Applications/TALYX.app/Contents/Resources", "lib", "libomp.dylib"));
      assert.ok(macEnv.DYLD_FALLBACK_LIBRARY_PATH?.startsWith(path.join("/Applications/TALYX.app/Contents/Resources", "lib")));
      assert.equal(macEnv.TALYX_RELEASE_LAUNCHER, undefined);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("builds Windows update install helper waiting on installDir and relaunching cleanly", () => {
    const relaunch = resolveRelaunchCommand({
      packaged: true,
      installRoot: "C:\\Users\\Alice\\AppData\\Local\\Programs\\TALYX",
      execPath: "C:\\Users\\Alice\\AppData\\Local\\Programs\\TALYX\\electron\\TALYX.exe",
      argv: ["C:\\Users\\Alice\\AppData\\Local\\Programs\\TALYX\\electron\\TALYX.exe"],
    });
    assert.deepEqual(relaunch.command, ["C:\\Users\\Alice\\AppData\\Local\\Programs\\TALYX\\electron\\TALYX.exe"]);

    const script = buildWindowsInstallScript({
      pid: 4242,
      installerPath: "C:\\Data\\updates\\TALYX-Update-9.9.9.exe",
      version: "9.9.9",
      resultPath: "C:\\Data\\updates\\install.json",
      command: relaunch.command,
      workingDir: relaunch.workingDir,
      installDir: relaunch.workingDir,
    });
    assert.ok(script.includes("Get-CimInstance Win32_Process"));
    assert.ok(script.includes("$installPrefix"));
    assert.ok(script.includes("/SILENT /SUPPRESSMSGBOXES /NORESTART"));
    assert.ok(script.includes('"installer": "TALYX-Update-9.9.9.exe", "code": \' + $code'));
    assert.ok(!script.includes("-ArgumentList ''"), "must not pass empty ArgumentList to PowerShell Start-Process");
  });

  it("computes login item settings and legacy Run key name", () => {
    const name = legacyWindowsRunValueName("C:\\Users\\Alice\\AppData\\Local\\TALYX\\Data");
    assert.match(name, /^TALYX-[0-9a-f]{16}$/);
    assert.equal(name, `TALYX-${dataRootIdentity("C:\\Users\\Alice\\AppData\\Local\\TALYX\\Data", "win32").slice(0, 16)}`);

    const winPkg = buildLoginItemSettings({
      enabled: true,
      platform: "win32",
      packaged: true,
      execPath: "C:\\App\\electron\\TALYX.exe",
      mainScriptPath: "C:\\App\\desktop\\dist\\main.cjs",
      dataRoot: "C:\\Data",
    });
    assert.equal(winPkg.openAtLogin, true);
    assert.equal(winPkg.path, "C:\\App\\electron\\TALYX.exe");
    assert.deepEqual(winPkg.args, ["--start-in-tray", "--data-root", "C:\\Data"]);

    const macPkg = buildLoginItemSettings({
      enabled: true,
      platform: "darwin",
      packaged: true,
      execPath: "/Applications/TALYX.app/Contents/MacOS/TALYX",
      mainScriptPath: "/Applications/TALYX.app/Contents/Resources/desktop/dist/main.cjs",
      dataRoot: "/Users/alice/Library/Application Support/TALYX/Data",
    });
    assert.equal(macPkg.openAtLogin, true);
    assert.equal(macPkg.openAsHidden, true);
    assert.equal("args" in macPkg, false, "macOS SMAppService ignores args; must not emit dead args");
    assert.equal("path" in macPkg, false);
  });

  it("decides hidden initial launch for startInTray, macOS login-item launches, and second-instance activation", () => {
    // Normal launch stays visible on both platforms.
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "darwin",
        startInTray: false,
        loginItemSettings: { wasOpenedAtLogin: false, wasOpenedAsHidden: false },
        earlySecondInstanceActivate: false,
      }),
      false,
    );
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "win32",
        startInTray: false,
        loginItemSettings: null,
        earlySecondInstanceActivate: false,
      }),
      false,
    );

    // Explicit --start-in-tray starts hidden unless overridden by an early second-instance activation.
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "win32",
        startInTray: true,
        loginItemSettings: null,
        earlySecondInstanceActivate: false,
      }),
      true,
    );
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "win32",
        startInTray: true,
        loginItemSettings: null,
        earlySecondInstanceActivate: true,
      }),
      false,
    );

    // macOS SMAppService login launches set wasOpenedAtLogin (and legacy macOS sets wasOpenedAsHidden).
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "darwin",
        startInTray: false,
        loginItemSettings: { wasOpenedAtLogin: true, wasOpenedAsHidden: false },
        earlySecondInstanceActivate: false,
      }),
      true,
    );
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "darwin",
        startInTray: false,
        loginItemSettings: { wasOpenedAtLogin: false, wasOpenedAsHidden: true },
        earlySecondInstanceActivate: false,
      }),
      true,
    );
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "darwin",
        startInTray: false,
        loginItemSettings: { wasOpenedAtLogin: true, wasOpenedAsHidden: true },
        earlySecondInstanceActivate: true,
      }),
      false,
    );

    // Windows ignores macOS-only loginItemSettings fields.
    assert.equal(
      shouldStartHiddenAtLaunch({
        platform: "win32",
        startInTray: false,
        loginItemSettings: { wasOpenedAtLogin: true, wasOpenedAsHidden: true },
        earlySecondInstanceActivate: false,
      }),
      false,
    );
  });
});

describe("capture crop math and path picker validation", () => {
  it("maps zoomed/DPI CSS rects proportionally and rejects distortion or drift", () => {
    assert.equal(rectsClose([1000, 600, 10, 20, 400, 300], [1000, 600, 10.4, 20.1, 400, 300]), true);
    assert.equal(rectsClose([1000, 600, 10, 20, 400, 300], [1000, 600, 12, 20, 400, 300]), false);

    // 125% zoom + 200% DPI => 2.5x bitmap scale
    assert.deepEqual(cropBox({ width: 2500, height: 1500 }, [1000, 600, 100, 60, 500, 360]), {
      x: 250,
      y: 150,
      width: 1000,
      height: 750,
    });
    assert.throws(() => cropBox({ width: 2000, height: 600 }, [1000, 600, 0, 0, 500, 300]), PanelNotCapturableError);

    const tmp = makeTempDir("captures-");
    try {
      const oldFile = path.join(tmp, "stale.png");
      fs.writeFileSync(oldFile, "old");
      const oldTime = new Date(Date.now() - 25 * 3600 * 1000);
      fs.utimesSync(oldFile, oldTime, oldTime);

      const saved = saveCapturePng(tmp, Buffer.from("fake-png-bytes"));
      assert.equal(fs.existsSync(oldFile), false);
      assert.equal(fs.existsSync(saved.path), true);
      assert.equal(saved.bytes, 14);
      assert.equal(saved.sha256.length, 64);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("normalizes pickPath options and rejects malformed inputs", () => {
    const normalized = normalizePickOptions({
      mode: "save_file",
      title: "  Export configuration  ",
      defaultName: "folder/backup.talyx-profile.zip",
      filters: [{ name: "TALYX archive", extensions: ["*.zip", ".json"] }],
      initialDir: os.tmpdir(),
    });
    assert.equal(normalized.mode, "save_file");
    assert.equal(normalized.title, "Export configuration");
    assert.equal(normalized.defaultName, "backup.talyx-profile.zip");
    assert.equal(normalized.defaultExtension, "zip");
    assert.deepEqual(normalized.filters, [{ name: "TALYX archive", extensions: ["zip", "json"] }]);
    assert.equal(normalized.initialDir, path.resolve(os.tmpdir()));

    assert.throws(() => normalizePickOptions({ mode: "invalid" }));
    assert.throws(() => normalizePickOptions({ mode: "file", filters: [{ name: "", extensions: ["zip"] }] }));
  });
});

describe("HostBridge /ws/bridge desktop protocol", () => {
  let tmp: string;
  let wss: WebSocketServer;
  let port: number;
  let receivedHeaders: Array<Record<string, string | string[] | undefined>> = [];
  let receivedFrames: Array<Record<string, unknown>> = [];
  let connCount = 0;

  before(async () => {
    tmp = makeTempDir("bridge-");
    fs.mkdirSync(path.join(tmp, "host"), { recursive: true });
    fs.writeFileSync(path.join(tmp, "host", "instance.json"), JSON.stringify({ desktopToken: "secret-tok-1" }));

    wss = new WebSocketServer({ host: "127.0.0.1", port: 0, path: "/ws/bridge" });
    await new Promise<void>((resolve) => wss.once("listening", resolve));
    const addr = wss.address();
    assert.ok(addr && typeof addr !== "string");
    port = addr.port;

    wss.on("connection", (ws: WebSocket, req) => {
      connCount += 1;
      const myConn = connCount;
      receivedHeaders.push(req.headers);
      ws.send(Buffer.from(`${JSON.stringify({ t: "welcome", session: `s-${myConn}`, bootId: "boot-1" })}\n`));

      ws.on("message", (raw) => {
        const text = raw.toString("utf8");
        const nl = text.indexOf("\n");
        const env = JSON.parse(nl >= 0 ? text.slice(0, nl) : text) as Record<string, unknown>;
        receivedFrames.push(env);
        if (env.t === "call") {
          if (env.cap === "fail.action") {
            ws.send(Buffer.from(`${JSON.stringify({ t: "error", id: env.id, err: { code: "denied", message: "Nope" } })}\n`));
          } else if (env.cap === "trigger.toast") {
            ws.send(Buffer.from(`${JSON.stringify({ t: "desktop_toast", id: "toast-1", title: "Hi", message: "Body", silent: true })}\n`));
            ws.send(Buffer.from(`${JSON.stringify({ t: "desktop_activate" })}\n`));
            ws.send(Buffer.from(`${JSON.stringify({ t: "result", id: env.id })}\n${JSON.stringify({ sent: true })}`));
          } else {
            ws.send(Buffer.from(`${JSON.stringify({ t: "result", id: env.id })}\n${JSON.stringify({ conn: myConn, cap: env.cap })}`));
          }
        } else if (env.t === "sub") {
          ws.send(Buffer.from(`${JSON.stringify({ t: "result", id: env.id })}\n`));
          ws.send(Buffer.from(`${JSON.stringify({ t: "item", sub: env.sub })}\n${JSON.stringify({ conn: myConn })}`));
          if (myConn === 1 && env.cap === "platform.settings.changes") {
            setTimeout(() => ws.close(1011, "simulated drop"), 40);
          }
        }
      });
    });
  });

  after(async () => {
    await new Promise<void>((resolve) => wss.close(() => resolve()));
    fs.rmSync(tmp, { recursive: true, force: true });
  });

  it("authenticates without Origin, sends desktop_hello, handles toast/activate/resume, and resubscribes on reconnect", async () => {
    const toasts: Array<{ id: string; title: string; message: string; silent: boolean }> = [];
    let activated = 0;
    const streamItems: unknown[] = [];

    const bridge = new HostBridge({
      url: `ws://127.0.0.1:${port}/ws/bridge`,
      dataRoot: tmp,
      reconnectDelaysMs: [30, 50],
      onDesktopToast: (payload) => {
        toasts.push(payload);
        bridge.sendToastResult(payload.id, true, null);
        bridge.sendToastClicked(payload.id);
      },
      onDesktopActivate: () => {
        activated += 1;
      },
    });

    try {
      await bridge.connect();
      assert.equal(bridge.session, "s-1");
      assert.equal(receivedHeaders[0].authorization, "Bearer secret-tok-1");
      assert.equal(receivedHeaders[0].origin, undefined);

      const res = await bridge.call<{ sent: boolean }>("trigger.toast", {});
      assert.deepEqual(res, { sent: true });
      assert.deepEqual(toasts, [{ id: "toast-1", title: "Hi", message: "Body", silent: true }]);
      assert.equal(activated, 1);

      bridge.sendPowerResume();

      await assert.rejects(() => bridge.call("fail.action", {}), (err: unknown) => {
        return err instanceof BridgeError && err.code === "denied";
      });

      const unsub = await bridge.subscribe("platform.settings.changes", {}, (item) => {
        streamItems.push(item);
      });

      // Wait for simulated disconnect + automatic reconnect + auto-resubscribe delivering conn 2 item.
      const deadline = Date.now() + 5000;
      while (streamItems.length < 2 && Date.now() < deadline) {
        await new Promise((r) => setTimeout(r, 25));
      }
      unsub();

      assert.deepEqual(streamItems, [{ conn: 1 }, { conn: 2 }]);
      const hellos = receivedFrames.filter((f) => f.t === "desktop_hello");
      assert.ok(hellos.length >= 2);
      assert.deepEqual(hellos[0].capabilities, ["toast", "capture", "activate"]);
      assert.ok(receivedFrames.some((f) => f.t === "desktop_toast_result" && f.id === "toast-1" && f.ok === true));
      assert.ok(receivedFrames.some((f) => f.t === "desktop_toast_clicked" && f.id === "toast-1"));
      assert.ok(receivedFrames.some((f) => f.t === "desktop_power_resume"));
    } finally {
      bridge.close();
    }
  });
});

describe("pickBackendPort, probeRunningHost, and stopDevFrontend", () => {
  it("picks an alternate free port when preferred port is occupied and reuses it once freed", async () => {
    const server = net.createServer();
    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const addr = server.address();
    assert.ok(addr && typeof addr !== "string");
    const busyPort = addr.port;
    try {
      const picked = await pickBackendPort(busyPort);
      assert.notEqual(picked, busyPort);
      assert.ok(picked > 0 && picked <= 65535);
    } finally {
      await new Promise<void>((resolve) => server.close(() => resolve()));
    }
    const reused = await pickBackendPort(busyPort);
    assert.equal(reused, busyPort);
  });

  it("rejects non-TALYX TCP/HTTP listeners, mismatched tokens, and dead PIDs on stale instance.json, and accepts live authenticated Host", async () => {
    const tmp = makeTempDir("probe-host-");
    const hostDir = path.join(tmp, "host");
    fs.mkdirSync(hostDir, { recursive: true });
    const instancePath = path.join(hostDir, "instance.json");

    const writeInstance = (data: Record<string, unknown>): void => {
      fs.writeFileSync(instancePath, JSON.stringify(data), "utf8");
    };

    try {
      // 1a. Raw unrelated TCP listener (accepts socket, sends non-HTTP banner).
      const tcpSockets = new Set<net.Socket>();
      const tcpServer = net.createServer((sock) => {
        tcpSockets.add(sock);
        sock.on("close", () => tcpSockets.delete(sock));
        sock.on("error", () => undefined);
        sock.resume();
        sock.write("UNRELATED-TCP-SERVICE\r\n");
      });
      await new Promise<void>((resolve) => tcpServer.listen(0, "127.0.0.1", resolve));
      const tcpAddr = tcpServer.address();
      assert.ok(tcpAddr && typeof tcpAddr !== "string");
      try {
        writeInstance({
          pid: process.pid,
          port: tcpAddr.port,
          uiUrl: `http://127.0.0.1:${tcpAddr.port}/`,
          desktopToken: "tok-tcp",
        });
        assert.equal(await probeRunningHost(tmp, 400), null);
      } finally {
        for (const s of tcpSockets) s.destroy();
        await new Promise<void>((resolve) => tcpServer.close(() => resolve()));
      }

      // 1b. Silent raw TCP listener (accepts socket, never responds -> timeout returns null).
      const silentSockets = new Set<net.Socket>();
      const silentServer = net.createServer((sock) => {
        silentSockets.add(sock);
        sock.on("close", () => silentSockets.delete(sock));
        sock.on("error", () => undefined);
        sock.resume();
      });
      await new Promise<void>((resolve) => silentServer.listen(0, "127.0.0.1", resolve));
      const silentAddr = silentServer.address();
      assert.ok(silentAddr && typeof silentAddr !== "string");
      try {
        writeInstance({
          pid: process.pid,
          port: silentAddr.port,
          uiUrl: `http://127.0.0.1:${silentAddr.port}/`,
          desktopToken: "tok-silent",
        });
        assert.equal(await probeRunningHost(tmp, 250), null);
      } finally {
        for (const s of silentSockets) s.destroy();
        await new Promise<void>((resolve) => silentServer.close(() => resolve()));
      }

      // 2. Unrelated plain HTTP server returning 200 OK.
      const httpServer = http.createServer((_req, res) => {
        res.writeHead(200, { "Content-Type": "text/plain" });
        res.end("not talyx");
      });
      await new Promise<void>((resolve) => httpServer.listen(0, "127.0.0.1", resolve));
      const httpAddr = httpServer.address();
      assert.ok(httpAddr && typeof httpAddr !== "string");
      try {
        writeInstance({
          pid: process.pid,
          port: httpAddr.port,
          uiUrl: `http://127.0.0.1:${httpAddr.port}/`,
          desktopToken: "tok-http",
        });
        assert.equal(await probeRunningHost(tmp, 400), null);
      } finally {
        httpServer.closeAllConnections();
        await new Promise<void>((resolve) => httpServer.close(() => resolve()));
      }

      // 3. Authenticated /ws/bridge server: rejects wrong token (4403), rejects dead PID, accepts matching token + welcome.
      const expectedToken = "valid-host-token";
      const wss = new WebSocketServer({ host: "127.0.0.1", port: 0, path: "/ws/bridge" });
      await new Promise<void>((resolve) => wss.once("listening", resolve));
      const wsAddr = wss.address();
      assert.ok(wsAddr && typeof wsAddr !== "string");
      wss.on("connection", (ws, req) => {
        const hasOrigin = Boolean(req.headers.origin);
        if (hasOrigin || req.headers.authorization !== `Bearer ${expectedToken}`) {
          ws.close(4403);
          return;
        }
        ws.send(Buffer.from(`${JSON.stringify({ t: "welcome", session: "s_live", bootId: "boot-ok" })}\n`));
      });
      try {
        // Wrong token (e.g. another TALYX Host for a different dataRoot on the same port).
        writeInstance({
          pid: process.pid,
          port: wsAddr.port,
          uiUrl: `http://127.0.0.1:${wsAddr.port}/`,
          desktopToken: "stale-other-token",
        });
        assert.equal(await probeRunningHost(tmp, 500), null);

        // Dead PID in stale instance.json.
        writeInstance({
          pid: 999_999_991,
          port: wsAddr.port,
          uiUrl: `http://127.0.0.1:${wsAddr.port}/`,
          desktopToken: expectedToken,
        });
        assert.equal(await probeRunningHost(tmp, 500), null);

        // Live Host with matching token and valid welcome.
        writeInstance({
          pid: process.pid,
          port: wsAddr.port,
          uiUrl: `http://127.0.0.1:${wsAddr.port}/`,
          desktopToken: expectedToken,
        });
        assert.deepEqual(await probeRunningHost(tmp, 1000), {
          port: wsAddr.port,
          uiUrl: `http://127.0.0.1:${wsAddr.port}/`,
        });
      } finally {
        for (const client of wss.clients) client.terminate();
        await new Promise<void>((resolve) => wss.close(() => resolve()));
      }
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });

  it("stopDevFrontend terminates a spawned frontend process quickly without a 15s stdin-EOF stall", async () => {
    const child = spawn(process.execPath, ["-e", "setInterval(() => {}, 1000);"], {
      stdio: ["ignore", "pipe", "pipe"],
      windowsHide: true,
      detached: process.platform !== "win32",
    });
    const t0 = Date.now();
    await stopDevFrontend(child, 3_000, process.platform);
    const elapsed = Date.now() - t0;
    assert.ok(child.exitCode !== null || child.signalCode !== null, "dev frontend child must have exited");
    assert.ok(elapsed < 5_000, `stopDevFrontend took too long (${elapsed}ms)`);
  });
});

interface FakeBrowserWindow {
  win: BrowserWindow;
  wc: EventEmitter & {
    id: number;
    url: string;
    sent: Array<{ channel: string; payload: unknown }>;
    emitNavigation: (url: string) => { prevented: boolean };
    emitFrameNavigation: (url: string, isMainFrame: boolean) => { prevented: boolean };
  };
  events: EventEmitter;
  state: {
    destroyed: boolean;
    visible: boolean;
    minimized: boolean;
    maximized: boolean;
    fullScreen: boolean;
    closeCount: number;
    hideCount: number;
    showCount: number;
    focusCount: number;
    loadUrls: string[];
  };
  resolveLoad: () => void;
  finishLoad: () => void;
  triggerClose: () => { prevented: boolean };
}

function createFakeBrowserWindow(
  id: number,
  opts: { deferLoad?: boolean; workspaceIds?: () => string[] } = {},
): FakeBrowserWindow {
  const events = new EventEmitter();
  const wcEvents = new EventEmitter();
  const state = {
    destroyed: false,
    visible: false,
    minimized: false,
    maximized: false,
    fullScreen: false,
    closeCount: 0,
    hideCount: 0,
    showCount: 0,
    focusCount: 0,
    loadUrls: [] as string[],
  };
  let zoomFactor = 1;
  let resolveLoadFn: () => void = () => undefined;

  const sent: Array<{ channel: string; payload: unknown }> = [];
  const wc = Object.assign(wcEvents, {
    id,
    url: "",
    sent,
    getURL: () => wc.url,
    getZoomFactor: () => zoomFactor,
    setZoomFactor: (f: number) => {
      zoomFactor = f;
    },
    setVisualZoomLevelLimits: async () => undefined,
    setWindowOpenHandler: () => undefined,
    send: (channel: string, payload?: unknown) => {
      sent.push({ channel, payload });
    },
    executeJavaScript: async () => (opts.workspaceIds ? opts.workspaceIds() : []),
    emitNavigation: (url: string) => {
      let prevented = false;
      wcEvents.emit("will-navigate", { preventDefault: () => { prevented = true; } }, url);
      return { prevented };
    },
    emitFrameNavigation: (url: string, isMainFrame: boolean) => {
      let prevented = false;
      wcEvents.emit("will-frame-navigate", {
        url,
        isMainFrame,
        preventDefault: () => { prevented = true; },
      });
      return { prevented };
    },
  });

  const triggerClose = (): { prevented: boolean } => {
    let prevented = false;
    events.emit("close", { preventDefault: () => { prevented = true; } });
    if (!prevented) {
      state.destroyed = true;
      events.emit("closed");
    }
    return { prevented };
  };

  const win = Object.assign(events, {
    webContents: wc,
    isDestroyed: () => state.destroyed,
    isVisible: () => state.visible,
    isMinimized: () => state.minimized,
    isMaximized: () => state.maximized,
    isFullScreen: () => state.fullScreen,
    setBackgroundColor: () => undefined,
    setWindowButtonPosition: () => undefined,
    show: () => {
      state.visible = true;
      state.showCount += 1;
    },
    hide: () => {
      state.visible = false;
      state.hideCount += 1;
    },
    focus: () => {
      state.focusCount += 1;
    },
    minimize: () => {
      state.minimized = true;
    },
    restore: () => {
      state.minimized = false;
    },
    maximize: () => {
      state.maximized = true;
    },
    unmaximize: () => {
      state.maximized = false;
    },
    close: () => {
      state.closeCount += 1;
      triggerClose();
    },
    destroy: () => {
      state.destroyed = true;
      events.emit("closed");
    },
    loadURL: async (url: string) => {
      wc.url = url;
      state.loadUrls.push(url);
      if (opts.deferLoad) {
        await new Promise<void>((resolve) => {
          resolveLoadFn = resolve;
        });
      }
    },
  }) as unknown as BrowserWindow;

  return {
    win,
    wc,
    events,
    state,
    resolveLoad: () => resolveLoadFn(),
    finishLoad: () => {
      wcEvents.emit("did-finish-load");
    },
    triggerClose,
  };
}

describe("WindowManager behavioral guarantees", () => {
  for (const platform of ["win32", "darwin"] as const) {
    it(`destroys secondary windows and hides only the last remaining window on ${platform}`, async () => {
      let nextId = 1;
      const created: FakeBrowserWindow[] = [];
      const wm = new WindowManager({
        uiUrl: "http://127.0.0.1:8000/",
        installRoot: "/repo",
        preloadPath: "/repo/desktop/dist/preload.cjs",
        isQuitting: () => false,
        onExitWindowReset: () => undefined,
        platform,
        createBrowserWindow: () => {
          const fake = createFakeBrowserWindow(nextId++);
          created.push(fake);
          return fake.win;
        },
        openExternal: async () => undefined,
        attachContextMenu: () => undefined,
      });

      const w1 = await wm.openWindow("ws-1");
      const w2 = await wm.openWindow("ws-2");
      assert.equal(wm.all().length, 2);

      // Closing secondary window via closeWindow destroys it on both win32 and darwin.
      wm.closeWindow(w2.webContentsId);
      assert.equal(created[1].state.closeCount, 1);
      assert.equal(created[1].state.destroyed, true);
      assert.equal(wm.all().length, 1);

      // Closing the last remaining window via closeWindow hides it instead of destroying it.
      wm.closeWindow(w1.webContentsId);
      assert.equal(created[0].state.hideCount, 1);
      assert.equal(created[0].state.destroyed, false);
      assert.equal(wm.all().length, 1);

      // OS close event on the last remaining window also prevents destruction and hides it.
      const lastClose = created[0].triggerClose();
      assert.equal(lastClose.prevented, true);
      assert.equal(created[0].state.destroyed, false);
      assert.equal(created[0].state.hideCount, 2);
    });
  }

  it("blocks cross-origin navigation in will-navigate and will-frame-navigate, allows subframe about:blank, and opens safe external URLs", async () => {
    const openedExternally: string[] = [];
    let fake!: FakeBrowserWindow;
    const wm = new WindowManager({
      uiUrl: "http://127.0.0.1:8000/",
      installRoot: "/repo",
      preloadPath: "/repo/desktop/dist/preload.cjs",
      isQuitting: () => false,
      onExitWindowReset: () => undefined,
      platform: "win32",
      createBrowserWindow: () => {
        fake = createFakeBrowserWindow(10);
        return fake.win;
      },
      openExternal: async (url) => {
        openedExternally.push(url);
      },
      attachContextMenu: () => undefined,
    });

    await wm.openWindow();

    // Same-origin navigation allowed in both main frame and subframe.
    assert.equal(fake.wc.emitNavigation("http://127.0.0.1:8000/workspace?workspaceId=a").prevented, false);
    assert.equal(fake.wc.emitFrameNavigation("http://127.0.0.1:8000/frame", false).prevented, false);

    // Benign iframe bootstrap `about:blank` allowed in subframe, blocked in main frame.
    assert.equal(fake.wc.emitFrameNavigation("about:blank", false).prevented, false);
    assert.equal(fake.wc.emitFrameNavigation("about:blank", true).prevented, true);

    // External HTTPS links are prevented in-app and delegated to openExternal.
    assert.equal(fake.wc.emitNavigation("https://example.com/docs").prevented, true);
    assert.equal(fake.wc.emitFrameNavigation("https://example.com/sub-link", false).prevented, true);

    // Unsafe schemes are prevented and NEVER passed to openExternal.
    assert.equal(fake.wc.emitNavigation("file:///C:/Windows/win.ini").prevented, true);
    assert.equal(fake.wc.emitFrameNavigation("javascript:alert(1)", false).prevented, true);

    assert.deepEqual(openedExternally, [
      "https://example.com/docs",
      "https://example.com/sub-link",
    ]);
  });

  it("deduplicates concurrent openWindow(workspaceId) calls before loadURL and before did-finish-load", async () => {
    let nextId = 100;
    const created: FakeBrowserWindow[] = [];
    const wm = new WindowManager({
      uiUrl: "http://127.0.0.1:8000/",
      installRoot: "/repo",
      preloadPath: "/repo/desktop/dist/preload.cjs",
      isQuitting: () => false,
      onExitWindowReset: () => undefined,
      platform: "win32",
      createBrowserWindow: () => {
        const fake = createFakeBrowserWindow(nextId++, {
          deferLoad: true,
          workspaceIds: () => ["ws-shared"],
        });
        created.push(fake);
        return fake.win;
      },
      openExternal: async () => undefined,
      attachContextMenu: () => undefined,
    });

    // Concurrent calls while loadURL is still in flight.
    const p1 = wm.openWindow("ws-shared");
    const p2 = wm.openWindow("ws-shared");
    assert.equal(created.length, 1);
    created[0].resolveLoad();
    const [m1, m2] = await Promise.all([p1, p2]);
    assert.equal(m1.id, m2.id);
    assert.equal(created.length, 1);

    // Third call after loadURL resolved, still BEFORE did-finish-load (`ready === false`).
    assert.equal(m1.ready, false);
    const m3 = await wm.openWindow("ws-shared");
    assert.equal(m3.id, m1.id);
    assert.equal(created.length, 1);

    // Fourth call after did-finish-load (`ready === true`) focuses the same window and sends workspace-requested.
    created[0].finishLoad();
    assert.equal(m1.ready, true);
    const m4 = await wm.openWindow("ws-shared");
    assert.equal(m4.id, m1.id);
    assert.equal(created.length, 1);
    assert.ok(created[0].wc.sent.some((msg) => msg.channel === "talyx:workspace-requested" && msg.payload === "ws-shared"));
  });
});

describe("capturePanelFromWindow concurrency serialization", () => {
  it("serializes overlapping hidden-window captures so opacity and focusable are never corrupted", async () => {
    const tmp = makeTempDir("capture-serial-");
    try {
      let visible = false;
      let minimized = true;
      let opacity = 1;
      let focusable = true;
      let inCapture = 0;
      let maxConcurrent = 0;
      const observedInitialStates: Array<{ opacity: number; focusable: boolean }> = [];
      let captureCallIndex = 0;

      const fakeWin = {
        isDestroyed: () => false,
        isVisible: () => visible,
        isMinimized: () => minimized,
        getOpacity: () => opacity,
        isFocusable: () => focusable,
        setOpacity: (value: number) => {
          opacity = value;
        },
        setFocusable: (value: boolean) => {
          focusable = value;
        },
        showInactive: () => {
          visible = true;
        },
        restore: () => {
          minimized = false;
        },
        minimize: () => {
          minimized = true;
        },
        hide: () => {
          visible = false;
        },
        webContents: {
          executeJavaScript: async (script: string) => {
            if (script.includes("requestAnimationFrame")) {
              return true;
            }
            return [1000, 600, 10, 20, 410, 320];
          },
          capturePage: async () => {
            captureCallIndex += 1;
            const callNo = captureCallIndex;
            inCapture += 1;
            maxConcurrent = Math.max(maxConcurrent, inCapture);
            await new Promise((resolve) => setTimeout(resolve, callNo === 1 ? 40 : 10));
            inCapture -= 1;
            if (callNo === 1) {
              // First call fails mid-capture; second call must still run cleanly after restore.
              throw new PanelNotCapturableError("transient first failure");
            }
            return {
              isEmpty: () => false,
              getSize: () => ({ width: 1000, height: 600 }),
              crop: () => ({ toPNG: () => Buffer.from("png-ok") }),
            };
          },
        },
      } as unknown as BrowserWindow;

      const origGetOpacity = fakeWin.getOpacity.bind(fakeWin);
      fakeWin.getOpacity = () => {
        const val = origGetOpacity();
        observedInitialStates.push({ opacity: val, focusable: fakeWin.isFocusable() });
        return val;
      };

      const first = capturePanelFromWindow(fakeWin, "ws-1", "panel-a", tmp);
      const second = capturePanelFromWindow(fakeWin, "ws-1", "panel-b", tmp);

      await assert.rejects(first, PanelNotCapturableError);
      const saved = await second;
      assert.equal(saved.bytes, 6);
      assert.equal(maxConcurrent, 1, "overlapping captures must never execute concurrently on the same window");
      // Both captures must snapshot the restored original surface (opacity=1, focusable=true), never opacity=0.
      assert.deepEqual(observedInitialStates, [
        { opacity: 1, focusable: true },
        { opacity: 1, focusable: true },
      ]);
      // Final window state must be fully restored.
      assert.equal(opacity, 1);
      assert.equal(focusable, true);
      assert.equal(visible, false);
      assert.equal(minimized, true);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});

describe("DesktopEffectsController login-item migration ordering", () => {
  it("applies setLoginItemSettings before removing legacy Windows Run entry and preserves legacy entry on failure", async () => {
    const events: string[] = [];
    let shouldFailSet = true;
    let currentOpenAtLogin = false;

    const fakeBridge = {
      call: async (cap: string) => {
        if (cap === "platform.settings.read") {
          return {
            values: {
              language: { value: "en" },
              themePreset: { value: "dark" },
              themeBackground: { value: null },
              layoutScale: { value: 100 },
              launchOnLogin: { value: true },
              keepAwakeWhileWatching: { value: false },
            },
          };
        }
        return [];
      },
      subscribe: async () => () => undefined,
    } as unknown as HostBridge;

    const controller = new DesktopEffectsController({
      bridge: fakeBridge,
      installRoot: findRepoRoot(),
      dataRoot: "C:\\Data\\TALYX",
      packaged: true,
      mainScriptPath: "C:\\App\\desktop\\dist\\main.cjs",
      onSettingsUpdated: () => undefined,
      platform: "win32",
      execPath: "C:\\App\\electron\\TALYX.exe",
      themeApi: { themeSource: "dark" },
      powerSaveApi: {
        start: () => 1,
        stop: () => undefined,
        isStarted: () => false,
      },
      loginItemApi: {
        getLoginItemSettings: () =>
          ({ openAtLogin: currentOpenAtLogin }) as Electron.LoginItemSettings,
        setLoginItemSettings: (settings) => {
          events.push(`set:${String(settings.openAtLogin)}`);
          if (shouldFailSet) {
            throw new Error("registry access denied");
          }
          currentOpenAtLogin = Boolean(settings.openAtLogin);
        },
      },
      cleanupLegacyLogin: () => {
        events.push("cleanup-legacy");
        return true;
      },
    });

    // First sync fails in setLoginItemSettings -> legacy entry must NOT be deleted.
    await controller.readInitialSettings();
    assert.deepEqual(events, ["set:true"]);

    // Second sync succeeds -> setLoginItemSettings executes strictly BEFORE cleanupLegacyLogin.
    shouldFailSet = false;
    events.length = 0;
    await controller.readInitialSettings();
    assert.deepEqual(events, ["set:true", "cleanup-legacy"]);

    // Third sync with already-migrated & enabled state -> neither set nor cleanup runs again.
    events.length = 0;
    await controller.readInitialSettings();
    assert.deepEqual(events, []);
  });
});

describe("Windows frameless BrowserWindow drag hit-testing (real Electron)", () => {
  it("treats parent drag-proxy over an iframe as HTCAPTION while keeping cutouts, resize edge, and dialog overlays clickable", async (t) => {
    if (process.platform !== "win32") {
      t.skip("Win32 WM_NCHITTEST probe only runs on Windows");
      return;
    }
    const repoRoot = findRepoRoot();
    const electronExe = path.join(repoRoot, "desktop", "node_modules", "electron", "dist", "electron.exe");
    const pythonExe = path.join(repoRoot, ".venv", "Scripts", "python.exe");
    if (!fs.existsSync(electronExe) || !fs.existsSync(pythonExe)) {
      t.skip("Local Electron binary or repo Python runtime not installed (e.g. ELECTRON_SKIP_BINARY_DOWNLOAD=1)");
      return;
    }

    const tmp = makeTempDir("electron-drag-hit-");
    const scriptPath = path.join(tmp, "probe.cjs");
    const outPath = path.join(tmp, "result.json");
    const probeScript = `
const fs = require("node:fs");
const http = require("node:http");
const { execFile } = require("node:child_process");
const { app, BrowserWindow } = require("electron");

const PYTHON = ${JSON.stringify(pythonExe)};
const OUT = ${JSON.stringify(outPath)};

function probeRel(hwndNum, relPoints, useClientRect) {
  const py = [
    "import ctypes, ctypes.wintypes as wt, json, sys",
    "user32 = ctypes.windll.user32",
    "WM_NCHITTEST = 0x0084",
    "hwnd = int(sys.argv[1])",
    "pts = json.loads(sys.argv[2])",
    "use_client = sys.argv[3] == '1'",
    "dpi = user32.GetDpiForWindow(hwnd) or 96",
    "scale = dpi / 96.0",
    "if use_client:",
    "    cr = wt.RECT()",
    "    user32.GetClientRect(hwnd, ctypes.byref(cr))",
    "    pt = wt.POINT(0, 0)",
    "    user32.ClientToScreen(hwnd, ctypes.byref(pt))",
    "    left, top, width = pt.x, pt.y, cr.right - cr.left",
    "else:",
    "    wr = wt.RECT()",
    "    user32.GetWindowRect(hwnd, ctypes.byref(wr))",
    "    left, top, width = wr.left, wr.top, wr.right - wr.left",
    "out = {}",
    "for label, x_spec, y_dip in pts:",
    "    if x_spec == 'mid':",
    "        sx = left + width // 2",
    "    elif x_spec < 0:",
    "        sx = left + width + round(x_spec * scale)",
    "    else:",
    "        sx = left + round(x_spec * scale)",
    "    sy = top + round(y_dip * scale)",
    "    lparam = ((sy & 0xFFFF) << 16) | (sx & 0xFFFF)",
    "    out[label] = int(user32.SendMessageW(hwnd, WM_NCHITTEST, 0, lparam))",
    "print(json.dumps(out))",
  ].join("\\n");
  return new Promise((resolve, reject) => {
    execFile(PYTHON, ["-c", py, String(hwndNum), JSON.stringify(relPoints), useClientRect ? "1" : "0"], { encoding: "utf8", timeout: 10000 }, (err, stdout, stderr) => {
      if (err) reject(new Error(err.message + "\\n" + stderr));
      else resolve(JSON.parse(stdout));
    });
  });
}

function hwndNumber(win) {
  const buf = win.getNativeWindowHandle();
  return buf.length === 8 ? Number(buf.readBigUInt64LE(0)) : buf.readUInt32LE(0);
}

app.on("window-all-closed", () => {});
app.whenReady().then(async () => {
  const srv = http.createServer((req, res) => {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    if (req.url === "/inner") {
      res.end('<!doctype html><style>html,body{margin:0;height:100%;background:#111}header{height:48px;display:flex;justify-content:space-between}button{width:140px;height:48px}</style><header><button id="tab">Tab</button><button id="close">X</button></header>');
    } else if (req.url === "/iframe-proxy") {
      res.end('<!doctype html><style>html,body{margin:0;height:100%}iframe{width:100%;height:100%;border:0;display:block}.bar{position:fixed;top:0;left:0;right:0;height:48px;z-index:40;pointer-events:none;-webkit-app-region:drag}.cut{position:fixed;z-index:41;pointer-events:none;-webkit-app-region:no-drag}</style><div class="bar"></div><div class="cut" style="top:0;left:0;right:0;height:4px"></div><div class="cut" style="top:0;left:0;width:140px;height:48px"></div><div class="cut" style="top:0;right:0;width:140px;height:48px"></div><iframe src="/inner"></iframe>');
    } else if (req.url === "/iframe-proxy-max") {
      res.end('<!doctype html><style>html,body{margin:0;height:100%}iframe{width:100%;height:100%;border:0;display:block}.bar{position:fixed;top:0;left:0;right:0;height:48px;z-index:40;pointer-events:none;-webkit-app-region:drag}.cut{position:fixed;z-index:41;pointer-events:none;-webkit-app-region:no-drag}</style><div class="bar"></div><div class="cut" style="top:0;left:0;width:140px;height:48px"></div><div class="cut" style="top:0;right:0;width:140px;height:48px"></div><iframe src="/inner"></iframe>');
    } else if (req.url === "/dialog-overlay") {
      res.end('<!doctype html><style>html,body{margin:0;height:100%}header{position:sticky;top:0;z-index:40;height:48px;-webkit-app-region:drag}.overlay{position:fixed;inset:0;z-index:50;-webkit-app-region:no-drag}</style><header></header><div class="overlay"></div>');
    }
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const base = "http://127.0.0.1:" + srv.address().port;
  const result = {};
  try {
    const win1 = new BrowserWindow({ width: 1000, height: 700, x: 100, y: 100, frame: false, show: true, webPreferences: { sandbox: true, contextIsolation: true } });
    await win1.loadURL(base + "/iframe-proxy");
    await new Promise((r) => setTimeout(r, 400));
    result.unmaximized = await probeRel(hwndNumber(win1), [
      ["topResize", "mid", 2],
      ["emptyDrag", "mid", 24],
      ["leftCutout", 70, 24],
      ["rightCutout", -70, 24],
      ["body", "mid", 200],
    ], false);
    win1.destroy();

    const win2 = new BrowserWindow({ width: 1000, height: 700, x: 100, y: 100, frame: false, show: true, webPreferences: { sandbox: true, contextIsolation: true } });
    await win2.loadURL(base + "/iframe-proxy-max");
    win2.maximize();
    await new Promise((r) => setTimeout(r, 400));
    result.maximized = await probeRel(hwndNumber(win2), [
      ["topEdgeDrag", "mid", 0],
      ["midDrag", "mid", 24],
      ["closeCorner", -2, 0],
    ], true);
    win2.destroy();

    const win3 = new BrowserWindow({ width: 1000, height: 700, x: 100, y: 100, frame: false, show: true, webPreferences: { sandbox: true, contextIsolation: true } });
    await win3.loadURL(base + "/dialog-overlay");
    await new Promise((r) => setTimeout(r, 400));
    result.dialogOverlay = await probeRel(hwndNumber(win3), [
      ["overTopBar", "mid", 24],
    ], false);
    win3.destroy();
  } catch (err) {
    result.error = err && err.stack ? err.stack : String(err);
  } finally {
    fs.writeFileSync(OUT, JSON.stringify(result), "utf8");
    srv.close();
    app.quit();
  }
});
`;
    fs.writeFileSync(scriptPath, probeScript, "utf8");
    try {
      await new Promise<void>((resolve, reject) => {
        const env = { ...process.env };
        delete env.ELECTRON_RUN_AS_NODE;
        const child = spawn(electronExe, [scriptPath], { cwd: tmp, env, stdio: "ignore" });
        const timer = setTimeout(() => {
          child.kill("SIGKILL");
          reject(new Error("Electron WM_NCHITTEST probe timed out"));
        }, 30_000);
        child.once("error", (err) => {
          clearTimeout(timer);
          reject(err);
        });
        child.once("exit", (code) => {
          clearTimeout(timer);
          if (code !== 0) reject(new Error(`Electron probe exited with code ${code}`));
          else resolve();
        });
      });

      const result = JSON.parse(fs.readFileSync(outPath, "utf8")) as {
        error?: string;
        unmaximized: Record<string, number>;
        maximized: Record<string, number>;
        dialogOverlay: Record<string, number>;
      };
      assert.equal(result.error, undefined, result.error);
      // Win32 WM_NCHITTEST constants: HTCLIENT=1, HTCAPTION=2, HTTOP=12.
      assert.equal(result.unmaximized.topResize, 12);
      assert.equal(result.unmaximized.emptyDrag, 2);
      assert.equal(result.unmaximized.leftCutout, 1);
      assert.equal(result.unmaximized.rightCutout, 1);
      assert.equal(result.unmaximized.body, 1);
      assert.equal(result.maximized.topEdgeDrag, 2);
      assert.equal(result.maximized.midDrag, 2);
      assert.equal(result.maximized.closeCorner, 1);
      assert.equal(result.dialogOverlay.overTopBar, 1);
    } finally {
      fs.rmSync(tmp, { recursive: true, force: true });
    }
  });
});
