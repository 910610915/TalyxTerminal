/**
 * Reusable real-browser acceptance probes for TALYX.
 *
 * Enforces three-part evidence per scenario:
 * 1. Expected user action actually executed (no silent skip on missing controls).
 * 2. Expected visible outcome observed (exact values, widget counts, rendered domain items).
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

async function addModuleInEmptyWorkspace(frame, labelRe) {
  const tile = frame.getByRole("button", { name: labelRe }).first();
  await tile.waitFor({ state: "visible", timeout: 30000 });
  await tile.click();
}

function parseCloseFromLegend(text) {
  const compact = text.replace(/[\s,]/g, "");
  const match = /C(-?\d+(?:\.\d+)?)/.exec(compact);
  return match ? Number(match[1]) : null;
}

function parseNumbers(text) {
  const matches = text.replace(/,/g, "").match(/-?\d+(?:\.\d+)?/g);
  return matches ? matches.map(Number).filter(Number.isFinite) : [];
}

/**
 * General stale-response race harness (module-agnostic):
 * Intercepts a request for state A, fetches and holds its real response in flight,
 * switches to state B until B's expected UI settles, then delivers A's delayed response
 * and asserts state B remains intact with zero stale bleed from A.
 */
async function runStaleResponseRace({
  page,
  urlGlob,
  matchRequest,
  matchRequestB = null,
  triggerA,
  triggerB,
  verifyBVisible,
  verifyANotPresent,
  settleAfterReleaseMs = 700,
}) {
  let heldCount = 0;
  let bCompleted = false;
  let releaseHeld = null;
  let notifyIntercepted = null;
  let notifyBCompleted = null;
  const interceptedPromise = new Promise(resolve => {
    notifyIntercepted = resolve;
  });
  const bCompletedPromise = new Promise(resolve => {
    notifyBCompleted = resolve;
  });
  const releasePromise = new Promise(resolve => {
    releaseHeld = resolve;
  });

  const handler = async route => {
    const req = route.request();
    let matchedA = false;
    let matchedB = false;
    try {
      matchedA = matchRequest(req);
    } catch {
      matchedA = false;
    }
    if (!matchedA && matchRequestB) {
      try {
        matchedB = matchRequestB(req);
      } catch {
        matchedB = false;
      }
    }
    if (matchedA && heldCount === 0) {
      heldCount += 1;
      const realResponse = await route.fetch();
      notifyIntercepted?.();
      await releasePromise;
      try {
        await route.fulfill({ response: realResponse });
      } catch {
        // Request may have been cleanly aborted by the frontend AbortController; that is valid.
      }
      return;
    }
    if (matchedB && heldCount > 0 && !bCompleted) {
      const realResponseB = await route.fetch();
      try {
        await route.fulfill({ response: realResponseB });
      } catch {
        // Ignore if page navigated away.
      }
      bCompleted = true;
      notifyBCompleted?.();
      return;
    }
    await route.continue();
  };

  await page.route(urlGlob, handler);
  try {
    await triggerA();
    await Promise.race([
      interceptedPromise,
      sleep(15000).then(() => {
        throw new Error("Stale-race probe did not intercept request A within 15s");
      }),
    ]);
    await triggerB();
    if (matchRequestB) {
      await Promise.race([
        bCompletedPromise,
        sleep(15000).then(() => {
          throw new Error("Stale-race probe did not observe request B complete within 15s");
        }),
      ]);
      await sleep(150);
    }
    await verifyBVisible();
    releaseHeld();
    await sleep(settleAfterReleaseMs);
    await verifyBVisible();
    await verifyANotPresent();
    return { intercepted: heldCount, bCompleted: matchRequestB ? bCompleted : null, releasedAfterB: true };
  } finally {
    releaseHeld?.();
    await page.unroute(urlGlob, handler);
  }
}

