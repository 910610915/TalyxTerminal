/**
 * Reusable real-browser acceptance probe for TALYX (declaration-driven, zero hardcoded module names).
 *
 * Enforces three-part evidence:
 * 1. Expected user action actually executed (no silent skip on missing controls).
 * 2. Expected visible outcome observed (non-zero geometry, non-empty settings panes, zero PanelFailure).
 * 3. Zero unexpected diagnostics (window.__talyxDiagnostics across all frames, pageerror,
 *    console.error, unexpected HTTP >= 400).
 */

import { createRequire } from "node:module";

const require = createRequire(new URL("../../web/package.json", import.meta.url));
const { chromium } = require("playwright");

const opts = JSON.parse(process.argv[2]);
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms));

function attachWatchers(page, context) {
  const pageErrors = [];
  const consoleErrors = [];
  const httpErrors = [];
  page.on("pageerror", err => {
    pageErrors.push(String(err.message || err).slice(0, 300));
  });
  page.on("console", msg => {
    if (msg.type() !== "error") return;
    const text = msg.text();
    const loc = msg.location()?.url || "";
    if (/favicon\.ico/i.test(loc) || /favicon\.ico/i.test(text)) return;
    consoleErrors.push((loc ? `${text} [${loc}]` : text).slice(0, 320));
  });
  context.on("response", async res => {
    if (res.status() < 400) return;
    const url = res.url();
    if (/favicon\.ico/i.test(url)) return;
    const body = await res.text().catch(() => "");
    httpErrors.push(`${res.status()} ${url} -> ${body.slice(0, 200)}`);
  });
  return { pageErrors, consoleErrors, httpErrors };
}

async function collectDiagnostics(page, watchers) {
  const frameDiagnostics = [];
  for (const frame of page.frames()) {
    const items = await frame.evaluate(() => window.__talyxDiagnostics?.read?.() ?? []).catch(() => []);
    for (const item of items) {
      frameDiagnostics.push({ frame: frame.url(), ...item });
    }
  }
  return {
    frameDiagnostics,
    pageErrors: [...watchers.pageErrors],
    consoleErrors: [...watchers.consoleErrors],
    httpErrors: [...watchers.httpErrors],
  };
}

function assertCleanDiagnostics(diag, label) {
  const problems = [];
  if (diag.frameDiagnostics.length) problems.push(`__talyxDiagnostics=${JSON.stringify(diag.frameDiagnostics)}`);
  if (diag.pageErrors.length) problems.push(`pageErrors=${JSON.stringify(diag.pageErrors)}`);
  if (diag.consoleErrors.length) problems.push(`consoleErrors=${JSON.stringify(diag.consoleErrors)}`);
  if (diag.httpErrors.length) problems.push(`httpErrors=${JSON.stringify(diag.httpErrors)}`);
  if (problems.length) {
    throw new Error(`[${label}] Unexpected diagnostics: ${problems.join("; ")}`);
  }
}

async function dismissPopovers(page, frame) {
  for (const target of [page, frame].filter(Boolean)) {
    for (let i = 0; i < 3; i += 1) {
      const catcher = target.locator(".tx-menu-catcher").first();
      if (await catcher.isVisible().catch(() => false)) {
        await catcher.click({ force: true });
        await sleep(100);
      } else {
        break;
      }
    }
  }
}

async function findVisibleWorkspaceFrame(page, timeoutMs = 45000, excludeUrl = null) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    for (const frame of page.frames()) {
      if (!frame.url().includes("workspaceFrame=1")) continue;
      if (excludeUrl && frame.url() === excludeUrl) continue;
      const el = await frame.frameElement().catch(() => null);
      if (el && (await el.isVisible().catch(() => false))) return frame;
    }
    await sleep(150);
  }
  throw new Error(`No visible workspace iframe appeared within ${timeoutMs}ms`);
}

async function openNewWorkspaceFromUi(page) {
  // Check whether a workspace iframe is already visible (top bar lives inside the workspace frame).
  const currentFrame = await findVisibleWorkspaceFrame(page, 4000).catch(() => null);
  if (currentFrame) {
    await dismissPopovers(page, currentFrame);
    const prevUrl = currentFrame.url();
    const addWs = currentFrame.getByRole("button", { name: /New or saved workspace|新建或已保存的工作区/i }).first();
    await addWs.waitFor({ state: "visible", timeout: 20000 });
    await addWs.click();
    const blankBtn = currentFrame.getByRole("button", { name: /^New workspace$|^新建工作区$/i }).first();
    await blankBtn.waitFor({ state: "visible", timeout: 10000 });
    await blankBtn.click();
    return await findVisibleWorkspaceFrame(page, 30000, prevUrl);
  }
  const wsBtn = page.getByRole("button", { name: /^Workspace$|^工作区$/i }).first();
  if (await wsBtn.isVisible().catch(() => false)) {
    await wsBtn.click();
    const createBtn = page.getByRole("button", { name: /New workspace|新建工作区/i }).first();
    await createBtn.waitFor({ state: "visible", timeout: 10000 });
    await createBtn.click();
    return await findVisibleWorkspaceFrame(page, 30000);
  }
  const directNew = page.getByRole("button", { name: /New workspace|新建工作区/i }).first();
  await directNew.waitFor({ state: "visible", timeout: 15000 });
  await directNew.click();
  return await findVisibleWorkspaceFrame(page, 30000);
}

