import { describe, expect, it } from "vitest";
import {
  ActiveBannerWindowGate,
  BANNER_DURATION_MS,
  advanceBannerQueue,
  createBannerQueueState,
  dismissAllBanners,
  dismissBanner,
  enqueueBanner,
  nextExpiryDelayMs,
  setBannerExpanded,
  setBannerHovered,
  type InAppBannerItem,
} from "./InAppNotificationBanner";
import {
  parseCustomHeadersText,
  resolveEffectiveModuleBanner,
  validateJsonTemplateText,
} from "./NotificationSettings";

function makeBanner(id: string, title = `Title ${id}`): InAppBannerItem {
  return {
    id,
    module: "chart",
    moduleName: "Chart",
    workspaceId: "ws-1",
    title,
    message: `Body ${id}`,
    createdAt: "2026-12-08T10:00:00Z",
    navigation: { workspaceId: "ws-1", panel: "chart.main", state: { objectId: "chart:c1" } },
  };
}

describe("NotificationSettings helpers", () => {
  it("parses valid custom headers and blocks malformed or forbidden headers", () => {
    const ok = parseCustomHeadersText("Authorization: Bearer abc:123\n\nX-Source: TALYX\r\n");
    expect(ok).toEqual({ headers: { Authorization: "Bearer abc:123", "X-Source": "TALYX" }, error: null });

    expect(parseCustomHeadersText("NoColonLine").error).toBeTruthy();
    expect(parseCustomHeadersText("   : empty-name").error).toContain("Name: Value");
    expect(parseCustomHeadersText("Bad Name: value").error).toBeTruthy();
    expect(parseCustomHeadersText("Authorization: A\nauthorization: B").error).toContain("Duplicate");
    for (const forbidden of [
      "Host: evil.com",
      "content-length: 10",
      "Transfer-Encoding: chunked",
      "Connection: keep-alive",
      "Proxy-Authorization: Basic x",
      "Expect: 100-continue",
    ]) {
      expect(parseCustomHeadersText(forbidden).error).toBeTruthy();
    }
  });

  it("validates custom webhook JSON templates", () => {
    expect(validateJsonTemplateText("")).toBeNull();
    expect(validateJsonTemplateText("   ")).toBeNull();
    expect(validateJsonTemplateText('{"msg":"{{title}}","body":"{{body}}"}')).toBeNull();
    expect(validateJsonTemplateText("not-json")).toBeTruthy();
    expect(validateJsonTemplateText("[1, 2, 3]")).toBeTruthy();
    expect(validateJsonTemplateText('"just a string"')).toBeTruthy();
    expect(validateJsonTemplateText('{"x":"' + "a".repeat(16_400) + '"}')).toBeTruthy();
  });

  it("resolves two-layer per-module banner switches with sparse workspace overrides", () => {
    expect(resolveEffectiveModuleBanner({}, null, "chart")).toEqual({ enabled: true, source: "default" });
    expect(resolveEffectiveModuleBanner({ quant: false }, null, "quant")).toEqual({ enabled: false, source: "global" });
    expect(resolveEffectiveModuleBanner({ quant: false }, { agent: false }, "quant")).toEqual({ enabled: false, source: "global" });
    expect(resolveEffectiveModuleBanner({ quant: false }, { agent: false }, "agent")).toEqual({ enabled: false, source: "workspace" });
    expect(resolveEffectiveModuleBanner({ quant: false }, { quant: true }, "quant")).toEqual({ enabled: true, source: "workspace" });
    expect(resolveEffectiveModuleBanner({ quant: false }, { agent: false }, "chart")).toEqual({ enabled: true, source: "default" });
  });
});

describe("InAppNotificationBanner queue and timer behavior", () => {
  it("deduplicates by id, expires after 7s, pauses on hover and expand, and resumes remaining time cleanly", () => {
    let state = createBannerQueueState();
    state = enqueueBanner(state, makeBanner("b1"), 1000);
    state = enqueueBanner(state, makeBanner("b1"), 1500); // dedup
    expect(state.items).toHaveLength(1);
    expect(nextExpiryDelayMs(state)).toBe(BANNER_DURATION_MS - 500);

    // Add second banner at t=3000 -> b1 has 5000ms left, b2 has 7000ms left
    state = enqueueBanner(state, makeBanner("b2"), 3000);
    expect(state.items.map(i => i.banner.id)).toEqual(["b2", "b1"]);
    expect(state.items.map(i => i.remainingMs)).toEqual([7000, 5000]);
    expect(nextExpiryDelayMs(state)).toBe(5000);

    // Hover at t=5000 -> pauses with b2=5000, b1=3000
    state = setBannerHovered(state, true, 5000);
    expect(nextExpiryDelayMs(state)).toBeNull();
    expect(state.items.map(i => i.remainingMs)).toEqual([5000, 3000]);

    // While hovered for 10 seconds, nothing expires
    state = advanceBannerQueue(state, 15000, true);
    expect(state.items).toHaveLength(2);

    // Unhover at t=15000 -> resumes with b1=3000 left
    state = setBannerHovered(state, false, 15000);
    expect(nextExpiryDelayMs(state)).toBe(3000);

    // Expand at t=16000 -> pauses with b2=4000, b1=2000
    state = setBannerExpanded(state, true, 16000);
    expect(state.expanded).toBe(true);
    expect(nextExpiryDelayMs(state)).toBeNull();
    expect(state.items.map(i => i.remainingMs)).toEqual([4000, 2000]);

    // Collapse at t=26000 -> resumes cleanly from 2000ms left on b1
    state = setBannerExpanded(state, false, 26000);
    expect(nextExpiryDelayMs(state)).toBe(2000);

    // Advance 2000ms -> b1 expires, b2 still has 2000ms left
    state = advanceBannerQueue(state, 28000, true);
    expect(state.items.map(i => i.banner.id)).toEqual(["b2"]);
    expect(nextExpiryDelayMs(state)).toBe(2000);

    // Advance 2000ms -> b2 expires
    state = advanceBannerQueue(state, 30000, true);
    expect(state.items).toHaveLength(0);
    expect(nextExpiryDelayMs(state)).toBeNull();
  });

  it("auto-collapses when dismissing down to one item and dismissAll clears everything", () => {
    let state = createBannerQueueState();
    state = enqueueBanner(state, makeBanner("b1"), 0);
    state = enqueueBanner(state, makeBanner("b2"), 100);
    state = setBannerExpanded(state, true, 200);
    expect(state.expanded).toBe(true);

    state = dismissBanner(state, "b1", 300);
    expect(state.items.map(i => i.banner.id)).toEqual(["b2"]);
    expect(state.expanded).toBe(false);

    state = enqueueBanner(state, makeBanner("b3"), 400);
    state = dismissAllBanners();
    expect(state.items).toHaveLength(0);
    expect(state.expanded).toBe(false);
  });
});

