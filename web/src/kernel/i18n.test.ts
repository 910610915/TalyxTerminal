import { createElement, Fragment, isValidElement, type ReactNode } from "react";
import { afterEach, describe, expect, it } from "vitest";
import { failure, installLanguage, intlLocale, language, translator } from "@talyx/sdk";

describe("the translator", () => {
  afterEach(() => {
    installLanguage("en", {});
  });

  const setup = () => {
    installLanguage("zh-CN", {
      words: {
        "Fetching prices": "正在获取价格",
        "{done} of {total}": "{total} 中的 {done}",
        Close: "关闭",
        "{count} from {source}": "来自 {source} 的 {count}",
        "@context": { price: { Close: "收盘价" } },
      },
      platform: {
        "The connection to TALYX was lost. Try again once it reconnects.": "与 TALYX 的连接已断开，重连后再试。",
      },
    });
    return translator("words");
  };

  it("translates with its owner's dictionary and fills placeholders in the translation's order", () => {
    const t = setup();
    expect(language()).toBe("zh-CN");
    expect(intlLocale()).toBe("zh-CN");
    expect(t("Fetching prices")).toBe("正在获取价格");
    expect(t("{done} of {total}", { done: 3, total: 10 })).toBe("10 中的 3");
  });

  it("keeps English for a text the dictionary lacks, and for an owner without one", () => {
    const t = setup();
    expect(t("Saving the code")).toBe("Saving the code");
    expect(translator("other")("Fetching prices")).toBe("Fetching prices");
    expect(t("Use {symbol} here")).toBe("Use {symbol} here");
  });

  it("reads a text by its context", () => {
    const t = setup();
    expect(t("Close")).toBe("关闭");
    expect(t.c("price", "Close")).toBe("收盘价");
    expect(t.c("button", "Close")).toBe("Close");
  });

  it("puts elements in placeholders", () => {
    const t = setup();
    const count = createElement("b", null, "3");
    const node = t.rich("{count} from {source}", { count, source: "Market" });
    expect(isValidElement(node)).toBe(true);
    const flatten = (item: ReactNode): string => {
      if (item == null || typeof item === "boolean") return "";
      if (typeof item === "string" || typeof item === "number") return String(item);
      if (Array.isArray(item)) return item.map(flatten).join("");
      if (isValidElement<{ children?: ReactNode }>(item)) {
        const inner = flatten(item.props.children);
        return item.type === Fragment ? inner : `<${String(item.type)}>${inner}</${String(item.type)}>`;
      }
      return "";
    };
    expect(flatten(node)).toBe("来自 Market 的 <b>3</b>");
  });

  it("uses the platform dictionary for connection_lost failure messages", () => {
    setup();
    expect(failure("connection_lost").message).toBe("与 TALYX 的连接已断开，重连后再试。");
    installLanguage("en", {});
    expect(failure("connection_lost").message).toBe("The connection to TALYX was lost. Try again once it reconnects.");
  });
});
