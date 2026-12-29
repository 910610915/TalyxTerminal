import { rmSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const DIST = resolve(ROOT, "dist");

rmSync(DIST, { recursive: true, force: true });

await Promise.all([
  build({
    entryPoints: [resolve(ROOT, "src/main.ts")],
    outfile: resolve(DIST, "main.cjs"),
    bundle: true,
    platform: "node",
    format: "cjs",
    target: "node22",
    external: ["electron", "bufferutil", "utf-8-validate"],
    sourcemap: false,
    legalComments: "none",
    logLevel: "info",
  }),
  build({
    entryPoints: [resolve(ROOT, "src/preload.ts")],
    outfile: resolve(DIST, "preload.cjs"),
    bundle: true,
    platform: "node",
    format: "cjs",
    target: "node22",
    external: ["electron"],
    sourcemap: false,
    legalComments: "none",
    logLevel: "info",
  }),
]);
