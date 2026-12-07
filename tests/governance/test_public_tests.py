"""Governance check: tests under `tests/` stay self-contained for the public repository."""

from __future__ import annotations

from scripts.checks.check_public_tests import scan_repo


def test_public_tests_do_not_depend_on_internal_only_modules_or_new_restricted_recordings():
    issues = scan_repo()
    assert issues == [], "Public test self-containment violations:\n" + "\n".join(issues)
