import { t } from "../i18n";
/* The pointer on one chart's drawings: hover, select, make, drag.
   It listens on the chart element in the capture phase: a press on a drawing (or with a tool armed) is stopped so the engine
   does not pan; moves are never stopped, so the crosshair keeps following. A drag is a local preview; only the release
   commits one command, which goes through the chart document like every other change. Magnet and Shift work in pixels.
   A continuous tool (the brush, highlighter) commits the whole path the pointer took, not a line between its two ends. */
import type { DrawingLayer } from "../engine/drawingLayer";
import { PRICE_PANE } from "../wire";
import { constrainDrawingPointer, overlayEdgeCursor, positionPixels, type OverlayControlHandle, type OverlayEdge } from "./interactionGeometry";
import { DEFAULT_STRONG_RANGE, DEFAULT_WEAK_RANGE, magnetRange, magnetSnap, type Magnet } from "./magnet";
import { extendStroke, type StrokeSample } from "./stroke";
import type { DrawingDefaults } from "./defaults";
import { overlayInteraction, overlayTool, PRICE_PANE_TOOLS, type OverlayType } from "./registry";
import type { Drawing, Point } from "./types";

export type { Magnet } from "./magnet";

/** Either the looked-up map or a getter that reads the chart document when the drawing is made: the getter keeps the
    controller in step with `display.drawingDefaults` without the binding having to push options again. */
export type DrawingDefaultsSource = DrawingDefaults | (() => DrawingDefaults);

export type DrawingCommand =
  | { type: "drawing.add"; value: Drawing }
  | { type: "drawing.update"; id: string; patch: { points: Point[] } }
  | { type: "drawing.delete"; id: string };

export interface PaneHit { pane: number; paneId: string; x: number; y: number }

export interface DrawingSurface {
  element: HTMLElement;
  /** The pane under a client point, with pane-local plot coordinates. */
  paneAt(clientX: number, clientY: number): PaneHit | null;
  /** A client point in one pane's plot coordinates, wherever the pointer is. */
  local(pane: number, clientX: number, clientY: number): PaneHit;
  layer(pane: number): DrawingLayer | null;
  layers(): DrawingLayer[];
  /** A freehand stroke's sample without snapping its time to a whole bar, when the surface can do that; the stroke then
      stays under the pointer. Absent or null, the layer's own whole-bar anchor is used. */
  freehandPoint?(pane: number, x: number, y: number): Point | null;
}

export interface DrawingControllerEvents {
  /** Resolves true once the chart took the commands. */
  commit(commands: DrawingCommand[]): Promise<boolean>;
  select(id: string | null): void;
  /** A new drawing is done; the tool stays armed only when "keep drawing" is on. */
  toolDone(): void;
  /** Double click on a drawing: its settings; on the Text tab right after placing a drawing whose text is its content. */
  open(id: string, tab?: "text"): void;
  /** Right click on a drawing (selected first). */
  menu(id: string, clientX: number, clientY: number): void;
}

/** `weakRange` and `strongRange`: how near a bar's OHLC (pixels) a point snaps for each magnet.
    `defaults`: each tool's last style and settings (`display.drawingDefaults`), applied to a new drawing;
    omitted, a new drawing starts with empty style and settings. */
export interface DrawingOptions {
  magnet: Magnet;
  weakRange?: number;
  strongRange?: number;
  keepDrawing: boolean;
  defaults?: DrawingDefaultsSource;
  syncDrawings?: boolean | (() => boolean);
}

/** What a press took hold of: a point anchor, one resizable edge of a position tool, or the whole drawing (null). */
export type DragHandle = { kind: "anchor"; index: number } | { kind: "edge"; edge: OverlayEdge };
type Drag = { layer: DrawingLayer; pane: number; id: string; handle: DragHandle | null; x0: number; y0: number; original: Drawing; pixels: { x: number; y: number }[]; moved: boolean };
/** A freehand stroke being made: the pointer samples and the document points they became. */
type Stroke = { samples: readonly StrokeSample[]; points: Point[] };
type Making = { layer: DrawingLayer; pane: PaneHit; drawing: Drawing; placed: number; pressed: boolean; stroke: Stroke | null };