/**
 * Generic declaration-driven platform probe (zero hardcoded module names):
 * - Discovers every launcher module tile offered by DockEmptyState, mounts each panel
 *   in a fresh workspace, verifies non-zero geometry and zero PanelFailure at both
 *   1440px and 720px narrow viewports.
 * - Opens Settings and sweeps every declared settings section across Global and
 *   This workspace scopes.
 */
async function runProbeDeclaredPanels(page, watchers) {
  const started = Date.now();
  let frame = await openNewWorkspaceFromUi(page);
  await frame.locator(".talyx-dock-empty .talyx-mod-card").first().waitFor({ state: "visible", timeout: 30000 });

  const discovered = await frame.locator(".talyx-dock-empty .talyx-mod-card").evaluateAll(els =>
    els.map(el => ({
      name: (el.querySelector(".talyx-mod-card-title")?.textContent || el.textContent || "").trim(),
      disabled: Boolean(el.disabled),
    }))
  );
  if (!discovered.length) {
    throw new Error("DockEmptyState offered 0 declared launcher modules");
  }
  const failedModules = discovered.filter(m => m.disabled);
  if (failedModules.length) {
    throw new Error(`Declared launcher modules failed to start: ${JSON.stringify(failedModules)}`);
  }

  const mountedPanels = [];
  for (let i = 0; i < discovered.length; i += 1) {
    const mod = discovered[i];
    if (i > 0) {
      frame = await openNewWorkspaceFromUi(page);
      await frame.locator(".talyx-dock-empty .talyx-mod-card").first().waitFor({ state: "visible", timeout: 30000 });
    }
    const tile = frame.locator(".talyx-dock-empty .talyx-mod-card").nth(i);
    await tile.click();
    await frame.locator(".talyx-dock-empty").waitFor({ state: "hidden", timeout: 30000 });
    await sleep(600);

    const failureCount = await frame.locator(".talyx-panel-failure").count();
    if (failureCount > 0) {
      const txt = await frame.locator(".talyx-panel-failure").first().innerText().catch(() => "");
      throw new Error(`Declared panel "${mod.name}" rendered PanelFailure: ${txt.slice(0, 200)}`);
    }
    const panelBox = await frame.locator(".dv-content-container, .talyx-panel-host").first().boundingBox();
    if (!panelBox || panelBox.width < 100 || panelBox.height < 100) {
      throw new Error(`Declared panel "${mod.name}" collapsed or empty box: ${JSON.stringify(panelBox)}`);
    }

    // Narrow viewport (720px) layout sanity check.
    await page.setViewportSize({ width: 720, height: 900 });
    await sleep(300);
    const narrowFailures = await frame.locator(".talyx-panel-failure").count();
    if (narrowFailures > 0) {
      throw new Error(`Declared panel "${mod.name}" failed at 720px narrow viewport`);
    }
    const narrowLayout = await frame.evaluate(() => {
      const overflowPx = document.documentElement.scrollWidth - window.innerWidth;
      const topButtons = Array.from(document.querySelectorAll("header.talyx-topbar button")).filter(
        el => el.getClientRects().length > 0
      );
      const zeroButtons = topButtons.filter(el => {
        const r = el.getBoundingClientRect();
        return r.width <= 0 || r.height <= 0;
      }).length;
      return { overflowPx, topButtonCount: topButtons.length, zeroButtons };
    });
    await page.setViewportSize({ width: 1440, height: 900 });
    await sleep(150);
    if (narrowLayout.overflowPx > 4 || narrowLayout.zeroButtons > 0) {
      throw new Error(`Declared panel "${mod.name}" narrow-width layout regression: ${JSON.stringify(narrowLayout)}`);
    }

    const panelDiag = await collectDiagnostics(page, watchers);
    assertCleanDiagnostics(panelDiag, `declared_panel:${mod.name}`);
    mountedPanels.push({ name: mod.name, width: Math.round(panelBox.width), height: Math.round(panelBox.height) });
  }

  // Sweep every declared Settings section across Global and This workspace scopes.
  const settingsHost = (await frame.locator(".talyx-platform-controls button").first().isVisible().catch(() => false))
    ? frame
    : page;
  const settingsBtn = settingsHost.locator(".talyx-platform-controls button").first();
  await settingsBtn.waitFor({ state: "visible", timeout: 15000 });
  await settingsBtn.click();
  const settingsDialog = settingsHost.locator(".talyx-settings").first();
  await settingsDialog.waitFor({ state: "visible", timeout: 15000 });

  const sweptSections = [];
  for (const scope of ["global", "workspace"]) {
    if (scope === "workspace") {
      const wsScopeBtn = settingsDialog.locator(".talyx-settings-scope").getByRole("radio", { name: /This workspace|当前工作区/i }).first();
      if (await wsScopeBtn.isVisible().catch(() => false)) {
        await wsScopeBtn.click();
      } else {
        const fallbackBtn = settingsDialog.locator(".talyx-settings-scope button", { hasText: /This workspace|当前工作区/i }).first();
        await fallbackBtn.waitFor({ state: "visible", timeout: 10000 });
        await fallbackBtn.click();
      }
      await sleep(250);
    }
    const links = settingsDialog.locator(".talyx-settings-nav button.talyx-settings-link");
    const linkCount = await links.count();
    for (let j = 0; j < linkCount; j += 1) {
      const link = links.nth(j);
      const title = (await link.innerText().catch(() => "")).trim();
      if (/^Exit TALYX$|^退出 TALYX$/i.test(title)) continue;
      await link.click();
      await sleep(200);
      const pane = settingsDialog.locator("section.talyx-settings-pane").first();
      await pane.waitFor({ state: "visible", timeout: 10000 });
      const sectionKey = await pane.getAttribute("data-settings-section");
      const failCount = await pane.locator(".talyx-panel-failure").count();
      if (failCount > 0) {
        throw new Error(`Settings section ${scope}:${sectionKey} (${title}) rendered PanelFailure`);
      }
      const paneText = (await pane.innerText().catch(() => "")).trim();
      if (!paneText) {
        throw new Error(`Settings section ${scope}:${sectionKey} (${title}) rendered empty content`);
      }
      sweptSections.push(`${scope}:${sectionKey}`);
    }
  }
  const closeBtn = settingsDialog.locator("button.talyx-settings-close").first();
  await closeBtn.click();
  await settingsDialog.waitFor({ state: "hidden", timeout: 10000 });

  const diag = await collectDiagnostics(page, watchers);
  assertCleanDiagnostics(diag, "declared_panels");
  return {
    ms: Date.now() - started,
    mountedPanels,
    settingsSectionsSwept: sweptSections.length,
    settingsSections: sweptSections,
  };
}

