/* Platform detection and shortcut hint formatting shared by the shell and modules via `@talyx/sdk`. */

type WindowWithDesktop = {
  talyxDesktop?: { platform?: string };
  top?: { talyxDesktop?: { platform?: string } } | null;
};

/** Returns true when running on macOS (prefers the Electron desktop bridge platform, falls back to navigator). */
export function isMacPlatform(): boolean {
  if (typeof window !== "undefined") {
    const win = window as unknown as WindowWithDesktop;
    let desktopPlatform: string | undefined;
    try {
      desktopPlatform = win.top?.talyxDesktop?.platform ?? win.talyxDesktop?.platform;
    } catch {
      desktopPlatform = win.talyxDesktop?.platform;
    }
    if (typeof desktopPlatform === "string" && desktopPlatform.length > 0) {
      return desktopPlatform === "darwin";
    }
  }
  if (typeof navigator !== "undefined") {
    const nav = navigator as Navigator & { userAgentData?: { platform?: string } };
    const platform = nav.userAgentData?.platform ?? navigator.platform ?? "";
    if (platform) return /mac/i.test(platform);
    return /macintosh|mac os x/i.test(navigator.userAgent ?? "");
  }
  return false;
}

/**
 * Formats a primary-modifier shortcut hint for the active platform.
 * Windows/Linux preserves the input unchanged (e.g. `"Ctrl+Enter"`, `"Ctrl+Shift+S"`, `"Ctrl S"`).
 * macOS renders standard modifier glyphs in Apple HIG order (`⌃⌥⇧⌘`, e.g. `"⌘Enter"`, `"⇧⌘S"`, `"⌘S"`).
 */
export function formatShortcut(shortcut: string, mac = isMacPlatform()): string {
  if (!mac) return shortcut;
  const parts = shortcut.includes("+")
    ? shortcut.split("+").map(part => part.trim()).filter(Boolean)
    : shortcut.trim().split(/\s+/).filter(Boolean);
  if (parts.length < 2) return shortcut;

  let ctrl = false;
  let alt = false;
  let shift = false;
  let meta = false;
  const keys: string[] = [];

  for (const part of parts) {
    const lower = part.toLowerCase();
    if (lower === "ctrl" || lower === "cmd" || lower === "command" || lower === "mod") meta = true;
    else if (lower === "control") ctrl = true;
    else if (lower === "alt" || lower === "option" || lower === "opt") alt = true;
    else if (lower === "shift") shift = true;
    else keys.push(part);
  }

  if (!meta && !ctrl && !alt && !shift) return shortcut;
  const prefix = `${ctrl ? "⌃" : ""}${alt ? "⌥" : ""}${shift ? "⇧" : ""}${meta ? "⌘" : ""}`;
  return `${prefix}${keys.join("")}`;
}
