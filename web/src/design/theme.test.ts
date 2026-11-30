import { afterEach, describe, expect, it, vi } from "vitest";
import { contrastInk, deriveThemeTokens, normalizeHexColor, surfaceContrastColors, surfacePolarity } from "@talyx/sdk";
import { applyTheme, followTheme, initTheme, themePolarity } from "./theme";

function mockRoot() {
  const props = new Map<string, string>();
  const root = {
    dataset: {} as Record<string, string>,
    style: {
      setProperty: (key: string, value: string) => props.set(key, value),
      removeProperty: (key: string) => { props.delete(key); },
      getPropertyValue: (key: string) => props.get(key) ?? "",
    },
  };
  vi.stubGlobal("document", { documentElement: root });
  return { root, props };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("Bipolar theme engine & OKLCH derivation", () => {
  it("keeps standard dark and light presets free of inline overrides", () => {
    const dark = deriveThemeTokens({ preset: "dark", contrast: 50, background: null, accent: null });
    expect(dark.polarity).toBe("dark");
    expect(dark.variables).toEqual({});

    const light = deriveThemeTokens({ preset: "light", contrast: 50, background: null, accent: null });
    expect(light.polarity).toBe("light");
    expect(light.variables).toEqual({});
  });

  it("auto-detects polarity from custom background and prevents unreadable contrast", () => {
    expect(surfacePolarity("#050506")).toBe("dark");
    expect(surfacePolarity("#0F1E2E")).toBe("dark");
    expect(surfacePolarity("#FFFFFF")).toBe("light");
    expect(surfacePolarity("#F3F1ED")).toBe("light");

    expect(contrastInk("#FFFFFF")).toBe("#160700");
    expect(contrastInk("#000000")).toBe("#FFFFFF");
    expect(normalizeHexColor("#f36b21cc")).toBe("#F36B21");
    expect(normalizeHexColor("#abc")).toBe("#AABBCC");

    // Light custom background overrides dark preset polarity automatically
    const cream = deriveThemeTokens({ preset: "dark", contrast: 50, background: "#F5EFE6", accent: "#2563EB" });
    expect(cream.polarity).toBe("light");
    expect(cream.variables["--tx-bg"]).toBe("#F5EFE6");
    expect(cream.variables["--tx-ember"]).toBe("#2563EB");
    expect(cream.variables["--tx-text"]).toMatch(/^#[0-3]/); // dark ink on light paper

    // Dark custom background overrides light preset polarity automatically
    const navy = deriveThemeTokens({ preset: "light", contrast: 50, background: "#0B1622", accent: "#F59E0B" });
    expect(navy.polarity).toBe("dark");
    expect(navy.variables["--tx-bg"]).toBe("#0B1622");
    expect(navy.variables["--tx-ember"]).toBe("#F59E0B");
    expect(navy.variables["--tx-text"]).toMatch(/^#[D-F]/i); // bright text on dark navy
  });

  it("scales contrast continuously across 0..100 for both polarities", () => {
    const darkSoft = deriveThemeTokens({ preset: "dark", contrast: 0, background: null, accent: null });
    const darkSharp = deriveThemeTokens({ preset: "dark", contrast: 100, background: null, accent: null });
    expect(darkSoft.polarity).toBe("dark");
    expect(darkSharp.polarity).toBe("dark");
    expect(darkSoft.variables["--tx-bg"]).not.toBe(darkSharp.variables["--tx-bg"]);

    const lightSoft = deriveThemeTokens({ preset: "light", contrast: 0, background: null, accent: null });
    const lightSharp = deriveThemeTokens({ preset: "light", contrast: 100, background: null, accent: null });
    expect(lightSoft.polarity).toBe("light");
    expect(lightSharp.polarity).toBe("light");
    expect(lightSoft.variables["--tx-panel"]).not.toBe(lightSharp.variables["--tx-panel"]);
  });

  it("derives readable surfaceContrastColors for arbitrary canvas backgrounds", () => {
    const whiteCanvas = surfaceContrastColors("#FFFFFF");
    expect(whiteCanvas.polarity).toBe("light");
    expect(whiteCanvas.text).toMatch(/^#[0-5]/);
    expect(whiteCanvas.series).toHaveLength(5);

    const blackCanvas = surfaceContrastColors("#000000");
    expect(blackCanvas.polarity).toBe("dark");
    expect(blackCanvas.text).toMatch(/^#[A-F]/i);
    expect(blackCanvas.series).toHaveLength(5);
  });

  it("applies and clears inline overrides cleanly on documentElement and follows Host settings", async () => {
    const { root, props } = mockRoot();
    initTheme();
    expect(themePolarity()).toBe("dark");
    expect(props.size).toBe(0);

    applyTheme({ preset: "dark", contrast: 50, background: "#14202B", accent: "#E11D48" });
    expect(props.get("--tx-bg")).toBe("#14202B");
    expect(props.get("--tx-ember")).toBe("#E11D48");

    // Softening contrast lifts dark custom background smoothly
    applyTheme({ preset: "dark", contrast: 20, background: "#14202B", accent: "#E11D48" });
    expect(props.get("--tx-bg")).not.toBe("#14202B");

    // Restoring default clears every inline override
    applyTheme({ preset: "dark", contrast: 50, background: null, accent: null });
    expect(props.size).toBe(0);
    expect(root.dataset.theme).toBe("dark");

    let changed: ((item: unknown) => void) | undefined;
    let preset = "light";
    const bridge = {
      call: vi.fn(async () => ({
        values: {
          themePreset: { value: preset },
          themeContrast: { value: 50 },
          themeBackground: { value: null },
          themeAccent: { value: null },
        },
      })),
      subscribe: vi.fn(async (_name: string, _params: unknown, cb: (item: unknown) => void) => {
        changed = cb;
        return { close: async () => {} };
      }),
    };
    await followTheme(bridge, "W1");
    expect(root.dataset.theme).toBe("light");
    preset = "dark";
    changed!({ module: "platform", workspaceId: "global", keys: ["themePreset"] });
    await vi.waitFor(() => expect(root.dataset.theme).toBe("dark"));
  });
});
