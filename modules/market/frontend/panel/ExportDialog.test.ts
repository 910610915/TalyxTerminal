import { describe, expect, it } from "vitest";
import { buildDefaultExportFolder, sanitizeExportSegment } from "./ExportDialog";

describe("ExportDialog default folder naming", () => {
  it("uses the current workspace display name instead of an on-disk Untitled-<id> folder", () => {
    expect(buildDefaultExportFolder("Macro Desk", "All series", "2026-12-14"))
      .toBe("exports/Macro-Desk-all-series-2026-12-14");
    expect(buildDefaultExportFolder("宏观研究 / A股", "All series", "2026-12-14"))
      .toBe("exports/宏观研究-A股-all-series-2026-12-14");
  });

  it("avoids repeating identical workspace and title segments and falls back cleanly when unnamed", () => {
    expect(buildDefaultExportFolder("Core Tech", "Core Tech", "2026-12-14"))
      .toBe("exports/Core-Tech-2026-12-14");
    expect(buildDefaultExportFolder(null, "All series", "2026-12-14"))
      .toBe("exports/all-series-2026-12-14");
    expect(buildDefaultExportFolder("", "   ", "2026-12-14"))
      .toBe("exports/export-2026-12-14");
    expect(sanitizeExportSegment('bad<>:"/\\|?*name..')).toBe("bad-name");
    expect(sanitizeExportSegment(`${"a".repeat(63)}.tail`)).toBe("a".repeat(63));
  });
});
