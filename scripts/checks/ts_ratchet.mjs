// AST scanner for TypeScript/TSX production files (used by scripts/checks/check_ratchet.py).
// Reports empty catch blocks and ratchet-allow annotations.
import { createRequire } from "node:module";
import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const ts = createRequire(resolve(ROOT, "web/package.json"))("typescript");

const SKIP_DIRS = new Set(["node_modules", ".git", "__pycache__", "tests", "dist", "build", "public"]);
const ALLOW_MARKER = "ratchet-allow:";
const MIN_ALLOW_REASON_CHARS = 8;

function extractAllowReason(lines, lineno) {
  for (const idx of [lineno - 1, lineno - 2]) {
    if (idx < 0 || idx >= lines.length) continue;
    const pos = lines[idx].indexOf(ALLOW_MARKER);
    if (pos === -1) continue;
    const reason = lines[idx].slice(pos + ALLOW_MARKER.length).replace(/\*\/\s*$/, "").trim();
    if (reason.replace(/\s+/g, "").length >= MIN_ALLOW_REASON_CHARS) {
      return { line: idx + 1, reason };
    }
  }
  return null;
}

export function scanSource(source, file) {
  const rawLines = source.split(/\r?\n/);
  const sf = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const emptyCatches = {};
  const allows = [];
  const seenAllowLines = new Set();

  function recordAllow(allow, target) {
    if (!allow || seenAllowLines.has(allow.line)) return;
    seenAllowLines.add(allow.line);
    allows.push({ line: allow.line, target, reason: allow.reason });
  }

  function walkCatches(node, scope) {
    if (ts.isCatchClause(node) && node.block.statements.length === 0) {
      const line = sf.getLineAndCharacterOfPosition(node.getStart(sf)).line + 1;
      const allow = extractAllowReason(rawLines, line);
      if (allow) {
        recordAllow(allow, scope);
      } else {
        if (!emptyCatches[scope]) emptyCatches[scope] = [];
        emptyCatches[scope].push(line);
      }
    }
    ts.forEachChild(node, child => {
      if (ts.isFunctionDeclaration(child) && child.name) {
        walkCatches(child, scope === "<module>" ? child.name.text : `${scope}.${child.name.text}`);
      } else if (ts.isClassDeclaration(child) && child.name) {
        walkCatches(child, scope === "<module>" ? child.name.text : `${scope}.${child.name.text}`);
      } else if (ts.isMethodDeclaration(child) && ts.isIdentifier(child.name)) {
        walkCatches(child, scope === "<module>" ? child.name.text : `${scope}.${child.name.text}`);
      } else if (
        ts.isVariableDeclaration(child) &&
        ts.isIdentifier(child.name) &&
        child.initializer &&
        (ts.isArrowFunction(child.initializer) || ts.isFunctionExpression(child.initializer))
      ) {
        walkCatches(child.initializer, scope === "<module>" ? child.name.text : `${scope}.${child.name.text}`);
      } else {
        walkCatches(child, scope);
      }
    });
  }

  walkCatches(sf, "<module>");

  for (let i = 0; i < rawLines.length; i++) {
    const lineno = i + 1;
    if (seenAllowLines.has(lineno)) continue;
    const pos = rawLines[i].indexOf(ALLOW_MARKER);
    if (pos !== -1) {
      const reason = rawLines[i].slice(pos + ALLOW_MARKER.length).replace(/\*\/\s*$/, "").trim();
      allows.push({ line: lineno, target: "<file>", reason });
    }
  }

  return { empty_catches: emptyCatches, allows };
}

function isProdTs(root, filePath) {
  if (!existsSync(filePath) || !statSync(filePath).isFile()) return false;
  if (!/\.(tsx?)$/.test(filePath) || /\.(test|spec)\./.test(filePath)) return false;
  const rel = relative(root, filePath).replaceAll("\\", "/");
  if (rel.startsWith("..")) return false;
  const parts = rel.split("/");
  if (parts.some(p => SKIP_DIRS.has(p))) return false;
  if (parts.length >= 3 && parts[0] === "modules" && parts[2] === "runtime") return false;
  return true;
}

function collectFiles(dir, root) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    if (SKIP_DIRS.has(entry.name)) return [];
    if (entry.name === "runtime" && entry.isDirectory() && /[\\/]modules[\\/][^\\/]+$/.test(dir)) return [];
    const full = resolve(dir, entry.name);
    if (entry.isDirectory()) return collectFiles(full, root);
    return isProdTs(root, full) ? [full] : [];
  });
}

export function scan(root, explicitPaths = []) {
  const files = explicitPaths.length
    ? explicitPaths.map(p => resolve(root, p)).filter(p => isProdTs(root, p))
    : ["desktop/src", "web/src", "sdk/ui", "modules", "examples"].flatMap(d => collectFiles(resolve(root, d), root));

  const out = {};
  for (const file of files.sort()) {
    const rel = relative(root, file).replaceAll("\\", "/");
    out[rel] = scanSource(readFileSync(file, "utf8"), file);
  }
  return { files: Object.keys(out).length, results: out };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const root = resolve(process.argv[2] ?? ROOT);
  const paths = process.argv.slice(3);
  process.stdout.write(JSON.stringify(scan(root, paths)));
}
