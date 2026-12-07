export interface PaneRect { top: number; height: number }

/** Pane rows are resized by the chart engine independently of the chart's outer element. */
export class PaneLayout {
  private rows = new Map<string, HTMLElement>();
  private readonly observer = new ResizeObserver(() => this.changed(this.positions()));

  constructor(private readonly element: HTMLElement, private readonly changed: (rects: Map<string, PaneRect>) => void) {}

  set(rows: Map<string, HTMLElement>): void {
    const prevKeys = [...this.rows.keys()];
    const nextKeys = [...rows.keys()];
    if (
      prevKeys.length === nextKeys.length
      && nextKeys.every((id, index) => prevKeys[index] === id && this.rows.get(id) === rows.get(id))
    ) return;
    this.observer.disconnect();
    this.rows = rows;
    for (const row of rows.values()) this.observer.observe(row);
    this.changed(this.positions());
  }

  private positions(): Map<string, PaneRect> {
    const top = this.element.getBoundingClientRect().top;
    return new Map([...this.rows].map(([id, row]) => {
      const rect = row.getBoundingClientRect();
      return [id, { top: rect.top - top, height: rect.height }];
    }));
  }

  dispose(): void { this.observer.disconnect(); }
}
