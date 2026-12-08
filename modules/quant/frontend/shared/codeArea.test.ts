import { describe, expect, it } from "vitest";
import { TREE_WIDTH, fileUri, toMarkers } from "./CodeArea";

describe("CodeArea helpers", () => {
  it("resolves project file URIs, error markers, and tree width", () => {
    expect(TREE_WIDTH).toBe(150);
    expect(fileUri("file:///d/objects/s1/", "helpers.py")).toBe("file:///d/objects/s1/helpers.py");
    expect(fileUri("file:///d/objects/s1", "sub\\a.py")).toBe("file:///d/objects/s1/sub/a.py");
    expect(toMarkers([{ uri: "u", line: 1, message: "m" }])).toEqual([{ uri: "u", line: 1, severity: "error", message: "m" }]);
  });
});
