/* Injects the design system stylesheet into a document or a shadow root.
   Module views live inside shadow trees, so a single stylesheet in `document.head`
   would not reach them. Each root gets its own copy. */
import { talyxUiCss } from "./styles";
import { scopeCss } from "./scope-css";

export const TX_ROOT_CLASS = "tx-root";
export const TX_SCOPE_SELECTOR = ":host";

const elements = new WeakMap<Document | ShadowRoot, HTMLStyleElement>();
const scrollHintRoots = new WeakSet<Document | ShadowRoot>();
let scoped: string | null = null;

/**
 * The stylesheet for a shadow root, scoped to `:host` so it works whether or not
 * a module wraps its tree in a TxRoot element.
 *
 * The up/down colours and the user's choice of up colour are deliberately left out:
 * they are declared on the document root and inherited, so a user's choice reaches
 * module content. Declaring them here would pin every module to green-up.
 */
export function scopedUiCss(): string {
  scoped ??= scopeCss(stripInheritedPreference(talyxUiCss), TX_SCOPE_SELECTOR);
  return scoped;
}

/** Removes the rules a shadow root must inherit rather than redeclare. */
function stripInheritedPreference(css: string): string {
  return css
    .replace(/:root\[data-up-color="[^"]*"\]\s*\{[^}]*\}/g, "")
    .replace(/^\s*--tx-(?:up|down):[^;]*;\s*$/gm, "");
}

/**
 * Ensures the TALYX stylesheet is present in `root`. A module calling this with
 * a plain element installs it in that element's own root node, so the rules
 * follow the shadow boundary. Repeat calls are a no-op.
 *
 * Safe to call where there is no DOM (node tests, server-side render): it
 * simply does nothing there.
 */
export function installUiStyles(root: Document | ShadowRoot | HTMLElement): void {
  const target = typeof (root as Element).getRootNode === "function" ? (root as Element).getRootNode() : root;
  if (!isStylableRoot(target)) return;
  if (elements.has(target)) return;
  const style = (target instanceof Document ? target : target.ownerDocument).createElement("style");
  style.setAttribute("data-talyx-ui", "");
  style.textContent = target instanceof Document ? talyxUiCss : scopedUiCss();
  (target instanceof Document ? target.head : target).append(style);
  elements.set(target, style);
  installScrollHint(target);
}

export interface ScrollRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
}

export interface ScrollMetrics {
  scrollTop: number;
  scrollLeft: number;
  scrollHeight: number;
  scrollWidth: number;
  clientHeight: number;
  clientWidth: number;
}