const DEFAULT_TEXT = t("Text");
let sequence = 0;
const newId = () => `d${Date.now().toString(36)}${(sequence++).toString(36)}`;

export class DrawingController {
  tool: OverlayType | null = null;
  private making: Making | null = null;
  private drag: Drag | null = null;
  private hovered: DrawingLayer | null = null;
  /** The layer whose magnet preview ring is drawn under the pointer before a tool's first click. */
  private anchorLayer: DrawingLayer | null = null;

  constructor(private readonly surface: DrawingSurface, private readonly events: DrawingControllerEvents, private options: DrawingOptions) {
    const element = surface.element;
    element.addEventListener("mousedown", this.down, true);
    element.addEventListener("mousemove", this.hover, true);
    element.addEventListener("mouseleave", this.leave);
    element.addEventListener("dblclick", this.doubleClick, true);
    element.addEventListener("contextmenu", this.contextMenu, true);
    element.addEventListener("keydown", this.key);
  }

  dispose(): void {
    const element = this.surface.element;
    element.removeEventListener("mousedown", this.down, true);
    element.removeEventListener("mousemove", this.hover, true);
    element.removeEventListener("mouseleave", this.leave);
    element.removeEventListener("dblclick", this.doubleClick, true);
    element.removeEventListener("contextmenu", this.contextMenu, true);
    element.removeEventListener("keydown", this.key);
    this.clearAnchor();
    this.stopDocument();
  }

  setOptions(options: DrawingOptions): void { this.options = options; }

  arm(tool: OverlayType | null): void {
    this.cancel();
    this.tool = tool;
    this.surface.element.style.cursor = tool ? "crosshair" : "";
  }

  /** Esc: a half-made drawing goes away, otherwise the selection does. A cancelled drag also clears the layer's dragging
      flag, so the layer's own handling (a volume profile's POC-anchored handles, the drag cursor) goes back to idle. */
  cancel(): void {
    this.clearAnchor();
    if (this.making) { this.making.layer.setPreview(null); this.making = null; this.stopDocument(); }
    if (this.drag) {
      this.drag.layer.setPreview(null);
      this.drag.layer.focus.dragging = false;
      this.drag.layer.focus.dragCursor = null;
      this.drag = null;
      this.stopDocument();
    }
  }

  select(id: string | null): void {
    for (const layer of this.surface.layers()) { layer.focus.selected = layer.drawing(id ?? "") ? id : null; layer.redraw(); }
  }

  get selected(): string | null {
    for (const layer of this.surface.layers()) {
      if (layer.focus.selected && layer.drawing(layer.focus.selected)) return layer.focus.selected;
    }
    return null;
  }

  /** Whether a drawing tool is armed, a drawing is being placed, or an existing drawing is being dragged. */
  isInteracting(): boolean {
    return this.tool !== null || this.making !== null || this.drag !== null;
  }

  // ── pointer ───────────────────────────────────────────────────────────

  /** Magnet on the bar under the pointer: snaps to the nearest OHLC within the configured pixel range.
      Returns both the point and whether an actual OHLC snap occurred so the preview ring only renders on real snaps. */
  private snapInfo(layer: DrawingLayer, x: number, y: number, magnet = this.options.magnet): { point: Point; snapped: boolean } | null {
    const point = layer.fromPixel(x, y);
    if (!point || magnet === "off") return point ? { point, snapped: false } : null;
    const bar = layer.barAt(x);
    if (!bar) return { point, snapped: false };
    const weak = this.options.weakRange ?? DEFAULT_WEAK_RANGE;
    const strong = this.options.strongRange ?? DEFAULT_STRONG_RANGE;
    const range = magnetRange(magnet, weak, strong);
    const price = magnetSnap([bar.open, bar.high, bar.low, bar.close], y, value => layer.priceToY(value), range);
    return price === null ? { point, snapped: false } : { point: { time: bar.time, price }, snapped: true };
  }

