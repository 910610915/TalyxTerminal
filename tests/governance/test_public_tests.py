"""Governance check: tests under `tests/` stay self-contained for the public repository."""

from __future__ import annotations

from pathlib import Path

from scripts.checks.check_public_tests import scan_file, scan_repo


def test_public_tests_do_not_depend_on_internal_only_modules_or_new_restricted_recordings():
    issues = scan_repo()
    assert issues == [], "Public test self-containment violations:\n" + "\n".join(issues)


def test_check_public_tests_catches_non_portable_paths_and_allows_temp_env(tmp_path: Path):
    restricted = {"okx": {"files"}}
    exempt: frozenset[str] = frozenset()

    # Build bad snippets dynamically so this governance test itself contains no forbidden path literals.
    repo_root = tmp_path / "MyLocalRepo"
    repo_root.mkdir()
    fake_home = tmp_path / "home_alice"
    fake_home.mkdir()
    out_seg, tmp_seg = "output", "tmp"

    bad = repo_root / "tests" / "unit" / "test_bad.py"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(
        "\n".join([
            "from pathlib import Path",
            f'A = Path(r"D:\\{repo_root.name}\\foo")',
            f'B = Path(r"{fake_home}\\sample.json")',
            f'C = ROOT / "{out_seg}" / "{tmp_seg}" / "scratch" / "sample.json"',
            f'D = Path("{out_seg}/{tmp_seg}/snapshot.json")',
            f'E = Path(ROOT, "{out_seg}", "{tmp_seg}", "fixture.bin")',
        ]) + "\n",
        encoding="utf-8",
    )
    bad_issues = scan_file(bad, repo_root, restricted, exempt, home=fake_home)
    joined = "\n".join(bad_issues)
    assert joined.count("hardcoded machine-specific path") == 2
    assert f"{out_seg}/{tmp_seg}/..." in joined
    assert len(bad_issues) == 5

    good = repo_root / "tests" / "unit" / "test_good.py"
    good.write_text(
        "\n".join([
            "import os",
            "from pathlib import Path",
            "def test_ok(tmp_path):",
            f'    env = {{**os.environ, "TEMP": str(ROOT / "{out_seg}" / "{tmp_seg}"), "TMP": str(ROOT / "{out_seg}" / "{tmp_seg}")}}',
            f'    assert "C:/{repo_root.name}" not in "clean"',
            r'    synthetic = r"C:\Users\fictional\app\launch.py"',
            "    p = tmp_path / 'fixture.json'",
            "    assert env and p and synthetic",
        ]) + "\n",
        encoding="utf-8",
    )
    assert scan_file(good, repo_root, restricted, exempt, home=fake_home) == []
