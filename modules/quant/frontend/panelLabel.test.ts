import { describe, expect, it } from "vitest";
import { panelLabel } from "./panelLabel";
import { t } from "./i18n";

describe("quantitative panel titles", () => {
  it("separates setup, results and controls even for the same stock", () => {
    const name = "000425.SZ SMA20-100 多头研究";
    const result = panelLabel("strategy", true, name, "徐工机械");
    expect(result).toBe(t("Backtest") + " · 徐工机械 · " + t("MA {fast}/{slow}", {fast:"20", slow:"100"}));
    expect(panelLabel("strategy", false, name, "徐工机械")).toBe(result.replace(t("Backtest"), t("Strategy")));
    expect(panelLabel("strategy", true, "600036.SH 买入持有对照 95%", "招商银行")).toContain("招商银行 · 持有对照 95%");
  });
  it("falls back to exact codes and preserves custom study names and run numbers", () => {
    expect(panelLabel("strategy", true, "CN:600519.SH 动量模型 #4")).toContain("600519.SH · 动量模型 #4");
    expect(panelLabel("strategy", true, "600519.SH SMA20-100 自定义测试")).toContain("SMA20-100 自定义测试");
    expect(panelLabel("notebook", false, "组合研究")).toBe(t("Notebook") + " · 组合研究");
    expect(panelLabel("signal", true, "组合研究")).toBe(t("Signal") + " · 组合研究");
    expect(panelLabel("allocation", false, "组合研究")).toBe(t("Allocation") + " · 组合研究");
    expect(panelLabel("strategy", false, "600519.SHORT")).toContain("600519.SHORT");
  });
});
