import { describe, expect, it, vi } from "vitest";
import { desktop } from "./desktop";

const { call, panelType } = vi.hoisted(() => ({ call: vi.fn(), panelType: vi.fn() }));
vi.mock("../kernel/runtime", () => ({ platformRuntime: () => ({ bridge: { call }, kernel: { panelType } }) }));
vi.mock("../i18n", () => ({ t: (text: string) => text }));

describe("desktop contributions", () => {
  it("only adds registered panels, preserving the owner and the launcher order", () => {
    const modules = ["other", "quant", "chart", "market"].map(id => ({ id, name: id }));
    panelType.mockReturnValue(undefined);
    expect(desktop.homeEntries(modules).map(e => e.id)).toEqual(["market", "chart", "quant", "other"]);
    panelType.mockReturnValue({});
    const entries = desktop.homeEntries(modules);
    expect(entries.map(e => e.id)).toEqual(["market", "chart", "market.intelligence", "quant", "market.monitor", "other"]);
    for (const i of [2, 4]) expect(entries[i]).toMatchObject({ owner: "market", panelType: entries[i].id });
  });
  it.each([["301311.SZ", "found"], ["okx:ACE/USDT", "redirect"]])("resolves %s to a daily sheet", async (code, status) => {
    call.mockResolvedValueOnce({ items: [{ status, instrument: { instrumentId: "resolved" } }] });
    expect(await desktop.resolveSheet!("chart", code)).toEqual({ panelType: "chart.main", objectId: "instrument:resolved/1d" });
    expect(call).toHaveBeenLastCalledWith("market.instruments.get", { symbols: [code] });
  });
  it("does not open a stale sheet on a lookup miss", async () => {
    call.mockResolvedValueOnce({ items: [] });
    await expect(desktop.resolveSheet!("chart", "missing")).rejects.toThrow();
  });
});
