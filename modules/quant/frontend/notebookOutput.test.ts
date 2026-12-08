import { describe, expect, it } from "vitest";
import { chooseMime, plain, renderMarkdown } from "./NotebookOutput";

describe("Notebook output pure helpers", () => {
  it("prefers report and table explorer MIME types over plain text and HTML", () => {
    expect(chooseMime({ "text/plain": "x", "application/vnd.talyx.report+json": {} }))
      .toBe("application/vnd.talyx.report+json");
    expect(chooseMime({ "text/html": "<table>", "application/vnd.talyx.table+json": {} }))
      .toBe("application/vnd.talyx.table+json");
  });

  it("formats plain backtest numbers with true minus and zero rounding", () => {
    expect(plain(-0.76)).toBe("\u22120.76");
    expect(plain(0.8)).toBe("0.80");
    expect(plain(-0.001)).toBe("0.00");
  });

  it("renders embedded notebook markdown images using cell attachments", () => {
    const html = renderMarkdown("![cash](attachment:cash.svg)", { "cash.svg": { "image/svg+xml": ["<svg>", "</svg>"] } });
    expect(html).toContain("data:image/svg+xml;charset=utf-8,%3Csvg%3E");
    expect(html).toContain('alt="cash"');
  });
});
