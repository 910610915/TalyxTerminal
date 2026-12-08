import { describe, expect, it } from "vitest";
import { clampDialogDrag, DIALOG_DRAG_MARGIN, dialogDragTransform } from "./components";

const size = { width: 600, height: 400 };
const viewport = { width: 1200, height: 800 };

describe("clampDialogDrag", () => {
  it("keeps an in-bounds offset unchanged", () => {
    expect(clampDialogDrag({ x: 120, y: -80 }, size, viewport)).toEqual({ x: 120, y: -80 });
  });

  it("clamps every edge to DIALOG_DRAG_MARGIN inside the viewport", () => {
    const maxX = (viewport.width - size.width) / 2 - DIALOG_DRAG_MARGIN;
    const maxY = (viewport.height - size.height) / 2 - DIALOG_DRAG_MARGIN;
    expect(clampDialogDrag({ x: 10_000, y: -10_000 }, size, viewport)).toEqual({ x: maxX, y: -maxY });
    expect(clampDialogDrag({ x: -10_000, y: 10_000 }, size, viewport)).toEqual({ x: -maxX, y: maxY });
  });

  it("keeps an axis centred when the dialog cannot fit the margin on both sides", () => {
    expect(clampDialogDrag({ x: 150, y: 90 }, { width: 1200, height: 400 }, viewport)).toEqual({ x: 0, y: 90 });
    expect(clampDialogDrag({ x: 150, y: 90 }, { width: 600, height: 800 }, viewport)).toEqual({ x: 150, y: 0 });
  });
});

describe("dialogDragTransform", () => {
  it("composes the drag offset with the centred CSS transform", () => {
    expect(dialogDragTransform({ x: 0, y: 0 })).toBe("translate(calc(-50% + 0px), calc(-50% + 0px))");
    expect(dialogDragTransform({ x: 42, y: -18 })).toBe("translate(calc(-50% + 42px), calc(-50% - 18px))");
    expect(dialogDragTransform({ x: -12, y: 34 })).toBe("translate(calc(-50% - 12px), calc(-50% + 34px))");
  });
});