/** Pilot A: Real UI entry to add indicators + verify exact values, 20 param controls, canvas, and expected negative error. */
async function runPilotUiIndicator(page, watchers, expected) {
  const started = Date.now();
  const frame = await openNewWorkspaceFromUi(page);
  await addModuleInEmptyWorkspace(frame, /^Chart$|^图表$/i);
  const symbolBtn = frame.locator(".chart-tb-symbol").first();
  await symbolBtn.waitFor({ state: "visible", timeout: 45000 });

  // Switch to seeded binance:BTCUSDT via real symbol search dialog.
  await symbolBtn.click();
  const searchInput = frame.locator("input[type='search'], .tx-search input").first();
  await searchInput.waitFor({ state: "visible", timeout: 10000 });
  await searchInput.fill("binance:BTCUSDT");
  const btcRow = frame.locator(".market-search-select, .chart-symbol-row, [role='option'], .tx-row", { hasText: /BTC/i }).first();
  await btcRow.waitFor({ state: "visible", timeout: 15000 });
  await btcRow.click();
  // Move cursor off the canvas so the legend displays the latest bar instead of a hovered middle bar.
  await page.mouse.move(4, 4);

  // Wait for Chart legend to display BTC and exact seeded last close.
  const deadline = Date.now() + 25000;
  let observedClose = null;
  let legendText = "";
  while (Date.now() < deadline) {
    legendText = await frame.locator(".chart-legend").first().innerText().catch(() => "");
    if (/BTC/i.test(legendText)) {
      observedClose = parseCloseFromLegend(legendText);
      if (observedClose !== null && Math.abs(observedClose - expected.btcLastClose) <= 1.0) break;
    }
    await sleep(250);
  }
  if (observedClose === null || Math.abs(observedClose - expected.btcLastClose) > 1.0) {
    throw new Error(`Chart legend close mismatch: got ${observedClose} from "${legendText.slice(0, 140)}", expected ${expected.btcLastClose}`);
  }

  // Add Pilot 20 Params via real Indicators dialog.
  const indBtn = frame.locator(".chart-topbar").getByRole("button", { name: /^Indicators$|^指标$/i }).first();
  await indBtn.waitFor({ state: "visible", timeout: 10000 });
  await indBtn.click();
  const indSearch = frame.locator(".chart-library input").first();
  await indSearch.waitFor({ state: "visible", timeout: 10000 });
  await indSearch.fill("Pilot 20 Params");
  const addP20 = frame.locator(".chart-library-row").getByRole("button", { name: /Pilot 20 Params/i }).first();
  await addP20.waitFor({ state: "visible", timeout: 15000 });
  if (await addP20.isDisabled()) {
    throw new Error("Pilot 20 Params button is unexpectedly disabled in Indicators dialog");
  }
  await addP20.click();
  await page.keyboard.press("Escape");
  await dismissPopovers(page, frame);
  await page.mouse.move(4, 4);

  // Verify P20 row renders exact expected SMA(5) numeric output (catches silent disappearance with 0 errors).
  const p20Row = frame.locator(".chart-legend-indicator", { hasText: /P20|Pilot 20/i }).first();
  await p20Row.waitFor({ state: "visible", timeout: 25000 });
  let matchedSma = null;
  let p20Text = "";
  const smaDeadline = Date.now() + 25000;
  while (Date.now() < smaDeadline) {
    p20Text = await p20Row.innerText().catch(() => "");
    const nums = parseNumbers(p20Text).filter(v => v > 1000);
    matchedSma = nums.find(v => Math.abs(v - expected.btcSma5) <= 2.0) ?? null;
    if (matchedSma !== null) break;
    await sleep(250);
  }
  if (matchedSma === null) {
    throw new Error(`Pilot 20 Params legend missing expected SMA(5) ${expected.btcSma5}; saw "${p20Text}"`);
  }

  // Open real Settings dialog on P20 and count actual rendered numeric parameter inputs (must be all 20).
  await p20Row.hover();
  const settingsBtn = p20Row.getByRole("button", { name: /Settings|设置/i }).first();
  await settingsBtn.waitFor({ state: "visible", timeout: 10000 });
  await settingsBtn.click();
  const dialog = frame.locator("[role='dialog']").first();
  await dialog.waitFor({ state: "visible", timeout: 10000 });
  const numericInputs = await dialog.locator("input[type='number']").count();
  if (numericInputs !== 20) {
    throw new Error(`Expected 20 numeric inputs in Pilot 20 Params settings, found ${numericInputs}`);
  }
  const okBtn = dialog.getByRole("button", { name: /^Ok$|^确定$/i }).first();
  await okBtn.click();
  await dialog.waitFor({ state: "hidden", timeout: 10000 });

  // Verify canvas has real non-uniform rendered pixels.
  const canvasStats = await frame.locator(".chart-canvas canvas").first().evaluate(canvas => {
    const ctx = canvas.getContext("2d");
    if (!ctx || canvas.width === 0 || canvas.height === 0) return { width: canvas.width, height: canvas.height, uniqueColors: 0 };
    const { data } = ctx.getImageData(0, 0, Math.min(canvas.width, 320), Math.min(canvas.height, 240));
    const colors = new Set();
    for (let i = 0; i < data.length; i += 16) {
      colors.add((data[i] << 16) | (data[i + 1] << 8) | data[i + 2]);
      if (colors.size > 32) break;
    }
    return { width: canvas.width, height: canvas.height, uniqueColors: colors.size };
  });
  if (canvasStats.width === 0 || canvasStats.height === 0 || canvasStats.uniqueColors < 3) {
    throw new Error(`Chart canvas appears blank or uniform: ${JSON.stringify(canvasStats)}`);
  }

  // Negative check: verify Pilot Broken displays expected user error without polluting __talyxDiagnostics.
  await indBtn.click();
  await indSearch.waitFor({ state: "visible", timeout: 10000 });
  await indSearch.fill("pilot_broken");
  const brokenErr = frame.locator(".chart-library-error").first();
  await brokenErr.waitFor({ state: "visible", timeout: 15000 });
  const brokenRowBtn = frame.locator(".chart-library-row", { hasText: /pilot_broken/i }).locator("button[disabled]").first();
  await brokenRowBtn.waitFor({ state: "visible", timeout: 5000 });
  await page.keyboard.press("Escape");
  await dismissPopovers(page, frame);
  await page.mouse.move(4, 4);

  const diag = await collectDiagnostics(page, watchers);
  assertCleanDiagnostics(diag, "ui_indicator");
  return {
    ms: Date.now() - started,
    observedClose,
    expectedClose: expected.btcLastClose,
    observedSma5: matchedSma,
    expectedSma5: expected.btcSma5,
    renderedParamInputs: numericInputs,
    canvasUniqueColors: canvasStats.uniqueColors,
    brokenErrorDisplayed: true,
    chartFrame: frame,
  };
}

