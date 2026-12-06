import { isHomeModule } from "./homeModules";
import { layoutSummary } from "./dockLayout";
import type { OpenWorkspace } from "./workspaceWindows";
import type { SavedWorkspace } from "./savedWorkspaces";
import type { LayoutTile } from "./workspaceSummary";
import { t } from "./i18n";

export interface WorkspaceEntry {
  workspaceId: string;
  name: string;
  saved: SavedWorkspace | null;
  open: boolean;
  tiles: LayoutTile[] | null;
}

export function workspaceEntries(saved: SavedWorkspace[], opened: OpenWorkspace[]): WorkspaceEntry[] {
  const rows = new Map<string, WorkspaceEntry>();
  for (const item of saved) {
    if (!isHomeModule(item.workspaceId)) rows.set(item.workspaceId, { workspaceId: item.workspaceId, name: item.name,
      saved: item, open: false, tiles: item.summary?.tiles ?? null });
  }
  for (const record of opened) {
    if (isHomeModule(record.workspaceId)) continue;
    const prior = rows.get(record.workspaceId);
    const state = record.presentation;
    let tiles = prior?.tiles ?? null;
    if (state?.dockLayout && Array.isArray(state.panels)) {
      const owners = new Map(state.panels.map(panel => [panel.id, panel.kind.slice("module:".length)]));
      tiles = layoutSummary(state.dockLayout, id => owners.get(id) ?? "platform").tiles;
    }
    rows.set(record.workspaceId, { workspaceId: record.workspaceId, name: record.name ?? prior?.name ?? t("Untitled"),
      saved: prior?.saved ?? null, open: true, tiles });
  }
  return [...rows.values()];
}
