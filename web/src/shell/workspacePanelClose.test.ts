import { afterEach, expect, it, vi } from "vitest";
import type { FrontendKernel } from "../kernel/registry";
import type { WorkspaceState } from "./workspaceChanges";

const { kernel } = vi.hoisted(() => ({ kernel: { panels: new Map(), shell: undefined } }));
vi.mock("../kernel/runtime", () => ({ platformRuntime: () => ({ kernel }) }));
vi.mock("react", async original => ({
  ...await original<typeof import("react")>(),
  useState: () => [null, vi.fn()], useRef: () => ({ current: null }),
  useEffect: (effect: () => void) => effect(), useCallback: (fn: unknown) => fn,
}));

afterEach(() => vi.unstubAllGlobals());

it("public panel close rejects block and unforced confirm with conflict without calling window.confirm, and allows forced confirm", async () => {
  vi.stubGlobal("location", { href: "http://localhost/" });
  const confirmSpy = vi.fn(() => false);
  vi.stubGlobal("window", { confirm: confirmSpy });
  const { useFramePanels } = await import("./workspaceFramePanels");
  const ref = { sessionId: "s", panelId: "p", mountId: "m" };
  const commit = vi.fn();

  kernel.panels.set("p", { ref, instance: { prepareLeave: () => ({ decision: "block", message: "Busy" }) } });
  useFramePanels({ current: null as WorkspaceState | null }, commit, true, vi.fn());
  let shell = (kernel as unknown as FrontendKernel).shell!;
  await expect(shell.close(ref)).rejects.toMatchObject({ code: "conflict", message: "Busy" });
  await expect(shell.close(ref, { force: true })).rejects.toMatchObject({ code: "conflict", message: "Busy" });
  expect(commit).not.toHaveBeenCalled();

  kernel.panels.set("p", { ref, instance: { prepareLeave: () => ({ decision: "confirm", message: "Unsaved draft" }) } });
  useFramePanels({ current: null as WorkspaceState | null }, commit, true, vi.fn());
  shell = (kernel as unknown as FrontendKernel).shell!;
  await expect(shell.close(ref)).rejects.toMatchObject({ code: "conflict", message: "Unsaved draft" });
  expect(confirmSpy).not.toHaveBeenCalled();
  expect(commit).not.toHaveBeenCalled();

  await expect(shell.close(ref, { force: true })).resolves.toBeUndefined();
  expect(commit).toHaveBeenCalledOnce();
  expect(confirmSpy).not.toHaveBeenCalled();
});
