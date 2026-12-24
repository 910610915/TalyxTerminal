"""Enforce incremental safety and type-check ratchet rules and verify precision against false positives."""

from pathlib import Path

from scripts.checks.check_ratchet import (
    ROOT,
    check,
    evaluate_pyright_counts,
    evaluate_python_file,
    evaluate_rust_file,
    evaluate_ts_file,
    scan_python_source,
    scan_rust_source,
    scan_ts_files,
    tighten_baseline,
)


def test_production_code_passes_quality_ratchet():
    report = check(ROOT)
    assert report["pythonFiles"] > 0
    assert report["tsFiles"] > 0
    assert report["rustFiles"] > 0
    assert report["errorCount"] == 0, report["errors"]


def test_broad_except_and_mixed_except_and_allow_visibility():
    src = """
def swallows_with_return():
    try:
        fetch()
    except Exception:
        return []

def cleanup_and_reraise():
    try:
        work()
    except BaseException:
        cleanup()
        raise

def bad_bucket():
    try:
        fetch()
    except (OSError, TimeoutError, KeyError):
        return None

def ctypes_two_tuple():
    try:
        call_win32()
    except (AttributeError, OSError):
        return None

def json_parse_only():
    try:
        parse_payload()
    except (KeyError, TypeError, ValueError):
        return None

def bare_allow_too_short():
    try:
        fetch()
    except Exception:  # ratchet-allow: ok
        return None

def explicitly_allowed():
    try:
        fetch()
    except Exception:  # ratchet-allow: top-level RPC frame isolation boundary
        return None
"""
    scan = scan_python_source(src, "modules/demo/a.py")
    findings = evaluate_python_file("modules/demo/a.py", scan, {}, surface_allows=True)
    errors = [(f.rule, f.target) for f in findings if f.severity == "error"]
    warnings = [(f.rule, f.target) for f in findings if f.severity == "warning"]

    assert errors == [
        ("broad-except", "bare_allow_too_short"),
        ("broad-except", "swallows_with_return"),
        ("mixed-io-logic-except", "bad_bucket"),
    ]
    assert ("ratchet-allow", "explicitly_allowed") in warnings

    baseline = {
        "broad_excepts": {"modules/demo/a.py::swallows_with_return": 1, "modules/demo/a.py::bare_allow_too_short": 1},
        "mixed_excepts": {"modules/demo/a.py::bad_bucket": 1},
    }
    shifted = evaluate_python_file("modules/demo/a.py", scan_python_source("\n\n\n" + src), baseline)
    assert shifted == []

    two_broad = """
def swallows_with_return():
    try:
        a()
    except Exception:
        return 1
    try:
        b()
    except Exception:
        return 2
"""
    findings_two = evaluate_python_file("modules/demo/a.py", scan_python_source(two_broad), baseline)
    assert [(f.rule, f.severity) for f in findings_two] == [("broad-except", "error")]


def test_long_functions_and_large_classes_are_not_blocked_by_ratchet():
    many_branches = "def too_branchy(x):\n" + "".join(f"    if x == {i}:\n        return {i}\n" for i in range(30))
    attrs_25 = "class Stateful:\n    def __init__(self):\n" + "".join(f"        self.f{i} = {i}\n" for i in range(25))
    assert evaluate_python_file("modules/demo/b.py", scan_python_source(many_branches), {}) == []
    assert evaluate_python_file("modules/demo/b.py", scan_python_source(attrs_25), {}) == []


def test_ts_ratchet_empty_catch_and_allow_visibility(tmp_path: Path):
    fe = tmp_path / "modules" / "demo" / "frontend"
    fe.mkdir(parents=True)
    branches = "\n".join(f"  if (x === {i}) return {i};" for i in range(35))
    ts_src = (
        f"export function branchy(x: number): number {{\n{branches}\n  return -1;\n}}\n"
        "export function swallows(): void {\n  try { work(); } catch {}\n}\n"
        "export function allowedCatch(): void {\n"
        "  try { work(); } catch {} // ratchet-allow: probe optional browser API\n"
        "}\n"
    )
    (fe / "view.ts").write_text(ts_src, encoding="utf-8")

    scanned = scan_ts_files(tmp_path, ["modules/demo/frontend/view.ts"])
    data = scanned["modules/demo/frontend/view.ts"]
    findings = evaluate_ts_file("modules/demo/frontend/view.ts", data, {}, surface_allows=True)
    errors = [(f.rule, f.target) for f in findings if f.severity == "error"]
    warnings = [(f.rule, f.target) for f in findings if f.severity == "warning"]

    assert errors == [("ts-empty-catch", "swallows")]
    assert warnings == [("ratchet-allow", "allowedCatch")]

    base_ok = {"ts_empty_catches": {"modules/demo/frontend/view.ts::swallows": 1}}
    assert evaluate_ts_file("modules/demo/frontend/view.ts", data, base_ok) == []


def test_pyright_ratchet_blocks_new_errors_and_legacy_regression():
    baseline = {"pyright_errors": {"modules/demo/legacy.py": 4}}
    details = {
        "modules/demo/new.py": [(12, "Cannot access attribute 'foo' (reportAttributeAccessIssue)")],
        "modules/demo/legacy.py": [(30, "Type mismatch (reportArgumentType)")],
    }
    f1 = evaluate_pyright_counts({"modules/demo/new.py": 1, "modules/demo/legacy.py": 4}, details, baseline)
    assert [(f.rule, f.source) for f in f1] == [("pyright-type-error", "modules/demo/new.py")]

    f2 = evaluate_pyright_counts({"modules/demo/legacy.py": 5}, details, baseline)
    assert [(f.rule, f.source) for f in f2] == [("pyright-type-error", "modules/demo/legacy.py")]