/** Pilot B: General stale-response race (open A=HK -> switch B=A-shares -> release delayed A -> verify B stays intact). */
async function runPilotStaleRace(page, watchers) {
  const started = Date.now();
  const frame = await openNewWorkspaceFromUi(page);
  await addModuleInEmptyWorkspace(frame, /^Market$|^行情$/i);
  await frame.locator(".mkb").first().waitFor({ state: "visible", timeout: 45000 });

  const clickMarketTab = async regex => {
    const tab = frame.locator(".mkb").getByRole("tab", { name: regex }).first();
    if (await tab.isVisible().catch(() => false)) {
      await tab.click();
      return;
    }
    const btn = frame.locator(".mkb").getByRole("button", { name: regex }).first();
    await btn.waitFor({ state: "visible", timeout: 10000 });
    await btn.click();
  };

  // Start settled on Markets -> A-shares -> Overview.
  await clickMarketTab(/^Markets$|^市场$/i);
  await clickMarketTab(/^A-shares$|^A股$/i);
  await frame.locator(".mkb-o3").first().waitFor({ state: "visible", timeout: 20000 });
  await frame.locator(".mkb-tile", { hasText: /贵州茅台|600519/ }).first().waitFor({ state: "visible", timeout: 20000 });

  const race = await runStaleResponseRace({
    page,
    urlGlob: "**/m/market/panel*",
    matchRequest: req => {
      if (req.method() !== "POST") return false;
      const body = req.postDataJSON?.();
      return body?.op === "board_overview" && body?.market === "hk";
    },
    triggerA: () => clickMarketTab(/^HK$|^港股$/i),
    triggerB: () => clickMarketTab(/^A-shares$|^A股$/i),
    verifyBVisible: async () => {
      await frame.locator(".mkb-o3").first().waitFor({ state: "visible", timeout: 15000 });
      await frame.locator(".mkb-tile", { hasText: /贵州茅台|600519/ }).first().waitFor({ state: "visible", timeout: 15000 });
    },
    verifyANotPresent: async () => {
      const mkbText = await frame.locator(".mkb").first().innerText();
      if (/Tencent Holdings|00700\.HK/i.test(mkbText)) {
        throw new Error("Stale HK response bled into A-shares view after delayed fulfillment");
      }
    },
  });

  // Same-component race: Detail stays mounted while switching 600519.SH -> 300750.SZ.
  const tileA = frame.locator(".mkb-tile", { hasText: /贵州茅台|600519/ }).first();
  const tileB = frame.locator(".mkb-tile", { hasText: /宁德时代|300750/ }).first();
  await tileA.waitFor({ state: "visible", timeout: 15000 });
  await tileB.waitFor({ state: "visible", timeout: 15000 });
  const detailRace = await runStaleResponseRace({
    page,
    urlGlob: "**/m/market/panel*",
    matchRequest: req => {
      if (req.method() !== "POST") return false;
      const body = req.postDataJSON?.();
      return body?.op === "board_detail" && /600519/.test(String(body?.symbol || ""));
    },
    matchRequestB: req => {
      if (req.method() !== "POST") return false;
      const body = req.postDataJSON?.();
      return body?.op === "board_detail" && /300750/.test(String(body?.symbol || ""));
    },
    triggerA: () => tileA.click(),
    triggerB: () => tileB.click(),
    verifyBVisible: async () => {
      const focus = frame.locator(".mkb-focus").first();
      await focus.waitFor({ state: "visible", timeout: 15000 });
      const dl = Date.now() + 15000;
      while (Date.now() < dl) {
        const txt = await focus.innerText().catch(() => "");
        if (/宁德时代|300750/.test(txt)) return;
        await sleep(150);
      }
      throw new Error(`Detail pane did not settle on 300750.SZ: "${await focus.innerText().catch(() => "")}"`);
    },
    verifyANotPresent: async () => {
      const txt = await frame.locator(".mkb-focus").first().innerText();
      if (/贵州茅台|600519/.test(txt)) {
        throw new Error(`Stale 600519.SH detail response overwrote 300750.SZ inside mounted Detail pane: "${txt.slice(0, 140)}"`);
      }
    },
  });

  const diag = await collectDiagnostics(page, watchers);
  assertCleanDiagnostics(diag, "stale_race");
  return { ms: Date.now() - started, tabRace: race, detailRace };
}

