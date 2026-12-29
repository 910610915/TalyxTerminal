import { afterEach, describe, expect, it, vi } from "vitest";
import { formatShortcut, isMacPlatform } from "./shortcuts";

describe("isMacPlatform and formatShortcut", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("prefers window.top.talyxDesktop.platform over navigator heuristics", () => {
    vi.stubGlobal("window", { top: { talyxDesktop: { platform: "darwin" } } });
    vi.stubGlobal("navigator", { platform: "Win32", userAgent: "Windows NT 10.0" });
    expect(isMacPlatform()).toBe(true);

    vi.stubGlobal("window", { top: { talyxDesktop: { platform: "win32" } } });
    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "Macintosh" });
    expect(isMacPlatform()).toBe(false);
  });

  it("falls back to navigator platform / userAgent when desktop bridge is absent", () => {
    vi.stubGlobal("window", {});
    vi.stubGlobal("navigator", { userAgentData: { platform: "macOS" }, platform: "Win32", userAgent: "" });
    expect(isMacPlatform()).toBe(true);

    vi.stubGlobal("navigator", { platform: "MacIntel", userAgent: "" });
    expect(isMacPlatform()).toBe(true);

    vi.stubGlobal("navigator", { platform: "", userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)" });
    expect(isMacPlatform()).toBe(true);

    vi.stubGlobal("navigator", { platform: "Win32", userAgent: "Windows NT 10.0" });
    expect(isMacPlatform()).toBe(false);
  });

  it("preserves Ctrl hints on Windows/Linux and formats Apple HIG glyphs on macOS", () => {
    expect(formatShortcut("Ctrl+Enter", false)).toBe("Ctrl+Enter");
    expect(formatShortcut("Ctrl+Shift+S", false)).toBe("Ctrl+Shift+S");
    expect(formatShortcut("Ctrl+Z", false)).toBe("Ctrl+Z");
    expect(formatShortcut("Ctrl+Y", false)).toBe("Ctrl+Y");
    expect(formatShortcut("Ctrl+S", false)).toBe("Ctrl+S");
    expect(formatShortcut("Ctrl S", false)).toBe("Ctrl S");

    expect(formatShortcut("Ctrl+Enter", true)).toBe("⌘Enter");
    expect(formatShortcut("Ctrl+Shift+S", true)).toBe("⇧⌘S");
    expect(formatShortcut("Ctrl+Shift+Z", true)).toBe("⇧⌘Z");
    expect(formatShortcut("Ctrl+Z", true)).toBe("⌘Z");
    expect(formatShortcut("Ctrl+S", true)).toBe("⌘S");
    expect(formatShortcut("Ctrl S", true)).toBe("⌘S");
    expect(formatShortcut("Alt+Shift+Right", true)).toBe("⌥⇧Right");
    expect(formatShortcut("Escape", true)).toBe("Escape");
  });
});
