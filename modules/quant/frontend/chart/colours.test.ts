import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { expect, it } from "vitest";

const { chromium } = createRequire(new URL("../../../../web/package.json", import.meta.url))("playwright") as typeof import("playwright");

it("reverses price direction while keeping notebook and status colours stable", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    for (const path of ["../../../../docs/design/tokens.css", "../quantShell.css", "../home/objects.css", "../notebook.css", "../ui/research.css"]) {
      await page.addStyleTag({ path: fileURLToPath(new URL(path, import.meta.url)) });
    }
    await page.locator("body").evaluate(body => {
      body.innerHTML = '<div class="qx"><span class="qv-objects-up"></span><span class="qv-objects-down"></span><span data-sign="1"></span><span data-sign="-1"></span><span class="qx-nb-kernel" data-state="off"></span><div class="tx-linked-item"><span class="tx-linkedwarn"></span></div></div>';
    });
    const colours = (value: string) => page.evaluate(value => {
      document.documentElement.dataset.upColor = value;
      const style = (selector: string) => getComputedStyle(document.querySelector(selector)!);
      return {
        up: style(".qv-objects-up").color,
        down: style(".qv-objects-down").color,
        signUp: style('[data-sign="1"]').color,
        signDown: style('[data-sign="-1"]').color,
        kernelOff: style('.qx-nb-kernel[data-state="off"]').color,
        warn: style(".tx-linkedwarn").color,
      };
    }, value);
    const green = await colours("green-up");
    expect(green.up).not.toBe(green.down);
    expect(green.signUp).toBe(green.up);
    expect(green.signDown).toBe(green.down);
    expect(green.kernelOff).not.toBe(green.up);
    expect(green.kernelOff).not.toBe(green.down);
    expect(await colours("red-up")).toEqual({
      ...green,
      up: green.down,
      down: green.up,
      signUp: green.signDown,
      signDown: green.signUp,
    });
  } finally {
    await browser.close();
  }
}, 30_000);
