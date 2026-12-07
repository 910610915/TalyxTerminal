"""Enforce AST anti-pattern checks across all production Python and TypeScript files."""

import json
import subprocess
from pathlib import Path

from scripts.checks.check_antipatterns import check, scan_python_source

ROOT = Path(__file__).resolve().parents[2]


def test_production_code_has_no_banned_antipatterns():
    report = check(ROOT)
    assert report["total"] == 0, report["violations"]


def test_python_antipattern_scanner_catches_broad_swallowed_exceptions():
    bad = "try:\n    work()\nexcept Exception:\n    pass\n"
    good = "try:\n    work()\nexcept ValueError:\n    pass\n"
    assert [v["rule"] for v in scan_python_source(bad)] == ["swallowed-broad-exception"]
    assert scan_python_source(good) == []


def test_ts_antipattern_scanner_catches_fresh_fallback_and_collection_selectors():
    probe = (
        'import { scanSource } from "./scripts/checks/ts_antipatterns.mjs";\n'
        "const cases = {\n"
        "  nullishArray: scanSource('const a = useStore(s => s.items ?? []);', 'a.ts'),\n"
        "  orObject: scanSource('const b = useChartStore(s => s.map || {});', 'b.ts'),\n"
        "  andArray: scanSource('const c = useStore(s => s.ready && []);', 'c.ts'),\n"
        "  objectKeys: scanSource('const d = useStore(s => Object.keys(s.map));', 'd.ts'),\n"
        "  arrayFrom: scanSource('const e = useStore(s => Array.from(s.set));', 'e.ts'),\n"
        "  stableConst: scanSource('const f = useStore(s => s.items ?? EMPTY);', 'f.ts'),\n"
        "  shallowWrap: scanSource('const g = useStore(useShallow(s => s.items ?? []));', 'g.ts'),\n"
        "};\n"
        "console.log(JSON.stringify(cases));\n"
    )
    out = subprocess.run(["node", "--input-type=module", "-e", probe], cwd=ROOT, check=True, capture_output=True, text=True)
    results = json.loads(out.stdout)
    for bad_key in ("nullishArray", "orObject", "andArray", "objectKeys", "arrayFrom"):
        assert len(results[bad_key]) == 1 and results[bad_key][0]["rule"] == "unshallowed-store-selector", bad_key
    for good_key in ("stableConst", "shallowWrap"):
        assert results[good_key] == [], good_key