  private snap(layer: DrawingLayer, x: number, y: number, magnet = this.options.magnet): Point | null {
    return this.snapInfo(layer, x, y, magnet)?.point ?? null;
  }

  /** Before a tool's first click, mark the snapped OHLC point under the pointer only when the magnet actually snapped.
      Off, Shift, continuous strokes, non-price panes for price-pane-only tools, or unsnapped pointers clear it. */
  private previewAnchor(hit: PaneHit | null, layer: DrawingLayer | null, shift: boolean): void {
    if (
      !this.tool || !hit || !layer || this.options.magnet === "off" || shift
      || overlayInteraction(this.tool) === "continuous"
      || (PRICE_PANE_TOOLS.has(this.tool) && hit.paneId !== PRICE_PANE)
    ) {
      this.clearAnchor();
      return;
    }
    const result = this.snapInfo(layer, hit.x, hit.y, this.options.magnet);
    if (!result?.snapped) { this.clearAnchor(); return; }
    const pixel = layer.toPixel(result.point);
    if (!pixel) { this.clearAnchor(); return; }
    if (this.anchorLayer && this.anchorLayer !== layer) this.anchorLayer.setAnchor(null);
    this.anchorLayer = layer;
    layer.setAnchor(pixel);
  }

  private clearAnchor = (): void => {
    const layer = this.anchorLayer;
    this.anchorLayer = null;
    layer?.setAnchor(null);
  };

  private readonly leave = (): void => { this.clearAnchor(); };

  private readonly down = (event: MouseEvent) => {
    if (event.button !== 0) return;
    const hit = this.surface.paneAt(event.clientX, event.clientY);
    if (!hit) return;
    this.surface.element.focus({ preventScroll: true });
    const layer = this.surface.layer(hit.pane);
    if (!layer) return;
    if (this.tool || this.making) {
      const activeTool = this.making?.drawing.tool ?? this.tool!;
      if (PRICE_PANE_TOOLS.has(activeTool) && hit.paneId !== PRICE_PANE) {
        event.stopPropagation(); event.preventDefault();
        return;
      }
      event.stopPropagation(); event.preventDefault();
      this.clearAnchor();
      this.place(layer, hit, event.shiftKey, true);
      return;
    }
    const found = layer.hit(hit.x, hit.y);
    if (!found) { if (this.selected) { this.select(null); this.events.select(null); } return; }
    event.stopPropagation(); event.preventDefault();
    const { drawing } = found;
    if (this.selected !== drawing.id) { this.select(drawing.id); this.events.select(drawing.id); }
    if (drawing.locked) return;
    const handle = found.hit.kind === "handle" ? this.dragHandle(found.hit.handle) : null;
    const pixels = drawing.points.map(point => layer.toPixel(point)!);
    this.drag = { layer, pane: hit.pane, id: drawing.id, handle, x0: hit.x, y0: hit.y, original: drawing, pixels, moved: false };
    layer.focus.dragging = true;
    layer.focus.dragCursor = handle?.kind === "edge" ? overlayEdgeCursor(handle.edge) : "grabbing";
    this.startDocument();
  };