async function waitForAppReady(page, timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const wsFrame = await findVisibleWorkspaceFrame(page, 200).catch(() => null);
    if (wsFrame) {
      const btn = wsFrame.locator("button:visible").first();
      if (await btn.isVisible().catch(() => false)) return;
    }
    const homeBtn = page.locator("button:visible").first();
    if (await homeBtn.isVisible().catch(() => false)) return;
    await sleep(150);
  }
  throw new Error(`App shell did not show any visible workspace or home controls within ${timeoutMs}ms`);
}

const browser = await chromium.launch({
  channel: "chromium",
  args: ["--disable-background-timer-throttling", "--disable-renderer-backgrounding"],
});
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await context.newPage();
page.setDefaultTimeout(25000);
const watchers = attachWatchers(page, context);

try {
  await page.goto(opts.base + "/", { waitUntil: "load", timeout: 90000 });
  await waitForAppReady(page, 60000);

  const results = {};
  for (const pilot of opts.pilots) {
    if (pilot === "declared_panels") {
      results[pilot] = await runProbeDeclaredPanels(page, watchers);
    } else {
      throw new Error(`Unknown browser probe: ${pilot}`);
    }
  }
  const diagnostics = await collectDiagnostics(page, watchers);
  assertCleanDiagnostics(diagnostics, "final");
  console.log("@ " + JSON.stringify({ ok: true, pilots: results, diagnostics }));
} catch (err) {
  const diagnostics = await collectDiagnostics(page, watchers).catch(() => ({
    frameDiagnostics: [],
    pageErrors: watchers.pageErrors,
    consoleErrors: watchers.consoleErrors,
    httpErrors: watchers.httpErrors,
  }));
  console.log("@ " + JSON.stringify({ ok: false, error: String(err.stack || err), diagnostics }));
  process.exitCode = 1;
} finally {
  await browser.close();
}