/** Pilot C: Save workspace from real UI, reload browser, reopen saved workspace, verify target state persisted. */
async function runPilotSavePreserve(page, watchers, expected, workspaceName = "Pilot Saved Study") {
  const started = Date.now();
  // Select the workspace tab that contains our Chart (or create one if run standalone).
  let chartFrame = null;
  const activeFrame = await findVisibleWorkspaceFrame(page, 10000).catch(() => null);
  if (activeFrame) {
    const tabs = await activeFrame.locator("button.talyx-ws-tab").all();
    for (let i = 0; i < tabs.length; i += 1) {
      const cur = await findVisibleWorkspaceFrame(page, 10000);
      if (await cur.locator(".chart-legend-indicator", { hasText: /P20|Pilot 20/i }).first().isVisible().catch(() => false)) {
        chartFrame = cur;
        break;
      }
      const nextTab = cur.locator("button.talyx-ws-tab").nth(i);
      if ((await nextTab.getAttribute("aria-pressed").catch(() => null)) !== "true") {
        await nextTab.click();
        await sleep(300);
      }
    }
  }
  if (!chartFrame) {
    const resA = await runPilotUiIndicator(page, watchers, expected);
    chartFrame = resA.chartFrame;
  }

  // Open current workspace menu via real top-bar tab inside the workspace frame and click Save.
  const activeTab = chartFrame.locator("button.talyx-ws-tab[aria-pressed='true']").first();
  await activeTab.waitFor({ state: "visible", timeout: 10000 });
  await activeTab.click();
  const saveMenuItem = chartFrame.getByRole("menuitem", { name: /^Save\b|^保存/i }).first();
  await saveMenuItem.waitFor({ state: "visible", timeout: 10000 });
  await saveMenuItem.click();

  const nameDialog = chartFrame.getByRole("dialog", { name: /Save workspace|保存工作区/i }).first();
  await nameDialog.waitFor({ state: "visible", timeout: 10000 });
  const nameInput = nameDialog.getByLabel(/Workspace name|工作区名称/i).first();
  await nameInput.fill(workspaceName);
  await nameDialog.getByRole("button", { name: /^Save$|^保存$/i }).first().click();
  await nameDialog.waitFor({ state: "hidden", timeout: 20000 });

  // Wait until the active tab displays the saved name and dirty mark clears.
  const saveDeadline = Date.now() + 20000;
  while (Date.now() < saveDeadline) {
    const tabText = (await activeTab.innerText().catch(() => "")).trim();
    const dirty = await activeTab.getAttribute("data-dirty");
    if (tabText.includes(workspaceName) && dirty === null) break;
    await sleep(200);
  }
  if (!(await activeTab.innerText()).includes(workspaceName) || (await activeTab.getAttribute("data-dirty")) !== null) {
    throw new Error(`Workspace save did not settle cleanly on tab: text="${await activeTab.innerText()}", dirty=${await activeTab.getAttribute("data-dirty")}`);
  }

  // Full page reload, then reopen the saved workspace and verify Chart symbol + P20 indicator persisted.
  await page.reload({ waitUntil: "load", timeout: 60000 });
  const restoredFrame = await findVisibleWorkspaceFrame(page, 25000).catch(() => null);
  let reopenedFrame = null;
  if (restoredFrame) {
    const savedTab = restoredFrame.locator("button.talyx-ws-tab", { hasText: workspaceName }).first();
    if (await savedTab.isVisible({ timeout: 10000 }).catch(() => false)) {
      if ((await savedTab.getAttribute("aria-pressed")) !== "true") {
        await savedTab.click();
      }
      reopenedFrame = await findVisibleWorkspaceFrame(page, 30000);
    } else {
      const addWs = restoredFrame.getByRole("button", { name: /New or saved workspace|新建或已保存的工作区/i }).first();
      await addWs.click();
      await restoredFrame.getByRole("button", { name: new RegExp(workspaceName, "i") }).first().click();
      reopenedFrame = await findVisibleWorkspaceFrame(page, 30000);
    }
  } else {
    const wsBtn = page.getByRole("button", { name: /^Workspace$|^工作区$/i }).first();
    await wsBtn.waitFor({ state: "visible", timeout: 20000 });
    await wsBtn.click();
    await page.getByRole("button", { name: new RegExp(`Open ${workspaceName}|打开 ${workspaceName}`, "i") }).first().click();
    reopenedFrame = await findVisibleWorkspaceFrame(page, 45000);
  }

  const p20Row = reopenedFrame.locator(".chart-legend-indicator", { hasText: /P20|Pilot 20/i }).first();
  await p20Row.waitFor({ state: "visible", timeout: 30000 });
  await page.mouse.move(4, 4);

  let reopenedClose = null;
  let reopenedSma = null;
  const checkDeadline = Date.now() + 25000;
  while (Date.now() < checkDeadline) {
    const legendText = await reopenedFrame.locator(".chart-legend").first().innerText().catch(() => "");
    const p20Text = await p20Row.innerText().catch(() => "");
    if (/BTC/i.test(legendText)) {
      reopenedClose = parseCloseFromLegend(legendText);
    }
    const nums = parseNumbers(p20Text).filter(v => v > 1000);
    reopenedSma = nums.find(v => Math.abs(v - expected.btcSma5) <= 2.0) ?? null;
    if (reopenedClose !== null && Math.abs(reopenedClose - expected.btcLastClose) <= 1.0 && reopenedSma !== null) {
      break;
    }
    await sleep(250);
  }
  if (reopenedClose === null || Math.abs(reopenedClose - expected.btcLastClose) > 1.0) {
    throw new Error(`Reopened workspace lost BTCUSDT bars: close=${reopenedClose}, expected ${expected.btcLastClose}`);
  }
  if (reopenedSma === null) {
    throw new Error(`Reopened workspace lost P20 SMA(5) output: expected ${expected.btcSma5}`);
  }

  const diag = await collectDiagnostics(page, watchers);
  assertCleanDiagnostics(diag, "save_preserve");
  return {
    ms: Date.now() - started,
    workspaceName,
    reopenedClose,
    reopenedSma5: reopenedSma,
  };
}

