/* Chart's mouse-wheel speed (Chart setting `wheelZoomSensitivity`, Settings → Chart): reads it via the typed platform
   client for the current workspace and follows settings changes without a reload. */
import { Platform, type ModuleContext } from "@talyx/sdk";
import { DEFAULT_WHEEL_ZOOM, clampWheelZoom } from "../engine/chartViewScale";

function isSettingsChange(value: unknown): value is Platform.SettingsChange {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Record<string, unknown>;
  return typeof candidate.module === "string"
    && typeof candidate.workspaceId === "string"
    && Array.isArray(candidate.keys);
}

/** Read the workspace's wheel zoom sensitivity, falling back to Chart's default (1.0). */
export async function readWheelZoom(ctx: ModuleContext, workspaceId: string): Promise<number> {
  try {
    const answer = await Platform.createClient(ctx)["settings.read"]({
      module: "chart",
      workspaceId,
      keys: ["wheelZoomSensitivity"],
    });
    const raw = answer.values?.wheelZoomSensitivity?.value;
    return typeof raw === "number" ? clampWheelZoom(raw) : DEFAULT_WHEEL_ZOOM;
  } catch {
    return DEFAULT_WHEEL_ZOOM;
  }
}

/** Read wheelZoomSensitivity now and whenever the setting changes; returns an unsubscribe callback. */
export function watchWheelZoom(ctx: ModuleContext, apply: (value: number) => void): () => void {
  let live = true;
  let close: (() => void) | null = null;
  let requestId = 0;
  const workspaceId = ctx.workspace.identity.get()?.workspaceId ?? "global";

  const load = () => {
    const seq = ++requestId;
    void readWheelZoom(ctx, workspaceId).then(value => {
      if (!live || seq !== requestId) return;
      apply(value);
    });
  };

  load();
  void ctx.streams.subscribe("platform.settings.changes", {}, item => {
    if (!isSettingsChange(item) || item.module !== "chart") return;
    if (item.workspaceId !== workspaceId && item.workspaceId !== "global") return;
    if (!item.keys.includes("wheelZoomSensitivity")) return;
    load();
  }).then(subscription => {
    if (!live) {
      void subscription.close();
      return;
    }
    close = () => { void subscription.close(); };
  }, () => undefined);

  return () => {
    live = false;
    close?.();
  };
}
