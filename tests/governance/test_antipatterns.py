"""Enforce AST anti-pattern checks across all production Python and TypeScript files."""

from pathlib import Path

from scripts.checks.check_antipatterns import check

ROOT = Path(__file__).resolve().parents[2]


def test_production_code_has_no_banned_antipatterns():
    report = check(ROOT)
    assert report["total"] == 0, report["violations"]
