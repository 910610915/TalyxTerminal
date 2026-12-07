import { afterEach, describe, expect, it, vi } from "vitest";
import {
  clearFrontendErrors,
  installWindowErrorDiagnostics,
  readFrontendErrors,
  reportFrontendError,
  type FrontendDiagnosticsHandle,
} from "./applicationErrorDiagnostics";

afterEach(() => {
  clearFrontendErrors();
  vi.restoreAllMocks();
});

describe("applicationErrorDiagnostics", () => {
  it("records bounded frontend error entries and exposes read/clear on the installed target", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const listeners = new Map<string, (event: unknown) => void>();
    const fakeWindow = {
      addEventListener(type: string, listener: (event: unknown) => void) {
        listeners.set(type, listener);
      },
    } as unknown as Window & { __talyxDiagnostics?: FrontendDiagnosticsHandle };

    installWindowErrorDiagnostics(fakeWindow);
    expect(fakeWindow.__talyxDiagnostics).toBeDefined();

    reportFrontendError("panel", new Error("Panel render boom"), { owner: "demo", panelId: "p1" });
    listeners.get("error")?.({ error: new TypeError("Bad access"), message: "Bad access" });
    listeners.get("unhandledrejection")?.({ reason: "Promise dropped" });

    const seen = fakeWindow.__talyxDiagnostics!.read();
    expect(seen.map(item => [item.source, item.message])).toEqual([
      ["panel", "Panel render boom"],
      ["window-error", "Bad access"],
      ["unhandled-rejection", "Promise dropped"],
    ]);
    expect(seen[0].details).toEqual({ owner: "demo", panelId: "p1" });
    expect(spy).toHaveBeenCalledTimes(3);

    fakeWindow.__talyxDiagnostics!.clear();
    expect(readFrontendErrors()).toEqual([]);
  });

  it("caps retained diagnostic entries so long sessions do not grow unbounded", () => {
    vi.spyOn(console, "error").mockImplementation(() => {});
    for (let i = 0; i < 230; i += 1) {
      reportFrontendError("react", `err-${i}`);
    }
    const seen = readFrontendErrors();
    expect(seen.length).toBe(200);
    expect(seen[0].message).toBe("err-30");
    expect(seen[seen.length - 1].message).toBe("err-229");
  });
});