  private place(layer: DrawingLayer, hit: PaneHit, shift: boolean, pressed: boolean): void {
    const making = this.making;
    if (!making) {
      const tool = this.tool!;
      if (PRICE_PANE_TOOLS.has(tool) && hit.paneId !== PRICE_PANE) return;
      const continuous = overlayInteraction(tool) === "continuous";
      const firstPoint = continuous
        ? this.surface.freehandPoint?.(hit.pane, hit.x, hit.y) ?? layer.fromPixel(hit.x, hit.y)
        : this.snap(layer, hit.x, hit.y, shift ? "off" : this.options.magnet);
      if (!firstPoint) return;
      const contract = overlayTool(tool);
      const count = contract.points.kind === "minimum" ? 2 : contract.points.count;
      // Continuous tools start with 1 sample so a single click without dragging >= MIN_STROKE_STEP never commits a degenerate dot.
      let points = continuous ? [{ ...firstPoint }] : Array.from({ length: count }, () => ({ ...firstPoint }));
      // A position is placed whole by one click (TradingView); its target, stop, entry and edges are then dragged where wanted.
      const position = tool === "long_position" || tool === "short_position";
      if (position) {
        const entryPixel = layer.toPixel(firstPoint);
        if (!entryPixel) return;
        const [target, stop] = positionPixels(tool, entryPixel, layer.height, layer.barSpacing(), layer.width).map(pixel => layer.fromPixel(pixel.x, pixel.y));
        if (!target || !stop) return;
        points = [firstPoint, target, stop];
      }
      const defaults = typeof this.options.defaults === "function" ? this.options.defaults() : this.options.defaults;
      const preset = defaults?.[tool];
      const syncLayout = typeof this.options.syncDrawings === "function"
        ? this.options.syncDrawings()
        : Boolean(this.options.syncDrawings);
      const drawing: Drawing = {
        id: newId(), tool, points, paneId: hit.paneId,
        text: contract.textMode === "required" ? DEFAULT_TEXT : null,
        style: { ...(preset?.style ?? {}) }, settings: { ...(preset?.settings ?? {}) },
        visibility: {}, locked: false, visible: true,
        ...(syncLayout && hit.paneId === PRICE_PANE ? { sync: "layout" as const } : {}),
      };
      const stroke = continuous ? { samples: [{ x: hit.x, y: hit.y }], points: [firstPoint] } : null;
      this.making = { layer, pane: hit, drawing, placed: 1, pressed, stroke };
      if (count === 1 || position) { this.finish(); return; }
      layer.setPreview(drawing);
      this.select(drawing.id);
      this.startDocument();
      return;
    }
    if (making.layer !== layer) return;
    if (overlayInteraction(making.drawing.tool) === "multi_click") {
      making.drawing = { ...making.drawing, points: [...making.drawing.points.slice(0, making.placed), ...making.drawing.points.slice(making.placed - 1, making.placed)] };
      making.placed += 1;
      return;
    }
    this.follow(hit, shift);
    making.placed += 1;
    if (making.placed >= making.drawing.points.length) this.finish();
  }

  /** The unplaced points follow the pointer while making; a continuous tool appends the pointer's path instead. */
  private follow(hit: PaneHit, shift: boolean): void {
    const making = this.making!, layer = making.layer, tool = making.drawing.tool;
    if (overlayInteraction(tool) === "continuous") { this.extend(hit); return; }
    const anchor = layer.toPixel(making.drawing.points[making.placed - 1]) ?? undefined;
    const pointer = constrainDrawingPointer(tool, anchor, { x: hit.x, y: hit.y }, shift);
    const point = this.snap(layer, pointer.x, pointer.y, shift ? "off" : this.options.magnet);
    if (!point) return;
    const points = making.drawing.points.map((existing, index) => (index >= making.placed ? { ...point } : existing));
    making.drawing = { ...making.drawing, points };
    layer.setPreview(making.drawing);
  }

  /** One sample of a freehand stroke: keeps the pointer's exact sub-bar place (no whole-bar snap, no magnet). */
  private extend(hit: PaneHit): void {
    const making = this.making!, stroke = making.stroke;
    if (!stroke) return;
    const samples = extendStroke(stroke.samples, { x: hit.x, y: hit.y });
    if (samples === stroke.samples) return;
    const point = this.surface.freehandPoint?.(hit.pane, hit.x, hit.y) ?? making.layer.fromPixel(hit.x, hit.y);
    if (!point) return;
    const next: Stroke = { samples, points: [...stroke.points, point] };
    making.stroke = next;
    making.drawing = { ...making.drawing, points: next.points };
    making.layer.setPreview(making.drawing);
  }

