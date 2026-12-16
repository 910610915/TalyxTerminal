import { useEffect, useLayoutEffect, useRef } from "react";
import type { WorkspaceState } from "./workspaceChanges";

// A frame owns its own history. Activating a previous sheet must not push the one just left.
export class PanelTrail {
  private active: string | null = null;
  private ids: string[] = [];

  visit(id: string | null, open: Set<string>) {
    this.ids = this.ids.filter(key => open.has(key));
    if (id === this.active) return;
    if (this.active && open.has(this.active)) this.ids.push(this.active);
    if (this.ids.length > 50) this.ids.shift();
    this.active = id;
  }

  back() {
    while (this.ids.length) {
      const id = this.ids.pop()!;
      if (id !== this.active) return this.active = id;
    }
    return null;
  }
}

export function useWorkspaceBack(workspace: WorkspaceState | null, activate: (id: string) => void, home: () => void) {
  const trail = useRef(new PanelTrail());
  const active = workspace?.activePanelId;
  useLayoutEffect(() => {
    if (workspace) trail.current.visit(workspace.activePanelId, new Set(workspace.panels.map(p => p.id)));
  }, [active, workspace?.panels]);

  const back = () => {
    // The active module gets first refusal. Never replay opaque module data or undo edits.
    if (active && !window.dispatchEvent(new CustomEvent("talyx:panel-back", {cancelable: true, detail: active}))) return;
    const previous = trail.current.back();
    if (previous) activate(previous);
    else home();
  };
  useBackShortcut(back);
  return back;
}

export function useBackShortcut(back: (() => void) | undefined) {
  useEffect(() => {
    if (!back) return;
    const key = (e: KeyboardEvent) => {
      if (e.defaultPrevented || !e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.key !== "ArrowLeft") return;
      if (e.target instanceof Element && e.target.closest("input,textarea,select,[contenteditable=true],[role=textbox],.monaco-editor")) return;
      if (Array.from(document.querySelectorAll('[role="dialog"],[role="alertdialog"],[role="menu"],[role="listbox"]'))
        .some(element => element.getClientRects().length > 0)) return;
      e.preventDefault();
      if (!e.repeat) back();
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [back]);
}