def test_rust_ratchet_blocks_production_crash_calls_and_ignores_tests_and_literals(tmp_path: Path):
    src = r'''
pub fn ok_lifetimes<'a, 'py>(x: &'a str, opt: Option<i32>) -> i32 {
    let msg = "foo.unwrap() panic!(\"fake\") todo!() unimplemented!()";
    let raw = r#"bar.unwrap() /* not real */ panic!("raw")"#;
    let ch = '\'';
    // comment .unwrap() panic!("line comment") todo!()
    /* nested /* block .unwrap() panic!("nested") */ unimplemented!() */
    let _ = (x, msg, raw, ch);
    opt.unwrap_or(0)
}

pub fn bad_prod(opt: Option<i32>) -> i32 {
    let a = opt.unwrap();
    if a < 0 {
        panic!("boom");
    }
    if a == 1 {
        todo!("later");
    }
    if a == 2 {
        unimplemented!();
    }
    a
}

pub fn allowed_prod(opt: Option<i32>) -> i32 {
    opt.unwrap() // ratchet-allow: invariant checked by caller before invoke
}

pub fn short_allow_rejected(opt: Option<i32>) -> i32 {
    opt.unwrap() // ratchet-allow: ok
}

pub fn escaped_char_literals_do_not_hide_crash(opt: Option<i32>) -> i32 {
    let slash = '\\'; let a = opt.unwrap(); let end_q = 'z';
    let quote = '\''; if a < 0 { panic!("after_quote"); }
    let _ = (slash, quote, end_q);
    a
}

#[cfg(test)]
mod tests {
    #[test]
    fn tests_may_use_unwrap_and_panic() {
        let x: Option<i32> = Some(1);
        assert_eq!(x.unwrap(), 1);
        if false {
            panic!("test failure");
            todo!();
            unimplemented!();
        }
    }
}
'''
    scan = scan_rust_source(src)
    findings = evaluate_rust_file("crates/demo/src/lib.rs", scan, {}, surface_allows=True)
    errors = [(f.rule, f.target) for f in findings if f.severity == "error"]
    warnings = [(f.rule, f.target) for f in findings if f.severity == "warning"]

    assert errors == [
        ("rust-crash-call", ".unwrap()"),
        ("rust-crash-call", "panic!"),
        ("rust-crash-call", "todo!"),
        ("rust-crash-call", "unimplemented!"),
        ("rust-crash-call", ".unwrap()"),
        ("rust-crash-call", ".unwrap()"),
        ("rust-crash-call", "panic!"),
    ]
    assert ("rust-crash-call", ".unwrap()") not in [
        (f.rule, f.target) for f in findings if f.severity == "error" and f.line < 12
    ]
    assert any(w == ("ratchet-allow", ".unwrap()") for w in warnings)

    # End-to-end check() discovers crates/*/src/**/*.rs and skips build.rs and tests/
    crate_src = tmp_path / "crates" / "demo" / "src"
    crate_tests = tmp_path / "crates" / "demo" / "tests"
    crate_src.mkdir(parents=True)
    crate_tests.mkdir(parents=True)
    (crate_src / "lib.rs").write_text(src, encoding="utf-8")
    (tmp_path / "crates" / "demo" / "build.rs").write_text("fn main() { Some(1).unwrap(); }\n", encoding="utf-8")
    (crate_tests / "it.rs").write_text("fn t() { Some(1).unwrap(); panic!(); }\n", encoding="utf-8")

    rep = check(tmp_path, include_ts=False, baseline_path=tmp_path / "missing_baseline.json")
    assert rep["rustFiles"] == 1
    assert rep["errorCount"] == 7
    assert all(e["source"] == "crates/demo/src/lib.rs" for e in rep["errors"])


def test_tighten_baseline_is_monotonically_non_increasing():
    existing = {
        "broad_excepts": {"a.py::f": 3},
        "mixed_excepts": {"a.py::f": 2, "b.py::g": 1},
        "ts_empty_catches": {"a.ts::fn": 2},
        "rust_crash_calls": {"crates/demo/src/a.rs": 2},
        "pyright_errors": {"a.py": 10},
    }
    current = {
        "broad_excepts": {"a.py::f": 2, "new.py::x": 1},
        "mixed_excepts": {"a.py::f": 1, "new.py::bad": 3},
        "ts_empty_catches": {"a.ts::fn": 1},
        "rust_crash_calls": {"crates/demo/src/a.rs": 0, "crates/demo/src/b.rs": 1},
        "pyright_errors": {"a.py": 7, "new.py": 5},
    }
    tightened = tighten_baseline(current, existing)
    assert tightened == {
        "version": 3,
        "broad_excepts": {"a.py::f": 2},
        "mixed_excepts": {"a.py::f": 1},
        "ts_empty_catches": {"a.ts::fn": 1},
        "rust_crash_calls": {},
        "pyright_errors": {"a.py": 7},
    }
