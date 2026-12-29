import { ModuleIcon } from "./ModuleIcon";
import { modulePreviewUrl, useIsLightTheme } from "./modulePreview";
import { moduleName, type LayoutTile } from "./workspaceSummary";

export interface GroupedPane {
  x: number;
  y: number;
  w: number;
  h: number;
  stack: string[];
  active: string;
}

/** Group normalized LayoutSummary tiles sharing the same pane rect; active tab is always last in `stack`. */
export function groupPaneTiles(tiles: readonly LayoutTile[] | null | undefined): GroupedPane[] {
  if (!tiles?.length) return [];
  const map = new Map<string, { x: number; y: number; w: number; h: number; stack: string[] }>();
  for (const tile of tiles) {
    const key = `${tile.x},${tile.y},${tile.w},${tile.h}`;
    let pane = map.get(key);
    if (!pane) {
      pane = { x: tile.x, y: tile.y, w: tile.w, h: tile.h, stack: [] };
      map.set(key, pane);
    }
    pane.stack.push(tile.module);
  }
  return [...map.values()].map(pane => ({ ...pane, active: pane.stack[pane.stack.length - 1] }));
}

function estimateLabelWidth(text: string): number {
  let width = 0;
  for (const ch of text) {
    width += ch.charCodeAt(0) > 0x2e7f ? 10.5 : 6.2;
  }
  return Math.min(width, 92);
}

/** Choose which tabs fit in a single miniature tab bar row without awkward mid-word clipping; extras fold into `+N`. */
export function visiblePaneTabs(
  tabOrder: readonly string[],
  paneWidthRatio: number,
  labelOf: (moduleId: string) => string = moduleName,
): { shown: string[]; overflow: number } {
  if (tabOrder.length <= 1) return { shown: [...tabOrder], overflow: 0 };
  const budgetPx = Math.max(84, Math.round(paneWidthRatio * 500) - 10);
  const gapPx = 2;
  const pillPx = 26;
  const shown: string[] = [tabOrder[0]];
  let usedPx = 22 + estimateLabelWidth(labelOf(tabOrder[0]));

  for (let i = 1; i < tabOrder.length; i += 1) {
    const id = tabOrder[i];
    const tabPx = 22 + estimateLabelWidth(labelOf(id));
    const remainingAfter = tabOrder.length - 1 - i;
    const needed = usedPx + gapPx + tabPx + (remainingAfter > 0 ? gapPx + pillPx : 0);
    if (needed <= budgetPx) {
      shown.push(id);
      usedPx += gapPx + tabPx;
    } else {
      return { shown, overflow: tabOrder.length - shown.length };
    }
  }
  return { shown, overflow: 0 };
}

/** Real-time synthesized workspace preview composed from `SavedInfo.summary.tiles` and theme-matched module previews. */
export function SynthesizedWorkspacePreview({
  tiles,
  mode,
}: {
  tiles: readonly LayoutTile[] | null | undefined;
  mode: "hero" | "thumb";
}) {
  const light = useIsLightTheme();
  const panes = groupPaneTiles(tiles);
  if (!panes.length) return null;

  return (
    <span className="talyx-synth-ws" aria-hidden="true">
      {panes.map((pane, index) => {
        const left = pane.x > 0 ? 1 : 0;
        const top = pane.y > 0 ? 1 : 0;
        const { src, darkOnly } = modulePreviewUrl(pane.active, light);
        const stackedOthers = pane.stack.slice(0, -1);
        const tabOrder = [pane.active, ...stackedOthers];
        const { shown, overflow } = mode === "hero"
          ? visiblePaneTabs(tabOrder, pane.w, moduleName)
          : { shown: [], overflow: 0 };

        return (
          <span
            key={index}
            className="talyx-synth-pane"
            style={{
              left: `calc(${pane.x * 100}% + ${left}px)`,
              top: `calc(${pane.y * 100}% + ${top}px)`,
              width: `calc(${pane.w * 100}% - ${left}px)`,
              height: `calc(${pane.h * 100}% - ${top}px)`,
            }}
          >
            {mode === "hero" && (
              <span className="talyx-synth-tabs">
                {shown.map((moduleId, tabIndex) => (
                  <span
                    key={`${moduleId}-${tabIndex}`}
                    className="talyx-synth-tab"
                    data-active={tabIndex === 0 ? "true" : "false"}
                  >
                    <ModuleIcon module={moduleId} />
                    <span>{moduleName(moduleId)}</span>
                  </span>
                ))}
                {overflow > 0 && <span className="talyx-synth-tab-more">+{overflow}</span>}
              </span>
            )}
            <span className={`talyx-synth-body${darkOnly ? " cm-shot-framed" : ""}`}>
              {src
                ? <img src={src} alt="" />
                : <span className="talyx-synth-fallback"><ModuleIcon module={pane.active} /></span>}
              {mode === "thumb" && pane.stack.length > 1 && (
                <span className="talyx-synth-stack-pill">+{pane.stack.length - 1}</span>
              )}
            </span>
          </span>
        );
      })}
    </span>
  );
}