  private finish(): void {
    const making = this.making!;
    this.making = null;
    this.stopDocument();
    const minimum = overlayTool(making.drawing.tool).points.count;
    const points = making.stroke
      ? making.stroke.points
      : overlayInteraction(making.drawing.tool) === "multi_click"
        ? making.drawing.points.slice(0, making.placed)
        : making.drawing.points;
    if (points.length < minimum) { making.layer.setPreview(null); return; }
    const drawing = { ...making.drawing, points: this.pinnedPoints(making.layer, { ...making.drawing, points }) };
    making.layer.setPreview(drawing);
    const added = this.events.commit([{ type: "drawing.add", value: drawing }]);
    // TradingView: a text tool is typed into as soon as it is down.
    if (overlayTool(drawing.tool).textMode === "required") void added.then(done => { if (done) this.events.open(drawing.id, "text"); });
    this.events.select(drawing.id);
    if (!this.options.keepDrawing) { this.tool = null; this.surface.element.style.cursor = ""; }
    this.events.toolDone();
  }

  private readonly move = (event: MouseEvent) => {
    const making = this.making;
    if (making) {
      const hit = this.surface.local(making.pane.pane, event.clientX, event.clientY);
      if (overlayInteraction(making.drawing.tool) === "continuous" && !(event.buttons & 1)) return;
      this.follow(hit, event.shiftKey);
      return;
    }
    const drag = this.drag;
    if (!drag) return;
    const hit = this.surface.local(drag.pane, event.clientX, event.clientY);
    let dx = hit.x - drag.x0, dy = hit.y - drag.y0;
    if (!drag.moved && Math.hypot(dx, dy) < 2) return;
    drag.moved = true;
    const { original, layer } = drag;
    let points: Point[];
    if (drag.handle === null) {
      if (event.shiftKey) { if (Math.abs(dx) > Math.abs(dy)) dy = 0; else dx = 0; }
      if (overlayInteraction(original.tool) === "continuous") {
        // Freehand strokes preserve sub-bar time offsets when dragged instead of snapping vertices onto whole bars.
        points = drag.pixels.map((pixel, index) => {
          const moved = this.surface.freehandPoint?.(drag.pane, pixel.x + dx, pixel.y + dy)
            ?? layer.fromPixel(pixel.x + dx, pixel.y + dy);
          return moved ?? original.points[index];
        });
      } else {
        // Whole-bar steps sideways; vertical moves in pixels so a log scale moves by percent.
        const spacing = layer.barSpacing(), stepX = Math.round(dx / spacing) * spacing;
        points = drag.pixels.map((pixel, index) => {
          const moved = layer.fromPixel(pixel.x + stepX, pixel.y + dy);
          if (!moved) return original.points[index];
          return {
            time: original.tool === "hline" || original.tool === "horizontal_ray" ? original.points[index].time : moved.time,
            price: original.tool === "vline" ? original.points[index].price : moved.price,
          };
        });
      }
    } else if (drag.handle.kind === "anchor") {
      const index = drag.handle.index;
      const other = drag.pixels[index === 0 ? 1 : 0];
      const pointer = constrainDrawingPointer(original.tool, other, { x: hit.x, y: hit.y }, event.shiftKey);
      const snapped = this.snap(layer, pointer.x, pointer.y, event.shiftKey ? "off" : this.options.magnet);
      if (!snapped) return;
      points = original.points.map((point, at) => at !== index ? point
        : original.tool === "hline" ? { time: point.time, price: snapped.price } : original.tool === "vline" ? { time: snapped.time, price: point.price } : snapped);
    } else {
      const resized = this.resizeEdge(drag, drag.handle.edge, hit, event.shiftKey);
      if (!resized) return;
      points = resized;
    }
    layer.setPreview({ ...original, points });
  };

