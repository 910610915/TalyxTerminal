import { mkdirSync, readdirSync, rmSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const DESKTOP_ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const REPO_ROOT = resolve(DESKTOP_ROOT, "..");
const SRC = resolve(DESKTOP_ROOT, "src");
const OUT = resolve(REPO_ROOT, "output/tmp/desktop-tests");

const testFiles = readdirSync(SRC)
  .filter((name) => name.endsWith(".test.ts"))
  .map((name) => join(SRC, name));

if (testFiles.length === 0) {
  console.log("No desktop test files found.");
  process.exit(0);
}

rmSync(OUT, { recursive: true, force: true });
mkdirSync(OUT, { recursive: true });

try {
  const built = [];
  for (const entry of testFiles) {
    const outFile = join(OUT, entry.split(/[\\/]/).pop().replace(/\.ts$/, ".cjs"));
    await build({
      entryPoints: [entry],
      outfile: outFile,
      bundle: true,
      platform: "node",
      format: "cjs",
      target: "node22",
      external: ["electron", "bufferutil", "utf-8-validate"],
      sourcemap: false,
      logLevel: "silent",
    });
    built.push(outFile);
  }
  const result = spawnSync(process.execPath, ["--test", ...built], {
    cwd: DESKTOP_ROOT,
    stdio: "inherit",
  });
  process.exitCode = result.status ?? 1;
} finally {
  rmSync(OUT, { recursive: true, force: true });
}
