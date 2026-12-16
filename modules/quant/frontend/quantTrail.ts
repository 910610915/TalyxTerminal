import type { ShellState } from "./QuantShell";

// Remember destinations, not every scroll, filter, pane drag, parameter edit or automatic run refresh.
export function pageKey(s: ShellState) {
  if (s.packages) return "packages";
  if (s.objects) return "objects";
  if (s.library) return "library";
  if (s.objectId) return s.objectId + "/" + (s.view ?? "work");
  return s.runId ? "report/" + s.runId : "home";
}

export class QuantTrail {
  private pages: ShellState[] = [];
  private initial = true;

  visit(from: ShellState, to: ShellState) {
    if (pageKey(from) === pageKey(to)) return;
    this.initial = false;
    this.pages.push({...from});
    if (this.pages.length > 40) this.pages.shift();
  }

  forget(id: string) {
    this.pages = this.pages.filter(page => page.objectId !== id && page.from !== id);
  }

  previous(from: ShellState) {
    const page = this.pages.at(-1);
    // A restored workspace does not have an in-memory trail, but its report chapter is saved.
    if (this.initial && !page && from.objectId && from.view === "work" && from.section && ["log", "trades", "rebalances"].includes(from.tab ?? "")) {
      return {...from, view: "results" as const};
    }
    return page;
  }

  pop(from: ShellState) {
    const page = this.previous(from);
    this.initial = false;
    this.pages.pop();
    if (!page) return {};
    if (!page.objectId || page.objectId !== from.objectId) return page;
    // Keep the current editing layout and sweep settings. Restore only browsing fields.
    return {...from, view: page.view, tab: page.tab, section: page.section, runId: page.runId,
      runCell: page.runCell, compareRunId: page.compareRunId};
  }
}