  /** A position edge drag: top/bottom/entry move target/stop/entry price (with magnet & Shift), left/right move the visual
      time bounds while clamping against inversion so the two vertical edges never stack or collapse onto each other. */
  private resizeEdge(drag: Drag, edge: OverlayEdge, hit: PaneHit, shift: boolean): Point[] | null {
    const { original, layer, pixels } = drag;
    if (edge === "left" || edge === "right") {
      const entryIsLeft = pixels[0].x <= Math.max(pixels[1].x, pixels[2].x);
      const leftIndexes = entryIsLeft ? [0] : [1, 2];
      const rightIndexes = entryIsLeft ? [1, 2] : [0];
      const moving = edge === "left" ? leftIndexes : rightIndexes;
      const fixedIndexes = edge === "left" ? rightIndexes : leftIndexes;
      // Use the inner pixel bound of the fixed side so staggered target/stop timestamps never stall the clamp.
      const limitX = edge === "left"
        ? Math.min(...fixedIndexes.map(i => pixels[i].x)) - Math.max(layer.barSpacing(), 1)
        : Math.max(...fixedIndexes.map(i => pixels[i].x)) + Math.max(layer.barSpacing(), 1);
      const clampedX = edge === "left" ? Math.min(hit.x, limitX) : Math.max(hit.x, limitX);
      const fixedTimes = fixedIndexes.map(i => original.points[i].time);
      const invalid = (time: number) => fixedTimes.some(fixed => (edge === "left" ? time >= fixed : time <= fixed));
      let point = layer.fromPixel(clampedX, hit.y);
      if (!point || invalid(point.time)) {
        point = layer.fromPixel(limitX, hit.y);
        if (!point || invalid(point.time)) return null;
      }
      return original.points.map((existing, index) => moving.includes(index) ? { time: point.time, price: existing.price } : existing);
    }
    const snapped = this.snap(layer, hit.x, hit.y, shift ? "off" : this.options.magnet);
    if (!snapped) return null;
    const target = edge === "top" ? 1 : edge === "bottom" ? 2 : 0;
    return original.points.map((existing, index) => index === target ? { time: existing.time, price: snapped.price } : existing);
  }

  /** A press on a handle: anchors carry their point index, a position's derived edge handles their edge; the centre handle
      and every other derived handle leave the press moving the whole drawing. */
  private dragHandle(handle: OverlayControlHandle): DragHandle | null {
    if (handle.kind === "anchor") {
      const index = Number(handle.id.split(":")[1]);
      return Number.isFinite(index) ? { kind: "anchor", index } : null;
    }
    return handle.edge ? { kind: "edge", edge: handle.edge } : null;
  }

  private readonly up = () => {
    if (this.making) {
      const making = this.making;
      // Press, drag and release makes a two-point drawing in one gesture, as in TradingView.
      if (making.pressed && making.placed === 1 && overlayInteraction(making.drawing.tool) === "step" && this.draggedApart(making)) { making.placed = making.drawing.points.length; this.finish(); }
      else if (overlayInteraction(making.drawing.tool) === "continuous") { making.placed = making.drawing.points.length; this.finish(); }
      else making.pressed = false;
      return;
    }
    const drag = this.drag;
    if (!drag) return;
    this.drag = null;
    this.stopDocument();
    drag.layer.focus.dragging = false;
    drag.layer.focus.dragCursor = null;
    const preview = drag.layer.previewDrawing;
    if (drag.moved && preview) {
      // A volume profile's anchors ride its point of control, so a released drag writes the current prices back.
      this.events.commit([{ type: "drawing.update", id: drag.id, patch: { points: this.pinnedPoints(drag.layer, preview) } }]);
    } else drag.layer.setPreview(null);
  };

