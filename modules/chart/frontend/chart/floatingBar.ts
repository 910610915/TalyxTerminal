/* Shared positioning, drag-to-move, and resize-clamping helper for chart floating toolbars
   (FavoriteTools palette and ReplayBar). */
import { useEffect, useLayoutEffect, useRef, useState, type MutableRefObject, type PointerEvent as ReactPointerEvent, type RefObject } from "react";

export interface FloatingPosition {
  x: number;
  y: number;
}

export interface NormalizedFloatingPosition {
  rx: number;
  ry: number;
}

export interface FloatingSize {
  width: number;
  height: number;
}

/** Minimum pointer movement (px) before a press on a floating bar becomes a drag. */
export const FLOATING_BAR_DRAG_THRESHOLD = 5;

/** Keep a floating bar's top-left inside its host container (leaving only when the bar is larger than the host). */
export function clampFloatingBar(
  position: FloatingPosition,
  size: FloatingSize,
  room: FloatingSize,
): FloatingPosition {
  return {
    x: Math.max(0, Math.min(position.x, room.width - size.width)),
    y: Math.max(0, Math.min(position.y, room.height - size.height)),
  };
}

/** Convert pixel coordinates inside a container into normalized [0..1] fractions of draggable travel so
    resizing panes or splitting layouts keeps the bar at the same relative position instead of pinning to an edge. */
export function toNormalizedFloatingPosition(
  position: FloatingPosition,
  size: FloatingSize,
  room: FloatingSize,
): NormalizedFloatingPosition {
  const clamped = clampFloatingBar(position, size, room);
  const maxX = Math.max(0, room.width - size.width);
  const maxY = Math.max(0, room.height - size.height);
  return {
    rx: maxX > 0 ? clamped.x / maxX : 0.5,
    ry: maxY > 0 ? clamped.y / maxY : 1,
  };
}

/** Project normalized [0..1] travel fractions back into clamped pixel coordinates for the current container size. */
export function fromNormalizedFloatingPosition(
  normalized: NormalizedFloatingPosition,
  size: FloatingSize,
  room: FloatingSize,
): FloatingPosition {
  const maxX = Math.max(0, room.width - size.width);
  const maxY = Math.max(0, room.height - size.height);
  const rx = Math.max(0, Math.min(1, Number.isFinite(normalized.rx) ? normalized.rx : 0.5));
  const ry = Math.max(0, Math.min(1, Number.isFinite(normalized.ry) ? normalized.ry : 1));
  return clampFloatingBar(
    { x: Math.round(rx * maxX), y: Math.round(ry * maxY) },
    size,
    room,
  );
}

const INTERACTIVE_CONTROL = "button, a, input, select, textarea, [role=menuitem], [role=menu]";

