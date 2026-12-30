// Optional drawing synchronization capability. Consumers keep their own layout and history.
export type SketchTool = "hline" | "vline" | "trendline" | "ray" | "arrow" | "rect" | "fib";
export type Sketch = {
  id: string; tool: SketchTool; points: {time: number; price: number}[];
  sync?: "layout" | null;
};
export interface SketchHost {
  element: HTMLElement;
  attach(primitive: unknown): () => void;
  commit(item: Sketch | null, id: string): void;
  select(id: string | null): void;
  done(): void;
  sync(): boolean;
}
export type SketchBinding = {
  show(items: Sketch[]): void;
  arm(tool: SketchTool | null): void;
  bars(data: readonly (readonly number[])[], step: number): void;
  dispose(): void;
};
type Provider = (host: SketchHost) => SketchBinding;
const providers = new Set<Provider>();
const listeners = new Set<() => void>();
export function provideSketches(provider: Provider) {
  providers.add(provider);
  listeners.forEach(fn => fn());
  return () => { providers.delete(provider); listeners.forEach(fn => fn()); };
}
export const sketchProvider = (): Provider | undefined => providers.values().next().value;
export function watchSketches(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
