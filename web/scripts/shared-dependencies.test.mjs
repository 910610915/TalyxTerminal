import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import test from "node:test";
import { sharedAssets, sharedDependencies, sharedImports } from "./shared-dependencies.mjs";

test("installed pages key shared modules by their bytes and resolve React aliases to one URL", async () => {
  const plugin = sharedDependencies();
  plugin.config({}, { command: "build", mode: "production" });
  const [tag] = await plugin.transformIndexHtml.handler();
  const { imports } = JSON.parse(tag.children);
  const bundles = await sharedAssets("production");
  for (const [name, path] of Object.entries(sharedImports)) {
    const digest = createHash("sha256").update(bundles.get(path.slice(1))).digest("hex");
    assert.equal(imports[name], `${path}?v=${digest}`);
    assert.equal(imports[path], imports[name]);
  }
  assert.equal(imports["react-dom/client"], imports["react-dom"]);
  assert.equal(imports["react/jsx-dev-runtime"], imports["react/jsx-runtime"]);
});