export interface ScrollHintGeometry {
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface ScrollClipElement {
  parentElement: ScrollClipElement | null;
  getRootNode?(): unknown;
  getBoundingClientRect(): ScrollRect;
}

export interface ScrollClipStyle {
  overflow?: string;
  overflowX?: string;
  overflowY?: string;
  position?: string;
  transform?: string;
  translate?: string;
  rotate?: string;
  scale?: string;
  perspective?: string;
  filter?: string;
  backdropFilter?: string;
  contain?: string;
  willChange?: string;
  borderTopRightRadius?: string;
  borderBottomRightRadius?: string;
  borderBottomLeftRadius?: string;
}

/** CSS root zoom scale in plain-browser dev preview (1 in native WebView2 where ZoomFactor scales the viewport). */
export function documentZoomScale(doc: Pick<Document, "documentElement"> | null | undefined): number {
  const root = doc?.documentElement;
  if (!root?.hasAttribute("data-ui-scale")) return 1;
  const parsed = Number.parseFloat(root.style.getPropertyValue("--tx-ui-scale"));
  return Number.isFinite(parsed) && parsed > 0 ? parsed : 1;
}

/** Converts a viewport-space rect (`getBoundingClientRect`) into root-local CSS pixels under CSS `zoom`. */
export function scaleRect(rect: ScrollRect, zoom: number): ScrollRect {
  const factor = Number.isFinite(zoom) && zoom > 0 ? zoom : 1;
  if (factor === 1) return { left: rect.left, top: rect.top, right: rect.right, bottom: rect.bottom };
  return {
    left: rect.left / factor,
    top: rect.top / factor,
    right: rect.right / factor,
    bottom: rect.bottom / factor,
  };
}

/** Intersection of two rects, or `null` when they do not overlap with positive area. */
export function intersectRects(a: ScrollRect, b: ScrollRect): ScrollRect | null {
  const left = Math.max(a.left, b.left);
  const top = Math.max(a.top, b.top);
  const right = Math.min(a.right, b.right);
  const bottom = Math.min(a.bottom, b.bottom);
  if (right <= left || bottom <= top) return null;
  return { left, top, right, bottom };
}

function parentAcrossShadow(node: ScrollClipElement): ScrollClipElement | null {
  if (node.parentElement) return node.parentElement;
  const root = node.getRootNode?.();
  if (!root || typeof root !== "object") return null;
  if (typeof ShadowRoot !== "undefined" && root instanceof ShadowRoot) return root.host;
  if ("host" in root && root.host && typeof (root.host as ScrollClipElement).getBoundingClientRect === "function") {
    return root.host as ScrollClipElement;
  }
  return null;
}

function createsFixedContainingBlock(style: ScrollClipStyle): boolean {
  if (style.transform && style.transform !== "none") return true;
  if (style.translate && style.translate !== "none") return true;
  if (style.rotate && style.rotate !== "none") return true;
  if (style.scale && style.scale !== "none") return true;
  if (style.perspective && style.perspective !== "none") return true;
  if (style.filter && style.filter !== "none") return true;
  if (style.backdropFilter && style.backdropFilter !== "none") return true;
  if (style.contain && /\b(?:paint|layout|strict|content)\b/.test(style.contain)) return true;
  if (style.willChange && /\b(?:transform|translate|rotate|scale|perspective|filter|backdrop-filter)\b/.test(style.willChange)) return true;
  return false;
}

function createsAbsoluteContainingBlock(style: ScrollClipStyle): boolean {
  return Boolean((style.position && style.position !== "static") || createsFixedContainingBlock(style));
}

function clipsAxis(value: string | undefined): boolean {
  return Boolean(value && value !== "visible");
}

function containmentMode(position: string | undefined): "none" | "absolute" | "fixed" {
  if (position === "fixed") return "fixed";
  if (position === "absolute") return "absolute";
  return "none";
}

/**
 * Computes the visible clipping rectangle for `element` in root-local CSS pixels by intersecting `viewport`
 * with every clipping ancestor (crossing Shadow DOM host boundaries) and skipping ancestors that cannot
 * clip `position: fixed` or `position: absolute` descendants because they do not establish their containing block.
 */
export function computeScrollClipRect(
  element: ScrollClipElement,
  viewport: ScrollRect,
  zoom: number,
  getStyle: (el: ScrollClipElement) => ScrollClipStyle,
  rootElements?: ReadonlySet<ScrollClipElement | null | undefined>,
): ScrollRect | null {
  let clip: ScrollRect = { ...viewport };
  if (clip.right <= clip.left || clip.bottom <= clip.top) return null;
  let skipUntil = containmentMode(getStyle(element).position);
  let ancestor = parentAcrossShadow(element);
  while (ancestor) {
    if (rootElements?.has(ancestor)) {
      ancestor = parentAcrossShadow(ancestor);
      continue;
    }
    const style = getStyle(ancestor);
    if (skipUntil === "fixed") {
      if (createsFixedContainingBlock(style)) skipUntil = "none";
      else {
        ancestor = parentAcrossShadow(ancestor);
        continue;
      }
    } else if (skipUntil === "absolute") {
      if (createsAbsoluteContainingBlock(style)) skipUntil = "none";
      else {
        ancestor = parentAcrossShadow(ancestor);
        continue;
      }
    }
    const clipsX = clipsAxis(style.overflowX || style.overflow);
    const clipsY = clipsAxis(style.overflowY || style.overflow);
    if (clipsX || clipsY) {
      const rect = scaleRect(ancestor.getBoundingClientRect(), zoom);
      const next: ScrollRect = {
        left: clipsX ? Math.max(clip.left, rect.left) : clip.left,
        top: clipsY ? Math.max(clip.top, rect.top) : clip.top,
        right: clipsX ? Math.min(clip.right, rect.right) : clip.right,
        bottom: clipsY ? Math.min(clip.bottom, rect.bottom) : clip.bottom,
      };
      if (next.right <= next.left || next.bottom <= next.top) return null;
      clip = next;
    }
    skipUntil = containmentMode(style.position);
    ancestor = parentAcrossShadow(ancestor);
  }
  return clip;
}

function parseCornerRadius(raw: string | undefined, axis: "x" | "y"): number {
  if (!raw) return 0;
  const parts = raw.trim().split(/\s+/);
  const token = axis === "y" ? (parts[1] ?? parts[0]) : parts[0];
  const value = Number.parseFloat(token ?? "");
  return Number.isFinite(value) && value > 0 ? value : 0;
}

function cornerInsetForBox(
  box: ScrollRect,
  containerRect: ScrollRect,
  style: ScrollClipStyle,
  axis: "vertical" | "horizontal",
  perpInset: number,
): { start: number; end: number } {
  if (axis === "vertical") {
    const dx = Math.max(0, containerRect.right - box.right) + perpInset;
    const rxTop = parseCornerRadius(style.borderTopRightRadius, "x");
    const ryTop = parseCornerRadius(style.borderTopRightRadius, "y");
    const start = rxTop > dx && ryTop > 0 ? Math.max(0, ryTop - Math.max(0, box.top - containerRect.top)) : 0;
    const rxBottom = parseCornerRadius(style.borderBottomRightRadius, "x");
    const ryBottom = parseCornerRadius(style.borderBottomRightRadius, "y");
    const end = rxBottom > dx && ryBottom > 0 ? Math.max(0, ryBottom - Math.max(0, containerRect.bottom - box.bottom)) : 0;
    return { start, end };
  }
  const dy = Math.max(0, containerRect.bottom - box.bottom) + perpInset;
  const rxLeft = parseCornerRadius(style.borderBottomLeftRadius, "x");
  const ryLeft = parseCornerRadius(style.borderBottomLeftRadius, "y");
  const start = ryLeft > dy && rxLeft > 0 ? Math.max(0, rxLeft - Math.max(0, box.left - containerRect.left)) : 0;
  const rxRight = parseCornerRadius(style.borderBottomRightRadius, "x");
  const ryRight = parseCornerRadius(style.borderBottomRightRadius, "y");
  const end = ryRight > dy && rxRight > 0 ? Math.max(0, rxRight - Math.max(0, containerRect.right - box.right)) : 0;
  return { start, end };
}

/**
 * Computes safe along-axis track insets so a scroll-hint thumb never pokes past the rounded corners
 * of the scrolling box itself or any clipping rounded ancestor (e.g. `.tx-popover`, `.tx-menu`,
 * `.tx-sheet`, `.tx-dialog`, `.bot-pick-drop`).
 */
export function computeScrollTrackInsets(
  element: ScrollClipElement,
  box: ScrollRect,
  axis: "vertical" | "horizontal",
  zoom: number,
  getStyle: (el: ScrollClipElement) => ScrollClipStyle,
  rootElements?: ReadonlySet<ScrollClipElement | null | undefined>,
  baseInset = 2,
): { start: number; end: number } {
  const floor = Math.max(0, baseInset);
  const ownStyle = getStyle(element);
  const own = cornerInsetForBox(box, box, ownStyle, axis, floor);
  let start = Math.max(floor, own.start);
  let end = Math.max(floor, own.end);
  let skipUntil = containmentMode(ownStyle.position);
  let ancestor = parentAcrossShadow(element);
  while (ancestor) {
    if (rootElements?.has(ancestor)) {
      ancestor = parentAcrossShadow(ancestor);
      continue;
    }
    const style = getStyle(ancestor);
    if (skipUntil === "fixed") {
      if (createsFixedContainingBlock(style)) skipUntil = "none";
      else {
        ancestor = parentAcrossShadow(ancestor);
        continue;
      }
    } else if (skipUntil === "absolute") {
      if (createsAbsoluteContainingBlock(style)) skipUntil = "none";
      else {
        ancestor = parentAcrossShadow(ancestor);
        continue;
      }
    }
    if (clipsAxis(style.overflowX || style.overflow) || clipsAxis(style.overflowY || style.overflow)) {
      const rect = scaleRect(ancestor.getBoundingClientRect(), zoom);
      const inherited = cornerInsetForBox(box, rect, style, axis, floor);
      start = Math.max(start, inherited.start);
      end = Math.max(end, inherited.end);
    }
    skipUntil = containmentMode(style.position);
    ancestor = parentAcrossShadow(ancestor);
  }
  return { start, end };
}

/**
 * Computes the scroll-hint thumb rectangle in root-local CSS pixels, clipped against `clip`.
 * Returns `null` when the scrollable element or its thumb is clipped completely out of view.
 */
export function computeScrollHintGeometry(
  box: ScrollRect,
  clip: ScrollRect | null,
  metrics: ScrollMetrics,
  axis: "vertical" | "horizontal",
  options: { thickness: number; minLength: number; inset?: number; trackStartInset?: number; trackEndInset?: number },
): ScrollHintGeometry | null {
  if (!clip) return null;
  const boxWidth = box.right - box.left;
  const boxHeight = box.bottom - box.top;
  if (boxWidth <= 0 || boxHeight <= 0) return null;
  const inset = options.inset ?? 2;
  const { thickness, minLength } = options;
  const rawStart = Math.max(0, options.trackStartInset ?? 0);
  const rawEnd = Math.max(0, options.trackEndInset ?? 0);
  let thumbRect: ScrollRect;
  if (axis === "vertical") {
    const maxScroll = metrics.scrollHeight - metrics.clientHeight;
    if (maxScroll <= 1 || metrics.scrollHeight <= 0) return null;
    const maxTotalInset = Math.max(0, boxHeight - Math.min(minLength, boxHeight));
    const sum = rawStart + rawEnd;
    const scale = sum > maxTotalInset && sum > 0 ? maxTotalInset / sum : 1;
    const startInset = rawStart * scale;
    const endInset = rawEnd * scale;
    const trackHeight = Math.max(0, boxHeight - startInset - endInset);
    const h = Math.min(trackHeight, Math.max(minLength, trackHeight * metrics.clientHeight / metrics.scrollHeight));
    const ratio = Math.min(1, Math.max(0, metrics.scrollTop / maxScroll));
    const left = Math.max(box.left, box.right - thickness - inset);
    const top = box.top + startInset + (trackHeight - h) * ratio;
    thumbRect = { left, top, right: Math.min(box.right, left + thickness), bottom: top + h };
  } else {
    const maxScroll = metrics.scrollWidth - metrics.clientWidth;
    if (maxScroll <= 1 || metrics.scrollWidth <= 0) return null;
    const maxTotalInset = Math.max(0, boxWidth - Math.min(minLength, boxWidth));
    const sum = rawStart + rawEnd;
    const scale = sum > maxTotalInset && sum > 0 ? maxTotalInset / sum : 1;
    const startInset = rawStart * scale;
    const endInset = rawEnd * scale;
    const trackWidth = Math.max(0, boxWidth - startInset - endInset);
    const w = Math.min(trackWidth, Math.max(minLength, trackWidth * metrics.clientWidth / metrics.scrollWidth));
    const ratio = Math.min(1, Math.max(0, metrics.scrollLeft / maxScroll));
    const left = box.left + startInset + (trackWidth - w) * ratio;
    const top = Math.max(box.top, box.bottom - thickness - inset);
    thumbRect = { left, top, right: left + w, bottom: Math.min(box.bottom, top + thickness) };
  }
  const clipped = intersectRects(thumbRect, clip);
  if (!clipped) return null;
  const width = clipped.right - clipped.left;
  const height = clipped.bottom - clipped.top;
  if (width < 1 || height < 1) return null;
  return { x: clipped.left, y: clipped.top, width, height };
}

/**
 * The only scroll cue in TALYX (native scrollbars are hidden everywhere): while something
 * scrolls, a thin dark thumb shows over its edge, then fades. It takes no room and never
 * catches the pointer. One listener per root, because scroll events do not cross a shadow
 * boundary; one thumb element per root, positioned in root-local viewport coordinates and
 * clipped against ancestor overflow containers and the viewport.
 */
function installScrollHint(root: Document | ShadowRoot): void {
  if (scrollHintRoots.has(root)) return;
  const doc = root instanceof Document ? root : root.ownerDocument;
  const view = doc.defaultView;
  if (!view) return;
  scrollHintRoots.add(root);
  let thumb: HTMLElement | null = null;
  let hide = 0, frame = 0, pending: Element | null = null;
  const last = new WeakMap<Element, { top: number; left: number }>();
  const hideThumb = () => {
    view.clearTimeout(hide);
    thumb?.removeAttribute("data-on");
  };
  const draw = () => {
    frame = 0;
    const element = pending;
    pending = null;
    if (!element || !element.isConnected) {
      hideThumb();
      return;
    }
    const { scrollTop, scrollLeft, scrollHeight, scrollWidth, clientHeight, clientWidth } = element;
    const before = last.get(element) ?? { top: scrollTop, left: scrollLeft };
    last.set(element, { top: scrollTop, left: scrollLeft });
    const vertical = scrollHeight > clientHeight + 1 && (scrollTop !== before.top || scrollLeft === before.left);
    const horizontal = !vertical && scrollWidth > clientWidth + 1;
    if (!vertical && !horizontal) {
      hideThumb();
      return;
    }
    if (!thumb?.isConnected) {
      const host = root instanceof Document ? doc.body : root;
      if (!host) return;
      thumb = doc.createElement("div");
      thumb.className = "tx-scrollhint";
      thumb.setAttribute("aria-hidden", "true");
      host.append(thumb);
    }
    const zoom = documentZoomScale(doc);
    const viewport: ScrollRect = { left: 0, top: 0, right: view.innerWidth / zoom, bottom: view.innerHeight / zoom };
    const page = element === doc.scrollingElement;
    const box = page ? viewport : scaleRect(element.getBoundingClientRect(), zoom);
    const rootEls = new Set<ScrollClipElement | null | undefined>([doc.documentElement, doc.body]);
    const readStyle = (el: ScrollClipElement) => view.getComputedStyle(el as Element);
    const axis = vertical ? "vertical" : "horizontal";
    const clip = page
      ? viewport
      : computeScrollClipRect(element, viewport, zoom, readStyle, rootEls);
    const trackInsets = page
      ? { start: 0, end: 0 }
      : computeScrollTrackInsets(element, box, axis, zoom, readStyle, rootEls);
    const styles = view.getComputedStyle(thumb);
    const width = parseFloat(styles.getPropertyValue("--tx-scroll-hint-width")) || 3;
    const shortest = parseFloat(styles.getPropertyValue("--tx-scroll-hint-min")) || 24;
    const fade = parseFloat(styles.getPropertyValue("--tx-scroll-hint-fade")) || 700;
    const geometry = computeScrollHintGeometry(
      box,
      clip,
      { scrollTop, scrollLeft, scrollHeight, scrollWidth, clientHeight, clientWidth },
      axis,
      { thickness: width, minLength: shortest, trackStartInset: trackInsets.start, trackEndInset: trackInsets.end },
    );
    if (!geometry) {
      hideThumb();
      return;
    }
    thumb.style.transform = "none";
    const origin = scaleRect(thumb.getBoundingClientRect(), zoom);
    thumb.style.width = `${geometry.width}px`;
    thumb.style.height = `${geometry.height}px`;
    thumb.style.transform = `translate(${geometry.x - origin.left}px, ${geometry.y - origin.top}px)`;
    thumb.setAttribute("data-on", "");
    view.clearTimeout(hide);
    hide = view.setTimeout(() => thumb?.removeAttribute("data-on"), fade);
  };
  root.addEventListener("scroll", event => {
    const target = event.target;
    pending = target === doc ? doc.scrollingElement : target instanceof view.Element ? target : null;
    if (!frame) frame = view.requestAnimationFrame(draw);
  }, { capture: true, passive: true });
}

/** Duck-typed so the check works without browser globals present. */
function isStylableRoot(value: unknown): value is Document | ShadowRoot {
  if (typeof Document !== "undefined" && value instanceof Document) return true;
  if (typeof ShadowRoot !== "undefined" && value instanceof ShadowRoot) return true;
  return false;
}

/** Test/teardown helper: removes the stylesheet from one root. */
export function removeUiStyles(root: Document | ShadowRoot): void {
  elements.get(root)?.remove();
  elements.delete(root);
}
