import { describe, expect, it, vi } from "vitest";
import type { ModuleContext } from "@talyx/sdk";
import { acceptQuantTarget } from "./module";
import type { PanelHost, ShellHandle } from "./QuantShell";

function makeHost(overrides?: Partial<PanelHost>): PanelHost {
  return {
    module: {} as ModuleContext,
    flush: { current: null },
    leave: { reason: "detach", confirmed: false, guard: null },
    detached: new Map(),
    ...overrides,
  };
}

describe("quant.workspace acceptTarget", () => {
  it("returns false when panel has unsaved edits (flush returns non-true) without overwriting draft", () => {
    const navigate = vi.fn();
    const handle: ShellHandle = { navigate };
    const host = makeHost({
      flush: { current: () => Promise.resolve(true) },
    });

    expect(acceptQuantTarget(host, handle, "object:str_123")).toBe(false);
    expect(navigate).not.toHaveBeenCalled();

    const hostFalse = makeHost({
      flush: { current: () => false },
    });
    expect(acceptQuantTarget(hostFalse, handle, "object:str_123")).toBe(false);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("returns false when notebook has running cells (leave.guard returns confirm/block)", () => {
    const navigate = vi.fn();
    const handle: ShellHandle = { navigate };
    const host = makeHost({
      leave: {
        reason: "detach",
        confirmed: false,
        guard: () => ({ decision: "confirm", message: "Cell is running" }),
      },
    });

    expect(acceptQuantTarget(host, handle, "object:sig_999")).toBe(false);
    expect(navigate).not.toHaveBeenCalled();
  });

  it("navigates in place for object:<id> and packages when clean", () => {
    const navigate = vi.fn();
    const handle: ShellHandle = { navigate };
    const host = makeHost({
      flush: { current: () => true },
      leave: { reason: "detach", confirmed: false, guard: () => ({ decision: "allow" }) },
    });

    expect(acceptQuantTarget(host, handle, "object:str_abc")).toBe(true);
    expect(navigate).toHaveBeenLastCalledWith({ objectId: "str_abc" });

    expect(acceptQuantTarget(host, handle, "packages")).toBe(true);
    expect(navigate).toHaveBeenLastCalledWith({ packages: true });
  });
});