function beginFloatingBarDrag(
  event: ReactPointerEvent<HTMLDivElement>,
  barRef: RefObject<HTMLDivElement | null>,
  currentPosition: FloatingPosition | null,
  activeCleanup: MutableRefObject<(() => void) | null>,
  onMove: (next: FloatingPosition) => void,
  onEnd: (last: FloatingPosition, size: FloatingSize, space: FloatingSize) => void,
  onCancel: () => void,
): void {
  const bar = barRef.current;
  const target = event.target;
  // Ignore portalled menus/popovers (which bubble through the React tree) and interactive controls inside the bar:
  // only the grip handle and non-interactive bar surface move it (after exceeding FLOATING_BAR_DRAG_THRESHOLD).
  if (
    event.button !== 0
    || event.isPrimary === false
    || !bar
    || !(target instanceof Element)
    || !bar.contains(target)
    || target.closest(INTERACTIVE_CONTROL)
  ) return;
  const room = bar.offsetParent as HTMLElement | null;
  if (!room) return;
  event.preventDefault();
  activeCleanup.current?.();
  const barRect = bar.getBoundingClientRect();
  const roomRect = room.getBoundingClientRect();
  const size = { width: barRect.width || bar.offsetWidth, height: barRect.height || bar.offsetHeight };
  const space = { width: room.clientWidth, height: room.clientHeight };
  const pointerId = event.pointerId;
  const origin = { x: event.clientX, y: event.clientY };
  const start = currentPosition ?? {
    x: Math.round(barRect.left - roomRect.left - room.clientLeft),
    y: Math.round(barRect.top - roomRect.top - room.clientTop),
  };
  let last = start;
  let moved = false;
  let captured = false;
  const detach = () => {
    window.removeEventListener("pointermove", move);
    window.removeEventListener("pointerup", finish);
    window.removeEventListener("pointercancel", cancel);
    if (captured && typeof bar.releasePointerCapture === "function" && bar.hasPointerCapture?.(pointerId)) {
      bar.releasePointerCapture(pointerId);
    }
    captured = false;
    if (activeCleanup.current === detach) activeCleanup.current = null;
  };
  const isOtherPointer = (pointerEvent: PointerEvent) =>
    pointerEvent.pointerId !== undefined && pointerId !== undefined && pointerEvent.pointerId !== pointerId;
  const move = (moveEvent: PointerEvent) => {
    if (isOtherPointer(moveEvent)) return;
    const dx = moveEvent.clientX - origin.x;
    const dy = moveEvent.clientY - origin.y;
    if (!moved) {
      if (Math.hypot(dx, dy) < FLOATING_BAR_DRAG_THRESHOLD) return;
      moved = true;
      if (typeof bar.setPointerCapture === "function" && Number.isFinite(pointerId)) {
        try {
          bar.setPointerCapture(pointerId);
          captured = true;
        } catch (err) {
          if (!(err instanceof DOMException)) throw err;
        }
      }
    }
    last = clampFloatingBar({ x: start.x + dx, y: start.y + dy }, size, space);
    onMove(last);
  };
  const finish = (upEvent: PointerEvent) => {
    if (isOtherPointer(upEvent)) return;
    detach();
    if (moved) onEnd(last, size, space);
    else onCancel();
  };
  const cancel = (cancelEvent: PointerEvent) => {
    if (isOtherPointer(cancelEvent)) return;
    detach();
    onCancel();
  };
  activeCleanup.current = detach;
  window.addEventListener("pointermove", move);
  window.addEventListener("pointerup", finish);
  window.addEventListener("pointercancel", cancel);
}

/** Manage drag-to-move and automatic ResizeObserver clamping for a pixel-positioned floating toolbar inside its offsetParent. */
export function useFloatingBarPosition({
  barRef,
  active,
  savedPosition,
  onCommit,
}: {
  barRef: RefObject<HTMLDivElement | null>;
  active: boolean;
  savedPosition: FloatingPosition | null;
  onCommit: (position: FloatingPosition) => void;
}) {
  const activeCleanup = useRef<(() => void) | null>(null);
  const onCommitRef = useRef(onCommit);
  onCommitRef.current = onCommit;
  const [moving, setMoving] = useState<FloatingPosition | null>(null);
  const [clamped, setClamped] = useState<FloatingPosition | null>(null);

  useEffect(() => () => {
    activeCleanup.current?.();
    activeCleanup.current = null;
  }, []);

  // Cancel any in-flight drag when the bar hides without unmounting (e.g. ReplayBar/FavoriteTools returning null).
  useEffect(() => {
    if (active) return;
    activeCleanup.current?.();
    activeCleanup.current = null;
    setMoving(null);
  }, [active]);

  // Re-clamp the rendered position whenever the host container or toolbar resizes so a dragged bar can never be
  // trapped off-screen under overflow: hidden, without dirtying the saved position.
  useEffect(() => {
    if (!active || savedPosition === null) {
      setClamped(null);
      return;
    }
    const bar = barRef.current;
    const room = bar?.offsetParent as HTMLElement | null;
    if (!bar || !room) {
      setClamped(null);
      return;
    }
    const reclamp = () => {
      const space = { width: room.clientWidth, height: room.clientHeight };
      const size = { width: bar.offsetWidth, height: bar.offsetHeight };
      if (space.width <= 0 || space.height <= 0 || size.width <= 0 || size.height <= 0) return;
      const next = clampFloatingBar(savedPosition, size, space);
      setClamped(prev => {
        if (next.x === savedPosition.x && next.y === savedPosition.y) return prev === null ? prev : null;
        if (prev && prev.x === next.x && prev.y === next.y) return prev;
        return next;
      });
    };
    reclamp();
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(reclamp) : null;
    observer?.observe(room);
    observer?.observe(bar);
    window.addEventListener("resize", reclamp);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", reclamp);
    };
  }, [barRef, active, savedPosition?.x, savedPosition?.y]);

  const position = moving ?? clamped ?? savedPosition;

  const startMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    beginFloatingBarDrag(
      event,
      barRef,
      position,
      activeCleanup,
      next => setMoving(next),
      last => {
        setMoving(null);
        if (savedPosition === null || last.x !== savedPosition.x || last.y !== savedPosition.y) {
          onCommitRef.current(last);
        }
      },
      () => setMoving(null),
    );
  };

  return { position, moving: moving !== null, startMove };
}

