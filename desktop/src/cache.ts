import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

export const WEB_CACHE_STAMP_NAME = ".talyx-web-cache-stamp";

const CHROMIUM_HTTP_CACHE_DIRS = ["Cache", "Code Cache"] as const;

function collectFilesSorted(root: string, subdir: string): string[] {
  const target = path.join(root, subdir);
  if (!fs.existsSync(target) || !fs.statSync(target).isDirectory()) {
    return [];
  }
  const results: string[] = [];
  const walk = (dir: string): void => {
    for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
      const full = path.join(dir, entry.name);
      if (entry.isDirectory()) {
        walk(full);
      } else if (entry.isFile()) {
        results.push(full);
      }
    }
  };
  walk(target);
  results.sort((left, right) => {
    const relLeft = path.relative(root, left).replaceAll("\\", "/");
    const relRight = path.relative(root, right).replaceAll("\\", "/");
    return relLeft < relRight ? -1 : relLeft > relRight ? 1 : 0;
  });
  return results;
}

/** Hash `web/dist/index.html` plus `shared/` and `entries/` relative paths and bytes, or null if unbuilt. */
export function frontendBuildStamp(distDir: string): string | null {
  const indexHtml = path.join(distDir, "index.html");
  if (!fs.existsSync(indexHtml) || !fs.statSync(indexHtml).isFile()) {
    return null;
  }
  const files = [
    indexHtml,
    ...collectFilesSorted(distDir, "shared"),
    ...collectFilesSorted(distDir, "entries"),
  ];
  const hasher = crypto.createHash("sha256");
  for (const item of files) {
    const rel = path.relative(distDir, item).replaceAll("\\", "/");
    const data = fs.readFileSync(item);
    hasher.update(rel, "utf8");
    hasher.update("\0");
    hasher.update(`${data.length}\0`, "ascii");
    hasher.update(data);
  }
  return hasher.digest("hex");
}

/** Clear only Chromium HTTP/code caches when `web/dist` changes; preserve all user storage (LocalStorage/IndexedDB). */
export function invalidateStaleWebCache(userDataDir: string, distDir: string): boolean {
  let stamp: string | null;
  try {
    stamp = frontendBuildStamp(distDir);
  } catch (error) {
    console.warn(`Failed to compute frontend build stamp under ${distDir}:`, error);
    return false;
  }
  if (stamp === null) {
    return false;
  }
  const stampFile = path.join(userDataDir, WEB_CACHE_STAMP_NAME);
  let current: string | null = null;
  try {
    current = fs.readFileSync(stampFile, "utf8").trim();
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code !== "ENOENT") {
      console.warn(`Failed to read web cache stamp ${stampFile}:`, error);
      return false;
    }
  }
  if (current === stamp) {
    return false;
  }
  for (const relDir of CHROMIUM_HTTP_CACHE_DIRS) {
    const cacheDir = path.join(userDataDir, relDir);
    if (!fs.existsSync(cacheDir)) continue;
    try {
      fs.rmSync(cacheDir, { recursive: true, force: true });
    } catch (error) {
      console.warn(`Failed to clear stale web cache ${cacheDir}; will retry next startup:`, error);
      return false;
    }
  }
  try {
    fs.mkdirSync(userDataDir, { recursive: true });
    fs.writeFileSync(stampFile, `${stamp}\n`, "utf8");
  } catch (error) {
    console.warn(`Failed to write web cache stamp ${stampFile}:`, error);
    return false;
  }
  return true;
}
