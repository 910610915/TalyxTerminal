import { describe, expect, it } from "vitest";
import {
  computeScrollClipRect,
  computeScrollHintGeometry,
  computeScrollTrackInsets,
  documentZoomScale,
  scaleRect,
  type ScrollClipElement,
  type ScrollClipStyle,
  type ScrollRect,
} from "./inject";

interface MockNode extends ScrollClipElement {
  rect: ScrollRect;
  style: ScrollClipStyle;
  shadowHost?: MockNode;
}

function makeNode(
  rect: ScrollRect,
  style: ScrollClipStyle = {},
  parent: MockNode | null = null,
  shadowHost?: MockNode,
): MockNode {
  return {
    rect,
    style,
    parentElement: parent,
    shadowHost,
    getBoundingClientRect() {
      return this.rect;
    },
    getRootNode() {
      return shadowHost ? { host: shadowHost } : {};
    },
  };
}

const getStyle = (el: ScrollClipElement): ScrollClipStyle => (el as MockNode).style;
const viewport: ScrollRect = { left: 0, top: 0, right: 1200, bottom: 800 };

describe("scroll hint clipping and geometry", () => {
  it("computes unclipped vertical and horizontal thumb geometry", () => {
    const box: ScrollRect = { left: 100, top: 200, right: 400, bottom: 600 };
    const metrics = {
      scrollTop: 300,
      scrollLeft: 0,
      scrollHeight: 1000,
      scrollWidth: 300,
      clientHeight: 400,
      clientWidth: 300,
    };
    const vertical = computeScrollHintGeometry(box, viewport, metrics, "vertical", { thickness: 3, minLength: 24 });
    expect(vertical).toEqual({ x: 395, y: 320, width: 3, height: 160 });

    const horizontal = computeScrollHintGeometry(
      box,
      viewport,
      { scrollTop: 0, scrollLeft: 300, scrollHeight: 400, scrollWidth: 900, clientHeight: 400, clientWidth: 300 },
      "horizontal",
      { thickness: 3, minLength: 24 },
    );
    expect(horizontal).toEqual({ x: 200, y: 595, width: 100, height: 3 });
  });

  it("clips a scrollable child's thumb when scrolled partially above or below its dialog ancestor", () => {
    const dialog = makeNode({ left: 300, top: 150, right: 780, bottom: 650 }, { overflow: "hidden", position: "fixed" });
    const dialogBody = makeNode({ left: 300, top: 200, right: 780, bottom: 600 }, { overflowY: "auto", overflowX: "visible" }, dialog);

    // Child shifted partially above dialogBody's top edge (y=200); thumb at scrollTop=0 spans y=[100, 260].
    const topOverflowChild = makeNode({ left: 318, top: 100, right: 762, bottom: 500 }, { overflowY: "auto" }, dialogBody);
    const topClip = computeScrollClipRect(topOverflowChild, viewport, 1, getStyle);
    expect(topClip).toEqual({ left: 300, top: 200, right: 780, bottom: 600 });
    const topThumb = computeScrollHintGeometry(
      topOverflowChild.rect,
      topClip,
      { scrollTop: 0, scrollLeft: 0, scrollHeight: 1000, scrollWidth: 444, clientHeight: 400, clientWidth: 444 },
      "vertical",
      { thickness: 3, minLength: 24 },
    );
    expect(topThumb).toEqual({ x: 757, y: 200, width: 3, height: 60 });

    // Child shifted partially below dialogBody's bottom edge (y=600); thumb at scrollTop=300 spans y=[520, 680].
    const bottomOverflowChild = makeNode({ left: 318, top: 400, right: 762, bottom: 800 }, { overflowY: "auto" }, dialogBody);
    const bottomClip = computeScrollClipRect(bottomOverflowChild, viewport, 1, getStyle);
    const bottomThumb = computeScrollHintGeometry(
      bottomOverflowChild.rect,
      bottomClip,
      { scrollTop: 300, scrollLeft: 0, scrollHeight: 1000, scrollWidth: 444, clientHeight: 400, clientWidth: 444 },
      "vertical",
      { thickness: 3, minLength: 24 },
    );
    expect(bottomThumb).toEqual({ x: 757, y: 520, width: 3, height: 80 });
  });

  it("hides the thumb completely when scrolled outside its ancestor's top or bottom bounds", () => {
    const dialogBody = makeNode({ left: 300, top: 200, right: 780, bottom: 600 }, { overflow: "auto" });

    // Child completely above dialogBody.
    const above = makeNode({ left: 318, top: -300, right: 762, bottom: 100 }, { overflowY: "auto" }, dialogBody);
    const aboveClip = computeScrollClipRect(above, viewport, 1, getStyle);
    expect(computeScrollHintGeometry(
      above.rect,
      aboveClip,
      { scrollTop: 0, scrollLeft: 0, scrollHeight: 1000, scrollWidth: 444, clientHeight: 400, clientWidth: 444 },
      "vertical",
      { thickness: 3, minLength: 24 },
    )).toBeNull();

    // Child partially inside dialogBody, but thumb sits at the very bottom (y=[640, 800]) past bottom=600.
    const below = makeNode({ left: 318, top: 400, right: 762, bottom: 800 }, { overflowY: "auto" }, dialogBody);
    const belowClip = computeScrollClipRect(below, viewport, 1, getStyle);
    expect(computeScrollHintGeometry(
      below.rect,
      belowClip,
      { scrollTop: 600, scrollLeft: 0, scrollHeight: 1000, scrollWidth: 444, clientHeight: 400, clientWidth: 444 },
      "vertical",
      { thickness: 3, minLength: 24 },
    )).toBeNull();
  });

  it("crosses shadow DOM hosts for normal scrollers without clipping fixed dialogs to narrow hosts", () => {
    const shadowHost = makeNode({ left: 0, top: 48, right: 320, bottom: 700 }, { overflow: "hidden" });

    // Normal in-flow list inside a module shadow root: clipped to the shadow host.
    const panelScroller = makeNode({ left: 0, top: 20, right: 320, bottom: 760 }, { overflowY: "auto" }, null, shadowHost);
    expect(computeScrollClipRect(panelScroller, viewport, 1, getStyle)).toEqual({
      left: 0, top: 48, right: 320, bottom: 700,
    });

    // Fixed dialog inside a module overlay root within the same shadow host: NOT clipped by narrow shadowHost.
    const overlayRoot = makeNode({ left: 0, top: 48, right: 320, bottom: 700 }, { overflow: "visible" }, null, shadowHost);
    const fixedDialog = makeNode({ left: 400, top: 100, right: 880, bottom: 620 }, { overflow: "hidden", position: "fixed" }, overlayRoot);
    const dialogBody = makeNode({ left: 400, top: 148, right: 880, bottom: 560 }, { overflowY: "auto" }, fixedDialog);
    expect(computeScrollClipRect(dialogBody, viewport, 1, getStyle)).toEqual({
      left: 400, top: 100, right: 880, bottom: 620,
    });
  });

  it("normalizes coordinates cleanly when CSS root zoom (data-ui-scale) is active", () => {
    const mockDoc = (scaled: boolean, value: string) => ({
      documentElement: {
        hasAttribute: (name: string) => scaled && name === "data-ui-scale",
        style: { getPropertyValue: (name: string) => (name === "--tx-ui-scale" ? value : "") },
      } as unknown as HTMLElement,
    });

    expect(documentZoomScale(mockDoc(false, "1.25"))).toBe(1);
    expect(documentZoomScale(mockDoc(true, "1.25"))).toBe(1.25);
    expect(documentZoomScale(mockDoc(true, "0.8"))).toBe(0.8);
    expect(documentZoomScale(mockDoc(true, "invalid"))).toBe(1);

    // At zoom=1.25, viewport 1250x1000 is 1000x800 in local CSS px, and DOM rects are 1.25x scaled.
    const zoom = 1.25;
    const localViewport: ScrollRect = { left: 0, top: 0, right: 1250 / zoom, bottom: 1000 / zoom };
    const ancestor = makeNode({ left: 250, top: 125, right: 750, bottom: 625 }, { overflow: "hidden" }); // local [200, 100, 600, 500]
    const child = makeNode({ left: 250, top: 125, right: 750, bottom: 625 }, { overflowY: "auto" }, ancestor); // local [200, 100, 600, 500]
    const clip = computeScrollClipRect(child, localViewport, zoom, getStyle);
    expect(clip).toEqual({ left: 200, top: 100, right: 600, bottom: 500 });

    const localBox = scaleRect(child.rect, zoom);
    const thumb = computeScrollHintGeometry(
      localBox,
      clip,
      { scrollTop: 600, scrollLeft: 0, scrollHeight: 1000, scrollWidth: 400, clientHeight: 400, clientWidth: 400 },
      "vertical",
      { thickness: 3, minLength: 24 },
    );
    expect(thumb).toEqual({ x: 595, y: 340, width: 3, height: 160 });
  });

  it("clamps thumb length to tiny containers without inverting scroll direction", () => {
    const tinyBox: ScrollRect = { left: 10, top: 20, right: 110, bottom: 36 }; // 16px tall (< 24px minLength)
    const atBottom = computeScrollHintGeometry(
      tinyBox,
      viewport,
      { scrollTop: 84, scrollLeft: 0, scrollHeight: 100, scrollWidth: 100, clientHeight: 16, clientWidth: 100 },
      "vertical",
      { thickness: 3, minLength: 24 },
    );
    expect(atBottom).toEqual({ x: 105, y: 20, width: 3, height: 16 });
  });

  it("skips static overflow ancestors for position: absolute elements and keeps thumbs inside ultra-narrow boxes", () => {
    const relativeParent = makeNode({ left: 100, top: 100, right: 700, bottom: 700 }, { position: "relative", overflow: "hidden" });
    const staticClipper = makeNode({ left: 100, top: 100, right: 200, bottom: 200 }, { position: "static", overflow: "hidden" }, relativeParent);
    const absScroller = makeNode({ left: 300, top: 250, right: 600, bottom: 600 }, { position: "absolute", overflowY: "auto" }, staticClipper);
    expect(computeScrollClipRect(absScroller, viewport, 1, getStyle)).toEqual({
      left: 100, top: 100, right: 700, bottom: 700,
    });

    // Fixed element inside an ancestor using individual CSS `translate` still gets clipped by that containing block.
    const translatedAncestor = makeNode({ left: 200, top: 150, right: 500, bottom: 550 }, { translate: "10px 0px", overflow: "hidden" });
    const fixedChild = makeNode({ left: 200, top: 150, right: 500, bottom: 550 }, { position: "fixed", overflowY: "auto" }, translatedAncestor);
    expect(computeScrollClipRect(fixedChild, viewport, 1, getStyle)).toEqual({
      left: 200, top: 150, right: 500, bottom: 550,
    });

    // Ultra-narrow box (3px wide): thumb stays inside box.left..box.right rather than protruding left.
    const narrowBox: ScrollRect = { left: 10, top: 20, right: 13, bottom: 220 };
    expect(computeScrollHintGeometry(
      narrowBox,
      viewport,
      { scrollTop: 0, scrollLeft: 0, scrollHeight: 400, scrollWidth: 3, clientHeight: 200, clientWidth: 3 },
      "vertical",
      { thickness: 3, minLength: 24 },
    )).toEqual({ x: 10, y: 20, width: 3, height: 100 });
  });

  it("insets scroll-hint track inside rounded corners of self and clipping ancestors", () => {
    // Self-rounded menu (.tx-menu / .tx-popover / .bot-pick-drop with 10px border-radius)
    const menu = makeNode(
      { left: 100, top: 100, right: 320, bottom: 300 },
      { overflow: "auto", borderTopRightRadius: "10px", borderBottomRightRadius: "10px" },
    );
    const menuInsets = computeScrollTrackInsets(menu, menu.rect, "vertical", 1, getStyle);
    expect(menuInsets).toEqual({ start: 10, end: 10 });

    const atTop = computeScrollHintGeometry(
      menu.rect,
      viewport,
      { scrollTop: 0, scrollLeft: 0, scrollHeight: 600, scrollWidth: 220, clientHeight: 200, clientWidth: 220 },
      "vertical",
      { thickness: 3, minLength: 24, trackStartInset: menuInsets.start, trackEndInset: menuInsets.end },
    );
    const atBottom = computeScrollHintGeometry(
      menu.rect,
      viewport,
      { scrollTop: 400, scrollLeft: 0, scrollHeight: 600, scrollWidth: 220, clientHeight: 200, clientWidth: 220 },
      "vertical",
      { thickness: 3, minLength: 24, trackStartInset: menuInsets.start, trackEndInset: menuInsets.end },
    );
    // Track spans [110, 290] (180px), thumb height = 180 * 200 / 600 = 60px
    expect(atTop).toEqual({ x: 315, y: 110, width: 3, height: 60 });
    expect(atBottom).toEqual({ x: 315, y: 230, width: 3, height: 60 });

    // Flush popover with pinned footer: top touches rounded popover (10px), bottom sits 64px above bottom (base 2px).
    const popover = makeNode(
      { left: 100, top: 100, right: 348, bottom: 420 },
      { overflow: "hidden", borderTopRightRadius: "10px", borderBottomRightRadius: "10px" },
    );
    const list = makeNode({ left: 100, top: 100, right: 348, bottom: 356 }, { overflowY: "auto" }, popover);
    expect(computeScrollTrackInsets(list, list.rect, "vertical", 1, getStyle)).toEqual({ start: 10, end: 2 });

    // Sheet with header (48px) and no footer: top sits 48px below sheet top (base 2px), bottom touches 14px corner.
    const sheet = makeNode(
      { left: 500, top: 48, right: 920, bottom: 792 },
      { overflow: "hidden", position: "absolute", borderTopRightRadius: "14px", borderBottomRightRadius: "14px" },
    );
    const sheetBody = makeNode({ left: 500, top: 96, right: 920, bottom: 792 }, { overflowY: "auto" }, sheet);
    expect(computeScrollTrackInsets(sheetBody, sheetBody.rect, "vertical", 1, getStyle)).toEqual({ start: 2, end: 14 });

    // Horizontal scroller inside a rounded container respects bottom-left and bottom-right radii.
    const horiz = makeNode(
      { left: 50, top: 200, right: 250, bottom: 260 },
      { overflowX: "auto", borderBottomLeftRadius: "12px", borderBottomRightRadius: "12px" },
    );
    expect(computeScrollTrackInsets(horiz, horiz.rect, "horizontal", 1, getStyle)).toEqual({ start: 12, end: 12 });

    // Tiny container gracefully scales insets down so thumb stays valid inside box without inverting.
    const tiny = computeScrollHintGeometry(
      { left: 10, top: 20, right: 110, bottom: 48 }, // 28px tall
      viewport,
      { scrollTop: 100, scrollLeft: 0, scrollHeight: 200, scrollWidth: 100, clientHeight: 28, clientWidth: 100 },
      "vertical",
      { thickness: 3, minLength: 24, trackStartInset: 14, trackEndInset: 14 },
    );
    expect(tiny).toEqual({ x: 105, y: 22, width: 3, height: 24 });
  });
});