describe("ActiveBannerWindowGate multi-window coordination", () => {
  function createBus() {
    let storage: string | null = null;
    const peers: Array<{ onmessage: ((event: MessageEvent) => void) | null }> = [];

    const makeWindow = (windowId: string, state: { visible: boolean; focused: boolean }) => {
      const channel = {
        onmessage: null as ((event: MessageEvent) => void) | null,
        postMessage(data: unknown) {
          for (const peer of peers) {
            if (peer !== channel && peer.onmessage) {
              peer.onmessage({ data } as MessageEvent);
            }
          }
        },
        close() {
          const idx = peers.indexOf(channel);
          if (idx >= 0) peers.splice(idx, 1);
        },
      };
      peers.push(channel);
      return new ActiveBannerWindowGate({
        windowId,
        now: () => 1000,
        isVisible: () => state.visible,
        hasFocus: () => state.focused,
        readStorage: () => storage,
        writeStorage: value => { storage = value; },
        channel,
      });
    };
    return { makeWindow };
  }

  it("renders banners only in the active visible window and fails over cleanly on hide/close", () => {
    const bus = createBus();
    const stateA = { visible: true, focused: true };
    const stateB = { visible: true, focused: false };

    const winA = bus.makeWindow("win-A", stateA);
    const winB = bus.makeWindow("win-B", stateB);

    expect(winA.shouldAcceptBanner()).toBe(true);
    expect(winB.shouldAcceptBanner()).toBe(false);

    // User clicks Window B -> B takes ownership
    stateA.focused = false;
    stateB.focused = true;
    winB.claim();
    expect(winA.shouldAcceptBanner()).toBe(false);
    expect(winB.shouldAcceptBanner()).toBe(true);

    // User switches to an external app (neither TALYX window has focus, both visible) -> B stays sole leader
    stateB.focused = false;
    expect(winA.shouldAcceptBanner()).toBe(false);
    expect(winB.shouldAcceptBanner()).toBe(true);

    // Window B minimizes / hides -> releases leadership -> Window A takes over
    stateB.visible = false;
    winB.onVisibilityChange();
    expect(winB.shouldAcceptBanner()).toBe(false);
    expect(winA.shouldAcceptBanner()).toBe(true);

    winA.dispose();
    winB.dispose();
  });

  it("coordinates leadership via localStorage when BroadcastChannel is unavailable", () => {
    let storage: string | null = null;
    const stateA = { visible: true, focused: true };
    const stateB = { visible: true, focused: false };

    const winA = new ActiveBannerWindowGate({
      windowId: "win-A",
      now: () => 1000,
      isVisible: () => stateA.visible,
      hasFocus: () => stateA.focused,
      readStorage: () => storage,
      writeStorage: value => { storage = value; },
      channel: null,
    });
    const winB = new ActiveBannerWindowGate({
      windowId: "win-B",
      now: () => 1001,
      isVisible: () => stateB.visible,
      hasFocus: () => stateB.focused,
      readStorage: () => storage,
      writeStorage: value => { storage = value; },
      channel: null,
    });

    expect(winA.shouldAcceptBanner()).toBe(true);
    expect(winB.shouldAcceptBanner()).toBe(false);

    // User focuses Window B (writing to storage without BroadcastChannel), then blurs to external app
    stateA.focused = false;
    stateB.focused = true;
    winB.claim();
    stateB.focused = false;

    // Window A must see fresh storage leader win-B rather than stale in-memory win-A
    expect(winA.shouldAcceptBanner()).toBe(false);
    expect(winB.shouldAcceptBanner()).toBe(true);

    // Window B hides and clears storage; storage event notifies Window A to reclaim leadership
    stateB.visible = false;
    winB.onVisibilityChange();
    winA.syncFromStorage();
    expect(winB.shouldAcceptBanner()).toBe(false);
    expect(winA.shouldAcceptBanner()).toBe(true);

    winA.dispose();
    winB.dispose();
  });
});
