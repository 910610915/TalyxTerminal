import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium, type Browser, type BrowserContext } from "playwright";
import { createServer, type ViteDevServer } from "vite";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { ContractError, type ModuleContext } from "@talyx/sdk";
import {
  attachOptionalPackageInstall,
  formatDiskBytes,
  indexOptionalPackages,
  isOptionalPackageId,
  optionalPackageStageLabel,
  parseOptionalPackageMissing,
  startOptionalPackageInstall,
} from "./optionalPackages";
import type { TaskProgress } from "./shared/tasks";

const repoRoot = fileURLToPath(new URL("../../../", import.meta.url));
const webRoot = join(repoRoot, "web");
const quantFs = `/@fs/${repoRoot.replace(/\\/g, "/")}modules/quant/frontend`;

describe("Quant optional ML packages frontend helpers", () => {
  it("parses ContractError optional_package_missing payloads cleanly", () => {
    const err = new ContractError({
      code: "optional_package_missing",
      message: "XGBoost is not installed.",
      execution: "not_started",
      effects: "none",
      details: {
        package: "xgboost",
        displayName: "XGBoost",
        estimatedDownloadMb: 46.7,
        builtInAlternatives: ["lightgbm", "linear", "ridge", "lasso"],
        settingsSection: "quant.optional_packages",
      },
    });
    const parsed = parseOptionalPackageMissing(err);
    expect(parsed).toEqual({
      package: "xgboost",
      displayName: "XGBoost",
      estimatedDownloadMb: 46.7,
      builtInAlternatives: ["lightgbm", "linear", "ridge", "lasso"],
      settingsSection: "quant.optional_packages",
      message: "XGBoost is not installed.",
    });

    const other = new ContractError({
      code: "invalid_input",
      message: "Bad field",
      execution: "not_started",
      effects: "none",
    });
    expect(parseOptionalPackageMissing(other)).toBeNull();
  });

  it("indexes status results and formats disk sizes and stage labels cleanly", () => {
    expect(isOptionalPackageId("xgboost")).toBe(true);
    expect(isOptionalPackageId("catboost")).toBe(true);
    expect(isOptionalPackageId("lightgbm")).toBe(false);

    const indexed = indexOptionalPackages({
      platform: "win_amd64",
      pythonVersion: "3.13",
      packages: [
        {
          id: "xgboost",
          displayName: "XGBoost",
          version: "3.4.1",
          status: "not_installed",
          source: "missing",
          canUninstall: false,
          estimatedDownloadMb: 46.7,
        },
        {
          id: "catboost",
          displayName: "CatBoost",
          version: "1.2.10",
          status: "installed",
          source: "ml_extras",
          canUninstall: true,
          estimatedDownloadMb: 95.6,
          installedBytes: 150 * 1024 * 1024,
        },
      ],
    });
    expect(indexed.xgboost?.status).toBe("not_installed");
    expect(indexed.catboost?.installedBytes).toBe(150 * 1024 * 1024);

    expect(formatDiskBytes(150 * 1024 * 1024)).toBe("150 MB");
    expect(formatDiskBytes(12.34 * 1024 * 1024)).toBe("12.3 MB");
    expect(formatDiskBytes(48 * 1024)).toBe("48 KB");
    expect(optionalPackageStageLabel("downloading")).toBe("Downloading package…");
    expect(optionalPackageStageLabel("verifying")).toBe("Verifying import…");
    expect(optionalPackageStageLabel("finalizing")).toBe("Finalizing installation…");
    expect(optionalPackageStageLabel("initializing")).toBe("Installing…");
  });

  it("polls startOptionalPackageInstall through progress stages to completion", async () => {
    const responses = [
      { state: "running", progress: { stage: "downloading", progress: 0.15, message: "Downloading" } },
      { state: "running", progress: { stage: "verifying", progress: 0.8, message: "Verifying" } },
      {
        state: "completed",
        progress: { stage: "completed", progress: 1.0 },
        result: {
          id: "xgboost",
          displayName: "XGBoost",
          version: "3.4.1",
          status: "installed",
          source: "ml_extras",
          canUninstall: true,
          estimatedDownloadMb: 46.7,
          installedBytes: 50_000_000,
        },
      },
    ];
    let pollIdx = 0;
    const call = vi.fn(async (action: string, args: Record<string, unknown>) => {
      if (action === "quant.optional_packages.install") {
        expect(args).toEqual({ package: "xgboost" });
        return { taskId: "task-xgb-1" };
      }
      if (action === "platform.tasks.get") {
        expect(args).toEqual({ taskId: "task-xgb-1" });
        return responses[Math.min(pollIdx++, responses.length - 1)];
      }
      throw new Error(`Unexpected action ${action}`);
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;
    const progressEvents: TaskProgress[] = [];

    const handle = await startOptionalPackageInstall(ctx, "xgboost", {
      pollMs: 1,
      onProgress: p => progressEvents.push(p),
    });
    expect(handle.taskId).toBe("task-xgb-1");
    const item = await handle.done;
    expect(item.id).toBe("xgboost");
    expect(item.status).toBe("installed");
    expect(progressEvents.map(p => [p.stage, p.pct])).toEqual([
      ["downloading", 0.15],
      ["verifying", 0.8],
      ["completed", 1],
    ]);
  });

  it("cancels an in-flight install via handle.cancel() and rejects with AbortError", async () => {
    let cancelled = false;
    const call = vi.fn(async (action: string, args: Record<string, unknown>) => {
      if (action === "quant.optional_packages.install") return { taskId: "task-cancel-1" };
      if (action === "platform.tasks.cancel") {
        expect(args).toEqual({ taskId: "task-cancel-1" });
        cancelled = true;
        return {};
      }
      if (action === "platform.tasks.get") {
        return cancelled
          ? { state: "cancelled" }
          : { state: "running", progress: { stage: "downloading", progress: 0.2 } };
      }
      throw new Error(`Unexpected action ${action}`);
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;

    const handle = await startOptionalPackageInstall(ctx, "catboost", { pollMs: 5 });
    await handle.cancel();
    await expect(handle.done).rejects.toMatchObject({ name: "AbortError" });
    expect(call).toHaveBeenCalledWith("platform.tasks.cancel", { taskId: "task-cancel-1" }, undefined);
  });

  it("surfaces ContractError and plain failures from tasks.get", async () => {
    const call = vi.fn(async (action: string) => {
      if (action === "quant.optional_packages.install") return { taskId: "task-err-1" };
      if (action === "platform.tasks.get") {
        return {
          state: "failed",
          error: {
            code: "unavailable",
            message: "Hash mismatch",
            execution: "failed",
            effects: "none",
          },
        };
      }
      throw new Error(`Unexpected action ${action}`);
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;

    const handle = await startOptionalPackageInstall(ctx, "xgboost", { pollMs: 1 });
    await expect(handle.done).rejects.toBeInstanceOf(ContractError);
    await expect(handle.done).rejects.toMatchObject({ code: "unavailable", message: "Hash mismatch" });

    // Non-structured terminal failure
    const plainCtx = {
      actions: {
        call: vi.fn(async (action: string) => {
          if (action === "platform.tasks.get") return { state: "failed", error: { message: "network down" } };
          return {};
        }),
      },
    } as unknown as ModuleContext;
    const attached = attachOptionalPackageInstall(plainCtx, "task-err-2", { pollMs: 1 });
    await expect(attached.done).rejects.toThrow("network down");
  });

  it("detaches cleanly on unmount (shouldStopPolling) without cancelling backend task", async () => {
    let stop = false;
    let polls = 0;
    const call = vi.fn(async (action: string) => {
      if (action === "quant.optional_packages.install") return { taskId: "task-detach-1" };
      if (action === "platform.tasks.get") {
        polls += 1;
        if (polls >= 2) stop = true;
        return { state: "running", progress: { stage: "downloading", progress: 0.3 } };
      }
      throw new Error(`Unexpected action ${action}`);
    });
    const ctx = { actions: { call } } as unknown as ModuleContext;

    const handle = await startOptionalPackageInstall(ctx, "xgboost", {
      pollMs: 2,
      shouldStopPolling: () => stop,
    });
    await expect(handle.done).rejects.toMatchObject({ name: "AbortError" });
    expect(call).not.toHaveBeenCalledWith("platform.tasks.cancel", expect.anything());
  });
});

describe("OptionalPackageInstallDialog & OptionalPackagesSettings real DOM transitions", () => {
  let server: ViteDevServer;
  let browser: Browser;
  let context: BrowserContext;
  let origin: string;
  let cacheDir: string;

  const dialogFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { OptionalPackageInstallDialog } from "${quantFs}/signal/OptionalPackageInstallDialog.tsx";

    window.__state = {
      installCalls: [],
      cancelCalls: [],
      closedCount: 0,
      installedItems: [],
      pageErrors: [],
      mode: "cancel_no_progress",
      taskState: "running",
      attempt: 0,
    };
    window.addEventListener("unhandledrejection", ev => {
      window.__state.pageErrors.push("unhandledrejection:" + String(ev.reason));
    });

    let pendingTaskResolve = null;
    window.__releasePoll = next => {
      if (pendingTaskResolve) {
        const fn = pendingTaskResolve;
        pendingTaskResolve = null;
        fn(next);
      }
    };

    const fakeCtx = {
      events: { subscribe: async () => ({ close: async () => undefined }) },
      actions: {
        async call(action, args) {
          if (action === "quant.optional_packages.install") {
            window.__state.attempt += 1;
            window.__state.installCalls.push({ action, args });
            return { taskId: "task-dlg-" + window.__state.attempt };
          }
          if (action === "platform.tasks.cancel") {
            window.__state.cancelCalls.push(args);
            window.__state.taskState = "cancelled";
            window.__releasePoll({ state: "cancelled" });
            return {};
          }
          if (action === "platform.tasks.get") {
            if (window.__state.mode === "cancel_no_progress") {
              if (window.__state.taskState === "cancelled") return { state: "cancelled" };
              // Hold the poll open without emitting any progress so we prove Cancel enables immediately!
              return await new Promise(resolve => { pendingTaskResolve = resolve; });
            }
            if (window.__state.mode === "retry_then_succeed") {
              if (window.__state.attempt === 1) {
                return { state: "failed", error: { code: "unavailable", message: "Download failed once" } };
              }
              return {
                state: "completed",
                result: {
                  id: "xgboost", displayName: "XGBoost", version: "3.4.1",
                  status: "installed", source: "ml_extras", canUninstall: true, estimatedDownloadMb: 46.7,
                },
              };
            }
            if (window.__state.mode === "attach_existing") {
              return await new Promise(resolve => { pendingTaskResolve = resolve; });
            }
            return { state: "running" };
          }
          return {};
        },
      },
    };

    function Harness() {
      const [target, setTarget] = useState({
        id: "xgboost",
        displayName: "XGBoost",
        version: "3.4.1",
        estimatedDownloadMb: 46.7,
        autoResume: true,
      });
      window.__setScenario = (mode, nextTarget) => {
        window.__state.mode = mode;
        window.__state.taskState = "running";
        window.__state.attempt = 0;
        pendingTaskResolve = null;
        setTarget(nextTarget);
      };
      return React.createElement(
        TxRoot,
        null,
        React.createElement(
          TxTooltipProvider,
          null,
          React.createElement(
            TxToastProvider,
            null,
            React.createElement(OptionalPackageInstallDialog, {
              ctx: fakeCtx,
              target,
              onClose: () => { window.__state.closedCount += 1; setTarget(null); },
              onInstalled: item => { window.__state.installedItems.push(item); setTarget(null); },
            }),
          ),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  const settingsFixture = `<div id="root"></div><script type="module">
    import React, { useState } from "react";
    import { createRoot } from "react-dom/client";
    import { TxRoot, TxToastProvider, TxTooltipProvider } from "@talyx/sdk";
    import { OptionalPackagesSettings } from "${quantFs}/OptionalPackagesSettings.tsx";

    window.__settings = {
      installCalls: [],
      cancelCalls: [],
      uninstallCalls: [],
      unhandled: [],
      packages: [
        {
          id: "xgboost",
          displayName: "XGBoost",
          version: "3.4.1",
          status: "not_installed",
          source: "missing",
          canUninstall: false,
          estimatedDownloadMb: 46.7,
          installedBytes: null,
          taskId: null,
          progress: null,
          error: null,
        },
        {
          id: "catboost",
          displayName: "CatBoost",
          version: "1.2.10",
          status: "user_overlay",
          source: "user_overlay",
          canUninstall: true,
          estimatedDownloadMb: 95.6,
          installedBytes: 120 * 1024 * 1024,
          taskId: null,
          progress: null,
          error: null,
        },
      ],
    };
    window.addEventListener("unhandledrejection", ev => {
      window.__settings.unhandled.push(String(ev.reason));
    });

    let resolveInstallRpc = null;
    let resolvePoll = null;
    let queuedPollRes = null;
    let pollMode = "immediate_progress";
    window.__resolveInstallRpc = taskId => {
      if (resolveInstallRpc) {
        const fn = resolveInstallRpc;
        resolveInstallRpc = null;
        fn({ taskId });
      }
    };
    window.__resolvePoll = res => {
      if (resolvePoll) {
        const fn = resolvePoll;
        resolvePoll = null;
        fn(res);
      } else {
        queuedPollRes = res;
      }
    };
    window.__setPollMode = m => { pollMode = m; queuedPollRes = null; };

    const fakeCtx = {
      events: { subscribe: async () => ({ close: async () => undefined }) },
      actions: {
        async call(action, args) {
          if (action === "quant.optional_packages.status") {
            return {
              platform: "win_amd64",
              pythonVersion: "3.13",
              builtInAlternatives: ["lightgbm", "linear", "ridge", "lasso"],
              packages: window.__settings.packages.map(p => ({ ...p })),
            };
          }
          if (action === "quant.optional_packages.install") {
            window.__settings.installCalls.push(args);
            return await new Promise(resolve => { resolveInstallRpc = resolve; });
          }
          if (action === "quant.optional_packages.uninstall") {
            window.__settings.uninstallCalls.push(args);
            window.__settings.packages = window.__settings.packages.map(p =>
              p.id === args.package
                ? { ...p, canUninstall: false, installedBytes: null }
                : p,
            );
            return window.__settings.packages.find(p => p.id === args.package);
          }
          if (action === "platform.tasks.cancel") {
            window.__settings.cancelCalls.push(args);
            return {};
          }
          if (action === "platform.tasks.get") {
            if (pollMode === "immediate_progress") {
              pollMode = "hold";
              return { state: "running", progress: { stage: "verifying", progress: 0.8 } };
            }
            if (queuedPollRes !== null) {
              const next = queuedPollRes;
              queuedPollRes = null;
              return next;
            }
            return await new Promise(resolve => { resolvePoll = resolve; });
          }
          return {};
        },
      },
    };

    function Harness() {
      const [mounted, setMounted] = useState(true);
      const [key, setKey] = useState(0);
      window.__unmountSettings = () => setMounted(false);
      window.__remountSettings = nextPkgs => {
        if (nextPkgs) window.__settings.packages = nextPkgs;
        setKey(k => k + 1);
        setMounted(true);
      };
      return React.createElement(
        TxRoot,
        null,
        React.createElement(
          TxTooltipProvider,
          null,
          React.createElement(
            TxToastProvider,
            null,
            mounted ? React.createElement(OptionalPackagesSettings, { key, ctx: fakeCtx }) : React.createElement("div", null, "Unmounted"),
          ),
        ),
      );
    }

    createRoot(document.getElementById("root")).render(React.createElement(Harness));
  </script>`;

  beforeAll(async () => {
    cacheDir = mkdtempSync(join(tmpdir(), "vite-quant-optpkg-"));
    server = await createServer({
      root: webRoot,
      configFile: join(webRoot, "vite.config.ts"),
      logLevel: "silent",
      optimizeDeps: { entries: [] },
      cacheDir,
      plugins: [{
        name: "quant-optpkg-fixtures",
        configureServer(dev) {
          const routes: Record<string, string> = {
            "/__opt_dialog__": dialogFixture,
            "/__opt_settings__": settingsFixture,
          };
          for (const [path, html] of Object.entries(routes)) {
            dev.middlewares.use(path, async (req, res) => {
              res.setHeader("Content-Type", "text/html");
              res.end(await dev.transformIndexHtml(req.originalUrl!, html));
            });
          }
        },
      }],
      server: { host: "127.0.0.1", port: 0, fs: { allow: [repoRoot] } },
    });
    await server.listen();
    const addr = server.httpServer!.address();
    if (!addr || typeof addr === "string") throw new Error("Expected TCP server address");
    origin = `http://127.0.0.1:${addr.port}`;
    browser = await chromium.launch({ headless: true });
    context = await browser.newContext();
  }, 60_000);

  afterAll(async () => {
    await context?.close();
    await browser?.close();
    await server?.close();
    try {
      rmSync(cacheDir, { recursive: true, force: true, maxRetries: 10, retryDelay: 100 });
    } catch {
      // Windows Vite/esbuild may briefly retain a handle inside the temp cache directory.
    }
  }, 60_000);

  it("enables OptionalPackageInstallDialog Cancel immediately without waiting for onProgress, supports retry, and attaches to existing tasks", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(err.message));

    await page.goto(`${origin}/__opt_dialog__`);
    await page.getByRole("button", { name: "Install & run" }).waitFor({ timeout: 15_000 });

    // 1. HIGH-4: click Install & run -> Cancel must become enabled immediately even before any onProgress arrives.
    await page.getByRole("button", { name: "Install & run" }).click();
    const cancelBtn = page.getByRole("button", { name: "Cancel" });
    await cancelBtn.waitFor({ timeout: 5_000 });
    await page.waitForFunction(() => {
      const btn = Array.from(document.querySelectorAll("button")).find(b => b.textContent?.trim() === "Cancel");
      return Boolean(btn && !btn.disabled);
    });
    expect(await cancelBtn.isDisabled()).toBe(false);

    // Click Cancel -> calls platform.tasks.cancel and closes dialog.
    await cancelBtn.click();
    await page.waitForFunction(() => (window as unknown as { __state: { closedCount: number } }).__state.closedCount === 1);
    const stAfterCancel = await page.evaluate(() => (window as unknown as { __state: { cancelCalls: unknown[]; installCalls: unknown[] } }).__state);
    expect(stAfterCancel.installCalls).toHaveLength(1);
    expect(stAfterCancel.cancelCalls).toEqual([{ taskId: "task-dlg-1" }]);

    // 2. Error -> Retry -> success
    await page.evaluate(() => (window as unknown as { __setScenario(m: string, t: unknown): void }).__setScenario("retry_then_succeed", {
      id: "xgboost",
      displayName: "XGBoost",
      version: "3.4.1",
      estimatedDownloadMb: 46.7,
      autoResume: true,
    }));
    await page.getByRole("button", { name: "Install & run" }).click();
    await page.getByRole("alert").filter({ hasText: "Download failed once" }).waitFor({ timeout: 5_000 });
    await page.getByRole("button", { name: "Retry" }).click();
    await page.waitForFunction(() => (window as unknown as { __state: { installedItems: unknown[] } }).__state.installedItems.length === 1);

    // 3. MEDIUM-8: opening with alreadyInstalling + existingTaskId skips confirmation and does NOT launch a second install RPC.
    const installCountBefore = await page.evaluate(() => (window as unknown as { __state: { installCalls: unknown[] } }).__state.installCalls.length);
    await page.evaluate(() => (window as unknown as { __setScenario(m: string, t: unknown): void }).__setScenario("attach_existing", {
      id: "xgboost",
      displayName: "XGBoost",
      version: "3.4.1",
      estimatedDownloadMb: 46.7,
      autoResume: true,
      alreadyInstalling: true,
      existingTaskId: "task-existing-77",
      initialProgress: { stage: "downloading", pct: 0.4 },
    }));
    await page.getByText("Downloading package…").waitFor({ timeout: 5_000 });
    expect(await page.getByRole("button", { name: "Install & run" }).count()).toBe(0);
    expect(await page.getByRole("button", { name: "Cancel" }).isDisabled()).toBe(false);
    const installCountAfter = await page.evaluate(() => (window as unknown as { __state: { installCalls: unknown[] } }).__state.installCalls.length);
    expect(installCountAfter).toBe(installCountBefore);

    await page.evaluate(() => (window as unknown as { __releasePoll(v: unknown): void }).__releasePoll({
      state: "completed",
      result: {
        id: "xgboost", displayName: "XGBoost", version: "3.4.1",
        status: "installed", source: "ml_extras", canUninstall: true, estimatedDownloadMb: 46.7,
      },
    }));
    await page.waitForFunction(() => (window as unknown as { __state: { installedItems: unknown[] } }).__state.installedItems.length === 2);
    expect(errors).toEqual([]);
    await page.close();
  }, 30_000);

  it("guards OptionalPackagesSettings double-click, preserves initial progress, handles unmount & remote cancel, and reclaims overlay duplicates", async () => {
    const page = await context.newPage();
    const errors: string[] = [];
    page.on("pageerror", err => errors.push(err.message));

    await page.goto(`${origin}/__opt_settings__`);
    await page.getByRole("button", { name: "Install", exact: true }).waitFor({ timeout: 15_000 });

    // 1. MEDIUM-7: user_overlay package with redundant ml-extras copy shows size AND Uninstall button.
    expect(await page.getByText("120 MB cached in optional packages").isVisible()).toBe(true);
    await page.getByRole("button", { name: "Uninstall", exact: true }).click();
    await page.waitForFunction(() => (window as unknown as { __settings: { uninstallCalls: unknown[] } }).__settings.uninstallCalls.length === 1);
    expect(await page.getByRole("button", { name: "Uninstall", exact: true }).count()).toBe(0);
    expect(await page.getByText("Provided by Extra packages (requirements.txt)").isVisible()).toBe(true);

    // 2. HIGH-5: rapid double-click on Install dispatches ONLY ONE install RPC and shows installing state immediately.
    const installBtn = page.getByRole("button", { name: "Install", exact: true });
    await page.evaluate(() => {
      const btn = Array.from(document.querySelectorAll("button")).find(b => b.textContent?.trim() === "Install");
      btn?.click();
      btn?.click();
    });
    expect(await installBtn.count()).toBe(0);
    expect(await page.getByRole("button", { name: "Cancel", exact: true }).isDisabled()).toBe(true);
    const installCalls = await page.evaluate(() => (window as unknown as { __settings: { installCalls: unknown[] } }).__settings.installCalls);
    expect(installCalls).toHaveLength(1);

    // Resolve install RPC -> immediate first poll returns stage="verifying" (0.8) -> preserved in UI (not wiped to null!) and Cancel enables.
    await page.evaluate(() => (window as unknown as { __resolveInstallRpc(id: string): void }).__resolveInstallRpc("task-set-1"));
    await page.getByText("Verifying import…").first().waitFor({ timeout: 5_000 });
    expect(await page.getByRole("button", { name: "Cancel", exact: true }).isDisabled()).toBe(false);

    // 3. HIGH-5: unmount while awaiting startOptionalPackageInstall produces ZERO unhandledrejection errors.
    await page.evaluate(() => (window as unknown as { __resolvePoll(v: unknown): void }).__resolvePoll({ state: "cancelled" }));
    await page.getByRole("button", { name: "Install", exact: true }).waitFor({ timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __setPollMode(m: string): void }).__setPollMode("hold"));
    await page.getByRole("button", { name: "Install", exact: true }).click();
    await page.evaluate(() => (window as unknown as { __unmountSettings(): void }).__unmountSettings());
    await page.getByText("Unmounted").waitFor({ timeout: 5_000 });
    await page.evaluate(() => (window as unknown as { __resolveInstallRpc(id: string): void }).__resolveInstallRpc("task-unmount-2"));
    await page.waitForTimeout(50);

    // 4. HIGH-5: re-entering Settings while an install is running on backend (taskId exposed) enables Cancel and cancels via taskId.
    await page.evaluate(() => (window as unknown as { __remountSettings(pkgs: unknown[]): void }).__remountSettings([
      {
        id: "xgboost",
        displayName: "XGBoost",
        version: "3.4.1",
        status: "installing",
        source: "missing",
        canUninstall: false,
        estimatedDownloadMb: 46.7,
        installedBytes: null,
        taskId: "task-remote-99",
        progress: { stage: "downloading", progress: 0.45 },
        error: null,
      },
    ]));
    const remoteCancel = page.getByRole("button", { name: "Cancel" });
    await remoteCancel.waitFor({ timeout: 5_000 });
    expect(await remoteCancel.isDisabled()).toBe(false);
    await remoteCancel.click();
    await page.waitForFunction(() => (window as unknown as { __settings: { cancelCalls: unknown[] } }).__settings.cancelCalls.length === 1);
    const settingsState = await page.evaluate(() => (window as unknown as { __settings: { cancelCalls: unknown[]; unhandled: string[] } }).__settings);
    expect(settingsState.cancelCalls).toEqual([{ taskId: "task-remote-99" }]);
    expect(settingsState.unhandled).toEqual([]);
    expect(errors).toEqual([]);
    await page.close();
  }, 30_000);
});