  /** The points a drawing commits with: a volume profile's two anchors return to its point of control for the drawing's
      time range (null: no volume inside it, so the dragged prices stay). Other tools commit as dragged. */
  private pinnedPoints(layer: DrawingLayer, drawing: Drawing): Point[] {
    if (drawing.tool !== "volume_profile") return drawing.points;
    const poc = layer.volumeProfilePoc(drawing.tool, drawing.points, drawing.settings);
    return poc === null ? drawing.points : drawing.points.map(point => ({ ...point, price: poc }));
  }

  private draggedApart(making: Making): boolean {
    const [a, b] = making.drawing.points;
    if (!a || !b) return false;
    const pa = making.layer.toPixel(a), pb = making.layer.toPixel(b);
    return !!pa && !!pb && Math.hypot(pa.x - pb.x, pa.y - pb.y) > 6;
  }

  private readonly hover = (event: MouseEvent) => {
    if (this.drag || this.making) return;
    const hit = this.surface.paneAt(event.clientX, event.clientY);
    const layer = hit ? this.surface.layer(hit.pane) : null;
    this.previewAnchor(hit, layer, event.shiftKey);
    const found = hit && layer ? layer.hit(hit.x, hit.y) : null;
    const id = found?.drawing.id ?? null, handle = found?.hit.kind === "handle" ? found.hit.handle.id : null;
    if (this.hovered && this.hovered !== layer) { this.hovered.focus.hovered = null; this.hovered.focus.hoveredHandle = null; this.hovered.redraw(); }
    this.hovered = layer;
    if (layer && (layer.focus.hovered !== id || layer.focus.hoveredHandle !== handle)) { layer.focus.hovered = id; layer.focus.hoveredHandle = handle; layer.redraw(); }
  };

  private readonly doubleClick = (event: MouseEvent) => {
    if (this.making && overlayInteraction(this.making.drawing.tool) === "multi_click") { event.stopPropagation(); this.finish(); return; }
    const hit = this.surface.paneAt(event.clientX, event.clientY);
    const found = hit ? this.surface.layer(hit.pane)?.hit(hit.x, hit.y) : null;
    if (found) { event.stopPropagation(); event.preventDefault(); this.events.open(found.drawing.id); }
  };

  private readonly contextMenu = (event: MouseEvent) => {
    const hit = this.surface.paneAt(event.clientX, event.clientY);
    const found = hit ? this.surface.layer(hit.pane)?.hit(hit.x, hit.y) : null;
    if (!found) return;
    event.stopPropagation(); event.preventDefault();
    this.select(found.drawing.id); this.events.select(found.drawing.id);
    this.events.menu(found.drawing.id, event.clientX, event.clientY);
  };

  private readonly key = (event: KeyboardEvent) => {
    if (event.key === "Escape") {
      if (this.making || this.drag) { this.cancel(); event.stopPropagation(); return; }
      if (this.selected) { this.select(null); this.events.select(null); event.stopPropagation(); }
      return;
    }
    if (event.key === "Enter" && this.making && overlayInteraction(this.making.drawing.tool) === "multi_click") { this.finish(); return; }
    if ((event.key === "Delete" || event.key === "Backspace") && this.selected) {
      const id = this.selected;
      this.select(null); this.events.select(null);
      this.events.commit([{ type: "drawing.delete", id }]);
      event.stopPropagation();
    }
  };

  // ── helpers ───────────────────────────────────────────────────────────

  private startDocument(): void {
    if (typeof document === "undefined") return;
    document.addEventListener("mousemove", this.move, true);
    document.addEventListener("mouseup", this.up, true);
  }
  private stopDocument(): void {
    if (typeof document === "undefined") return;
    document.removeEventListener("mousemove", this.move, true);
    document.removeEventListener("mouseup", this.up, true);
  }
}
