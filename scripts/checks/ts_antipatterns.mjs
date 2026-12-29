// AST check for Zustand useStore selectors returning fresh arrays/objects or .map/.filter without shallow equality.
import { createRequire } from "node:module";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../..");
const ts = createRequire(resolve(ROOT, "web/package.json"))("typescript");

const FRESH_ARRAY_METHODS = new Set(["map", "filter", "flatMap", "slice", "concat"]);

function unwrap(expr) {
  let cur = expr;
  while (
    cur &&
    (ts.isParenthesizedExpression(cur) ||
      ts.isAsExpression(cur) ||
      (ts.isTypeAssertionExpression && ts.isTypeAssertionExpression(cur)) ||
      ts.isNonNullExpression(cur))
  ) {
    cur = cur.expression;
  }
  return cur;
}

function freshReturnReason(expr) {
  const node = unwrap(expr);
  if (!node) return null;
  if (ts.isArrayLiteralExpression(node)) return "array-literal";
  if (ts.isObjectLiteralExpression(node)) return "object-literal";
  if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression)) {
    const method = node.expression.name.text;
    if (FRESH_ARRAY_METHODS.has(method)) return `.${method}()`;
  }
  if (ts.isConditionalExpression(node)) {
    return freshReturnReason(node.whenTrue) || freshReturnReason(node.whenFalse);
  }
  if (ts.isBinaryExpression(node)) {
    const op = node.operatorToken.kind;
    if (
      op === ts.SyntaxKind.QuestionQuestionToken ||
      op === ts.SyntaxKind.BarBarToken ||
      op === ts.SyntaxKind.AmpersandAmpersandToken
    ) {
      return freshReturnReason(node.left) || freshReturnReason(node.right);
    }
  }
  if (ts.isCallExpression(node) && ts.isPropertyAccessExpression(node.expression) && ts.isIdentifier(node.expression.expression)) {
    const receiver = node.expression.expression.text;
    const method = node.expression.name.text;
    if (receiver === "Object" && (method === "keys" || method === "values" || method === "entries")) {
      return `Object.${method}()`;
    }
    if (receiver === "Array" && method === "from") {
      return "Array.from()";
    }
  }
  return null;
}

function isShallowWrapped(arg) {
  const node = unwrap(arg);
  if (!node || !ts.isCallExpression(node)) return false;
  const callee = ts.isIdentifier(node.expression)
    ? node.expression.text
    : ts.isPropertyAccessExpression(node.expression)
      ? node.expression.name.text
      : "";
  return callee === "useShallow" || callee === "shallow";
}

function isStoreHookName(name) {
  if (name === "useSyncExternalStore") return false;
  return name === "useStore" || /^use[A-Z]\w*Store$/.test(name);
}

export function scanSource(source, file) {
  const tree = ts.createSourceFile(file, source, ts.ScriptTarget.Latest, true);
  const violations = [];

  function checkSelector(selectorNode, callNode, hookName) {
    const fn = unwrap(selectorNode);
    if (!fn || (!ts.isArrowFunction(fn) && !ts.isFunctionExpression(fn))) return;
    let reason = null;
    if (!ts.isBlock(fn.body)) {
      reason = freshReturnReason(fn.body);
    } else {
      function findReturn(node) {
        if (reason) return;
        if (ts.isArrowFunction(node) || ts.isFunctionExpression(node) || ts.isFunctionDeclaration(node)) return;
        if (ts.isReturnStatement(node) && node.expression) {
          reason = freshReturnReason(node.expression);
          return;
        }
        ts.forEachChild(node, findReturn);
      }
      ts.forEachChild(fn.body, findReturn);
    }
    if (reason) {
      const line = tree.getLineAndCharacterOfPosition(callNode.getStart(tree)).line + 1;
      violations.push({
        rule: "unshallowed-store-selector",
        line,
        detail: `${hookName} selector returns fresh ${reason} without shallow equality`,
      });
    }
  }

  function visit(node) {
    if (ts.isCallExpression(node)) {
      const callee = ts.isIdentifier(node.expression)
        ? node.expression.text
        : ts.isPropertyAccessExpression(node.expression)
          ? node.expression.name.text
          : "";
      if (isStoreHookName(callee) && node.arguments.length >= 1) {
        if (callee === "useStore") {
          // Supports both 1-arg bound hook `useStore(s => ...)` and 2-arg `useStore(store, s => ...)`.
          const first = unwrap(node.arguments[0]);
          const firstIsFn = first && (ts.isArrowFunction(first) || ts.isFunctionExpression(first));
          if (firstIsFn) {
            if (node.arguments.length === 1 && !isShallowWrapped(node.arguments[0])) {
              checkSelector(node.arguments[0], node, callee);
            }
          } else if (node.arguments.length === 2 && !isShallowWrapped(node.arguments[1])) {
            checkSelector(node.arguments[1], node, callee);
          }
        } else if (node.arguments.length === 1 && !isShallowWrapped(node.arguments[0])) {
          checkSelector(node.arguments[0], node, callee);
        }
      }
    }
    ts.forEachChild(node, visit);
  }

  visit(tree);
  return violations;
}

function sourceFiles(dir) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir, { withFileTypes: true }).flatMap(entry => {
    if (["node_modules", ".git", "__pycache__", "tests", "dist", "public"].includes(entry.name)) return [];
    if (entry.name === "runtime" && entry.isDirectory() && /[\\/]modules[\\/][^\\/]+$/.test(dir)) return [];
    const path = resolve(dir, entry.name);
    return entry.isDirectory()
      ? sourceFiles(path)
      : /\.(tsx?|mts|jsx?|mjs)$/.test(entry.name) && !/\.(test|spec)\./.test(entry.name)
        ? [path]
        : [];
  });
}

export function collect(root) {
  const files = ["desktop/src", "web/src", "sdk/ui", "modules", "examples"].flatMap(dir => sourceFiles(resolve(root, dir)));
  const violations = [];
  for (const file of files) {
    const rel = relative(root, file).replaceAll("\\", "/");
    for (const item of scanSource(readFileSync(file, "utf8"), file)) {
      violations.push({ source: rel, ...item });
    }
  }
  return { files: files.length, violations };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.stdout.write(JSON.stringify(collect(resolve(process.argv[2] ?? ROOT))));
}