/** Manage drag-to-move with normalized [0..1] container-relative persistence so resizing the window,
    toggling sidebars, or splitting 1-pane <-> multi-pane preserves proportional placement without corner pinning. */
export function useRelativeFloatingBarPosition({
  barRef,
  active,
  savedPosition,
  onCommit,
}: {
  barRef: RefObject<HTMLDivElement | null>;
  active: boolean;
  savedPosition: NormalizedFloatingPosition | null;
  onCommit: (position: NormalizedFloatingPosition) => void;
}) {
  const activeCleanup = useRef<(() => void) | null>(null);
  const onCommitRef = useRef(onCommit);
  onCommitRef.current = onCommit;
  const [moving, setMoving] = useState<FloatingPosition | null>(null);
  const [resolved, setResolved] = useState<FloatingPosition | null>(null);

  useEffect(() => () => {
    activeCleanup.current?.();
    activeCleanup.current = null;
  }, []);

  useEffect(() => {
    if (active) return;
    activeCleanup.current?.();
    activeCleanup.current = null;
    setMoving(null);
  }, [active]);

  useLayoutEffect(() => {
    if (!active || savedPosition === null) {
      setResolved(null);
      return;
    }
    const bar = barRef.current;
    const room = bar?.offsetParent as HTMLElement | null;
    if (!bar || !room) {
      setResolved(null);
      return;
    }
    const project = () => {
      const space = { width: room.clientWidth, height: room.clientHeight };
      const size = { width: bar.offsetWidth, height: bar.offsetHeight };
      if (space.width <= 0 || space.height <= 0 || size.width <= 0 || size.height <= 0) return;
      const next = fromNormalizedFloatingPosition(savedPosition, size, space);
      setResolved(prev => (prev && prev.x === next.x && prev.y === next.y ? prev : next));
    };
    project();
    const observer = typeof ResizeObserver === "function" ? new ResizeObserver(project) : null;
    observer?.observe(room);
    observer?.observe(bar);
    window.addEventListener("resize", project);
    return () => {
      observer?.disconnect();
      window.removeEventListener("resize", project);
    };
  }, [barRef, active, savedPosition?.rx, savedPosition?.ry]);

  const position = moving ?? resolved;

  const startMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    beginFloatingBarDrag(
      event,
      barRef,
      position,
      activeCleanup,
      next => setMoving(next),
      (last, size, space) => {
        const normalized = toNormalizedFloatingPosition(last, size, space);
        setResolved(last);
        setMoving(null);
        if (
          savedPosition === null
          || Math.abs(normalized.rx - savedPosition.rx) > 1e-4
          || Math.abs(normalized.ry - savedPosition.ry) > 1e-4
        ) {
          onCommitRef.current(normalized);
        }
      },
      () => setMoving(null),
    );
  };

  return { position, moving: moving !== null, startMove };
}
