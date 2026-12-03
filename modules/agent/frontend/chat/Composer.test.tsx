import { describe, expect, it } from "vitest";
import { pastedImages } from "./Composer";

describe("pasting into the chat composer", () => {
  it("takes multiple images once, keeping filenames usable for upload", () => {
    const image = new File(["abc"], "screenshot", {type: "image/png"});
    const photo = new File(["xyz"], "photo.jpeg", {type: "image/jpeg"});
    const data = {files: [image, photo], items: [{kind: "file", getAsFile: () => image}]} as unknown as DataTransfer;
    expect(pastedImages(data).map(file => [file.name, file.type, file.size])).toEqual([
      ["screenshot.png", "image/png", 3], ["photo.jpeg", "image/jpeg", 3],
    ]);
  });
  it("takes browser clipboard items and leaves plain text alone", () => {
    const file = new File(["abc"], "clip.webp", {type: "image/webp"});
    const text = {kind: "string", getAsFile: () => null};
    expect(pastedImages({files: [], items: [text]} as unknown as DataTransfer)).toEqual([]);
    expect(pastedImages({files: [], items: [text, {kind: "file", getAsFile: () => file}]} as unknown as DataTransfer)).toEqual([file]);
  });
});
