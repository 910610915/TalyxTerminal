import type { PanelUi } from "../store";
type Panes = Pick<PanelUi, "rightPanel" | "dom" | "bottomPanel">;
type Key = keyof Panes;

// Only navigate tool panes. A return must never run chart undo or change linked symbols.
export class ChartPaneTrail {
  private state: Panes = {rightPanel: null, dom: false, bottomPanel: null};
  private stack: {key:Key; patch:Partial<Panes>}[] = [];

  visit(next: Panes) {
    for (const key of ["rightPanel", "dom", "bottomPanel"] as const) {
      if (next[key] === this.state[key]) continue;
      if (!next[key]) this.stack = this.stack.filter(item => item.key !== key);
      else this.stack.push({key, patch: {[key]: this.state[key]}});
    }
    if (this.stack.length > 40) this.stack.splice(0, this.stack.length - 40);
    this.state = next;
  }

  back(): Partial<Panes> | undefined {
    const patch = this.stack.pop()?.patch;
    if (patch) this.state = {...this.state, ...patch};
    else if (this.state.rightPanel) return {rightPanel:null};
    else if (this.state.dom) return {dom:false};
    else if (this.state.bottomPanel) return {bottomPanel:null};
    return patch;
  }
}
