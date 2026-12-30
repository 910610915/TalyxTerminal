import { t } from "./i18n";
import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { TxToastProvider, useTxToast, type Json } from "@talyx/sdk";
import type { Platform } from "@talyx/sdk";
import type { WorkspaceState } from "./workspaceChanges";
import { WorkspaceCloseFlow, type WorkspaceCloseHandle } from "./WorkspaceCloseFlow";
import { InAppNotificationBanner } from "./InAppNotificationBanner";
import { WorkspaceDragProxy } from "./workspaceDragProxy";
import { WorkspaceWindowController } from "./workspaceWindowController";
type OpenRecord = Platform.OpenRecord;

/* The home window holds one frame (an iframe) per open workspace it shows; frames ask it to open, select, close and
   so on (`workspaceWindowCommand`), and it answers with the open workspaces. */

/** An open workspace as the Host lists it; `presentation` is what its frame keeps there (its unsaved state). */
export type OpenWorkspace = Omit<OpenRecord, "presentation"> & { presentation?: WorkspaceState | null };
/** Where a notification leads: a panel of its sender, in a workspace. */
export interface PanelNavigation { workspaceId: string; panel: string; state: Json }
/** Generic module panel target routed into a workspace frame. */
export interface WorkspaceOpenTarget { module: string; panelType: string; objectId: string }
/** Generic toast notice displayed inside a visible workspace frame (zero hardcoded module names). */
export interface WorkspaceToastNotice {
  message: string;
  tone?: "info" | "failed";
  actionLabel?: string | null;
  actionTarget?: WorkspaceOpenTarget | null;
}
/** What the home window asks of a frame. */
export type FrameRequest = {
  workspaceAction?: "status" | "save" | "save-derived";
  name?: string;
  notificationNavigation?: PanelNavigation;
  openTarget?: WorkspaceOpenTarget;
  showToast?: WorkspaceToastNotice;
  stash?: boolean;
  flush?: boolean;
};
export type Command = { kind: "open"; snapshotId: string | null; name: string; presentation: WorkspaceState | null }
  | { kind: "select" | "new-window" | "close" | "detach"; id: string }
  | { kind: "reorder"; workspaceIds: string[] }
  | { kind: "open-target"; workspaceId: string; target: WorkspaceOpenTarget; notice?: WorkspaceToastNotice | null }
  | { kind: "show-toast"; workspaceId: string; toast: WorkspaceToastNotice }
  | { kind: "ready"; id: string }
  | { kind: "failed"; id: string; reason?: string }
  | { kind: "dirty"; id: string; dirty: boolean }
  | { kind: "home" | "list" | "changed" };
export const workspaceWindowChannel = "talyx-workspace-window";
export const workspaceFrameId = () => new URL(location.href).searchParams.get("workspaceFrame") === "1"
  ? new URL(location.href).searchParams.get("workspaceId") : null;

/** From a frame (or the home window itself): run a command in the home window; answers with the open workspaces. */
export function workspaceWindowCommand(command: Command): Promise<OpenWorkspace[]> {
  const requestId = crypto.randomUUID();
  return new Promise((resolve, reject) => {
    const receive = (event: MessageEvent) => {
      if (event.origin !== location.origin || event.source !== window.parent || event.data?.channel !== workspaceWindowChannel || event.data.command || event.data.requestId !== requestId) return;
      window.removeEventListener("message", receive);
      if (event.data.error) reject(new Error(event.data.error));
      else resolve(event.data.opened);
    };
    window.addEventListener("message", receive);
    window.parent.postMessage({ channel: workspaceWindowChannel, requestId, command }, location.origin);
  });
}

export function WorkspaceWindows({ home }: { home: ReactNode }) {
  return <TxToastProvider><WorkspaceWindowsBody home={home} /></TxToastProvider>;
}

function WorkspaceIframe({ id, name, active, controller, onFrameElement }: {
  id: string;
  name: string;
  active: boolean;
  controller: WorkspaceWindowController;
  onFrameElement: (id: string, frame: HTMLIFrameElement | null) => void;
}) {
  const [src] = useState(() => {
    const url = new URL(location.href);
    url.searchParams.set("workspaceId", id);
    url.searchParams.set("workspaceFrame", "1");
    url.hash = "";
    return url.href;
  });
  const setFrame = useCallback((frame: HTMLIFrameElement | null) => {
    controller.frame(id, frame);
    onFrameElement(id, frame);
  }, [controller, id, onFrameElement]);
  const onError = useCallback(() => controller.frameFailed(id), [controller, id]);
  return <iframe ref={setFrame} onError={onError}
    data-workspace-id={id} title={t("Workspace {name}", { name })}
    src={src} style={{ display: active ? "block" : "none", width: "100%", height: "calc(100dvh / var(--tx-ui-scale, 1))", border: 0 }} />;
}

function WorkspaceWindowsBody({ home }: { home: ReactNode }) {
  const toast = useTxToast();
  const [view, setView] = useState<{ opened: OpenWorkspace[]; owned: string[]; active: string | null }>({ opened: [], owned: [], active: null });
  const framesRef = useRef(new Map<string, HTMLIFrameElement>());
  const [, bumpFrames] = useState(0);
  const handleFrameElement = useCallback((id: string, frame: HTMLIFrameElement | null) => {
    const prev = framesRef.current.get(id) ?? null;
    if (prev === frame) return;
    if (frame) framesRef.current.set(id, frame);
    else framesRef.current.delete(id);
    bumpFrames(count => count + 1);
  }, []);
  const closeFlow = useRef<WorkspaceCloseHandle>(null);
  const [controller] = useState(() => new WorkspaceWindowController({
    show: setView, close: id => closeFlow.current!.close(id),
    fail: (message, retry) => toast({ id: "workspace-error", title: message, tone: "failed",
      ...(retry ? { duration: Infinity, action: { label: t("Retry"), onClick: retry } } : {}) }),
  }));
  useEffect(() => controller.start(), [controller]);
  const activeFrame = view.active ? (framesRef.current.get(view.active) ?? null) : null;
  return <>
    <WorkspaceCloseFlow ref={closeFlow} onClosing={id => controller.removeFrame(id)} onClosed={() => controller.refresh().then(() => undefined)}
      onError={reason => controller.fail(reason)}
      onWorkspaceAction={(id, action, name, options) => controller.request(
        id,
        action === "flush" ? { flush: true } : { workspaceAction: action, ...(name ? { name } : {}) },
        options,
      )} />
    <InAppNotificationBanner onNavigate={target => void controller.navigate(target).catch(reason => controller.fail(reason))} />
    <WorkspaceDragProxy frame={activeFrame} />
    <div hidden={view.active !== null}>{home}</div>
    {view.owned.map(id => (
      <WorkspaceIframe
        key={id}
        id={id}
        name={view.opened.find(item => item.workspaceId === id)?.name ?? t("Untitled")}
        active={view.active === id}
        controller={controller}
        onFrameElement={handleFrameElement}
      />
    ))}
  </>;
}
