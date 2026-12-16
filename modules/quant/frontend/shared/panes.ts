import { useEffect, useLayoutEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import type { ShellState } from "../QuantShell";

type Pane = "setup" | "code" | "runs";

export interface PaneLayoutInput {
  width: number;
  setupWidth: number;
  codeRatio: number;
  side: ShellState["side"];
  view: ShellState["view"];
  mode?: string;
  preferred: "code" | "setup" | null;
  editorHidden: boolean;
}

export function computePaneLayout(input: PaneLayoutInput) {
  const configured = input.side ?? "setup";
  const wantsSetup = input.mode !== undefined
    ? configured !== "none"
    : configured === "setup" || configured === "both";
  const wantsCode = input.mode !== undefined
    ? input.mode === "code" && !input.editorHidden
    : configured === "code" || configured === "both";
  const overlay = input.width > 0 && input.width < 700;
  const fitsBoth = input.width - input.setupWidth - Math.max(280, input.codeRatio * input.width) >= 460;
  const first = input.preferred ?? (wantsCode ? "code" : "setup");
  const work = input.view !== "results";
  const setupOpen = work && wantsSetup && (!overlay || input.preferred === "setup") && (!wantsCode || fitsBoth || first === "setup");
  const codeOpen = work && wantsCode && (!overlay || input.preferred === "code") && (!wantsSetup || fitsBoth || first === "code");
  return {wantsSetup, wantsCode, overlay, fitsBoth, setupOpen, codeOpen};
}

export function nextPreferredAfterToggle(pane: "setup" | "code", open: boolean, overlay: boolean): "setup" | "code" | null {
  if (open) return pane;
  if (overlay) return null;
  return pane === "setup" ? "code" : "setup";
}

export function usePanes(state: ShellState, update: (value: Partial<ShellState>) => void, mode?: string) {
  const deskRef = useRef<HTMLDivElement>(null);
  const centerRef = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState<Partial<Record<Pane, number>> | null>(null);
  const [width, setWidth] = useState(0);
  useLayoutEffect(() => {
    const node = deskRef.current;
    if (!node) return;
    const observer = new ResizeObserver(() => setWidth(node.clientWidth));
    observer.observe(node);
    setWidth(node.clientWidth);
    return () => observer.disconnect();
  }, []);

  // Keep the wide layout and its drag sizes intact when folding a split panel.
  const [preferred, setPreferred] = useState<"code" | "setup" | null>(null);
  const [editorHidden, setEditorHidden] = useState(false);
  const setupWidth = dragging?.setup ?? state.setupWidth ?? 300;
  const codeRatio = dragging?.code ?? state.sideSize ?? .36;
  const {wantsSetup, wantsCode, overlay, setupOpen, codeOpen} = computePaneLayout({
    width, setupWidth, codeRatio, side: state.side, view: state.view, mode, preferred, editorHidden,
  });
  const wasOverlay = useRef(false);
  useEffect(() => {
    if (overlay && !wasOverlay.current) setPreferred(null);
    wasOverlay.current = overlay;
  }, [overlay]);
  useEffect(() => {
    const narrow = (deskRef.current?.clientWidth ?? 0) > 0 && (deskRef.current?.clientWidth ?? 0) < 700;
    setPreferred(mode === "code" && !narrow ? "code" : null);
    setEditorHidden(false);
  }, [mode]);
  const showSetup = (open: boolean) => {
    setPreferred(nextPreferredAfterToggle("setup", open, overlay));
    update({view: "work", side: mode === undefined && wantsCode ? (open ? "both" : "code") : (open ? "setup" : "none")});
  };
  const showCode = (open: boolean) => {
    setPreferred(nextPreferredAfterToggle("code", open, overlay));
    if (mode !== undefined) setEditorHidden(!open);
    else update({view: "work", side: wantsSetup ? (open ? "both" : "setup") : (open ? "code" : "none")});
  };
  const drag = (key: Pane) => (event: ReactPointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    const box = (key === "runs" ? centerRef : deskRef).current!.getBoundingClientRect();
    const target = event.currentTarget;
    const id = event.pointerId;
    let value: number | undefined;
    const move = (point: PointerEvent) => {
      if (point.pointerId !== id) return;
      if (key === "setup") value = Math.round(Math.max(240, Math.min(440, point.clientX - box.left)));
      if (key === "code") value = Math.max(.22, Math.min(.6, (box.right - point.clientX) / box.width));
      if (key === "runs") value = Math.round(Math.max(120, Math.min(box.height - 160, box.bottom - point.clientY)));
      setDragging({[key]: value});
    };
    const end = (point: PointerEvent) => {
      if (point.pointerId !== id) return;
      target.removeEventListener("pointermove", move);
      target.removeEventListener("pointerup", end);
      target.removeEventListener("lostpointercapture", end);
      if (point.type === "pointerup" && value !== undefined) {
        const field = {setup: "setupWidth", code: "sideSize", runs: "bottom"}[key];
        update({[field]: value});
      }
      setDragging(null);
    };
    target.setPointerCapture(id);
    target.addEventListener("pointermove", move);
    target.addEventListener("pointerup", end);
    target.addEventListener("lostpointercapture", end);
  };
  return {deskRef, centerRef, dragging, setupWidth, codeRatio, overlay,
    setupOpen, codeOpen, showSetup, showCode, runsHeight: state.bottom ?? 220,
    dragSetup: drag("setup"), dragCode: drag("code"), dragRuns: drag("runs")};
}
