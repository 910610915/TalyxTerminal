/* Shared positioning, drag-to-move, and resize-clamping helper for chart floating toolbars
   (FavoriteTools palette and ReplayBar). */
import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent, type RefObject } from "react";

export interface FloatingPosition {
  x: number;
  y: number;
}

export interface FloatingSize {
  width: number;
  height: number;
}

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

const INTERACTIVE_CONTROL = "button, a, input, select, textarea, [role=menuitem], [role=menu]";

/** Manage drag-to-move and automatic ResizeObserver clamping for a floating toolbar inside its offsetParent. */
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
    const bar = barRef.current;
    const target = event.target;
    // Ignore portalled menus/popovers (which bubble through the React tree) and interactive controls inside the bar:
    // only the grip handle and bar background move it.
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
    const start = position ?? {
      x: Math.round(barRect.left - roomRect.left - room.clientLeft),
      y: Math.round(barRect.top - roomRect.top - room.clientTop),
    };
    let last = start;
    let moved = false;
    const detach = () => {
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", cancel);
      if (activeCleanup.current === detach) activeCleanup.current = null;
    };
    const isOtherPointer = (pointerEvent: PointerEvent) =>
      pointerEvent.pointerId !== undefined && pointerId !== undefined && pointerEvent.pointerId !== pointerId;
    const move = (moveEvent: PointerEvent) => {
      if (isOtherPointer(moveEvent)) return;
      const dx = moveEvent.clientX - origin.x;
      const dy = moveEvent.clientY - origin.y;
      if (!moved && dx === 0 && dy === 0) return;
      moved = true;
      last = clampFloatingBar({ x: start.x + dx, y: start.y + dy }, size, space);
      setMoving(last);
    };
    const finish = (upEvent: PointerEvent) => {
      if (isOtherPointer(upEvent)) return;
      detach();
      setMoving(null);
      if (moved && (savedPosition === null || last.x !== savedPosition.x || last.y !== savedPosition.y)) {
        onCommitRef.current(last);
      }
    };
    const cancel = (cancelEvent: PointerEvent) => {
      if (isOtherPointer(cancelEvent)) return;
      detach();
      setMoving(null);
    };
    activeCleanup.current = detach;
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", cancel);
  };

  return { position, moving: moving !== null, startMove };
}