const browser = await chromium.launch({
  channel: "chromium",
  args: ["--disable-background-timer-throttling", "--disable-renderer-backgrounding"],
});
const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
const page = await context.newPage();
page.setDefaultTimeout(25000);
const watchers = attachWatchers(page, context);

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
  await frame.locator(".talyx-dock-empty .talyx-module-tile").first().waitFor({ state: "visible", timeout: 30000 });

  const discovered = await frame.locator(".talyx-dock-empty .talyx-module-tile").evaluateAll(els =>
    els.map(el => ({
      name: (el.textContent || "").trim(),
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
      await frame.locator(".talyx-dock-empty .talyx-module-tile").first().waitFor({ state: "visible", timeout: 30000 });
    }
    const tile = frame.locator(".talyx-dock-empty .talyx-module-tile").nth(i);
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

try {
  await page.goto(opts.base + "/", { waitUntil: "load", timeout: 90000 });
  // Wait for either a visible workspace iframe or a visible Home shell button.
  await waitForAppReady(page, 60000);

  const results = {};
  for (const pilot of opts.pilots) {
    if (pilot === "ui_indicator") {
      const { chartFrame: _omit, ...summary } = await runPilotUiIndicator(page, watchers, opts.expected);
      results[pilot] = summary;
    } else if (pilot === "stale_race") {
      results[pilot] = await runPilotStaleRace(page, watchers);
    } else if (pilot === "save_preserve") {
      results[pilot] = await runPilotSavePreserve(page, watchers, opts.expected);
    } else if (pilot === "declared_panels") {
      results[pilot] = await runProbeDeclaredPanels(page, watchers);
    } else {
      throw new Error(`Unknown pilot: ${pilot}`);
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
