"""The dependencies' fingerprint the installers are built with (installer/build.py): it changes with whatever TALYX runs on
and only with that, since an update package is installed over the dependencies its fingerprint names; and the update
package holds the program alone."""

from __future__ import annotations

from pathlib import Path

import pytest

from installer import build

FILES = {
    "python/python.exe": "interpreter",
    "python/Lib/os.py": "os",
    ".venv/pyvenv.cfg": "home = ..\\python",
    ".venv/Scripts/pythonw.exe": "launcher",
    ".venv/Lib/site-packages/pandas/__init__.py": "pandas",
    ".venv/Lib/site-packages/pandas-2.3.0.dist-info/METADATA": "Version: 2.3.0",
    ".venv/Lib/site-packages/pandas-2.3.0.dist-info/RECORD": "pandas/__init__.py,sha256=abc,6",
    ".venv/Lib/site-packages/pynesys_pynecore-6.10.7.dist-info/uv_cache.json": '{"timestamp": 1}',
    ".venv/Lib/site-packages/host/app.py": "host",
    ".venv/Lib/site-packages/talyx_sdk/__init__.py": "sdk",
    ".venv/Lib/site-packages/talyx-0.2.3.dist-info/RECORD": "host/app.py,sha256=x,4\ntalyx_sdk/__init__.py,sha256=y,3\n",
    ".venv/Lib/site-packages/talyx-0.2.3.dist-info/entry_points.txt": "[pyne.plugin]",
    "web/node_modules/react/index.js": "react",
    "web/node_modules/.package-lock.json": '{"version": "0.2.3"}',
    "web/dist/index.html": "page",
    "web/src/main.tsx": "main",
    "modules/quant/runtime/wheels/nautilus_trader.whl": "wheel",
    "modules/quant/runtime/upstream/nautilus_trader.tar.gz": "source",
    "modules/quant/runtime/strategy.identity.json": "identity",
    "modules/quant/backend/runs.py": "runs",
    "host/updates.py": "updates",
    "launch.py": "launch",
    "pyproject.toml": "version = 0.2.3",
}


def tree(root: Path, changes: dict[str, str | None] | None = None) -> Path:
    for name, text in {**FILES, **(changes or {})}.items():
        if text is not None:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def runtime_version(monkeypatch):
    monkeypatch.setattr(build.subprocess, "check_output", lambda *args, **kwargs: "3.13.13\n")


def fingerprint(root: Path, changes: dict[str, str | None] | None = None) -> str:
    return build.dependencies(tree(root, changes))["fingerprint"]


def test_the_same_dependencies_have_the_same_fingerprint_whatever_the_program(tmp_path):
    same = fingerprint(tmp_path / "base")
    program = {
        "host/updates.py": "updates 2", "launch.py": "launch 2", "pyproject.toml": "version = 0.2.4", "web/dist/index.html": "page 2",
        "web/src/new.tsx": "new", "modules/quant/backend/runs.py": None, "modules/quant/runtime/strategy.identity.json": "identity",
        # the project's own copy in the environment is the program's
        ".venv/Lib/site-packages/host/app.py": "host 2", ".venv/Lib/site-packages/host/new.py": "new",
        ".venv/Lib/site-packages/talyx-0.2.4.dist-info/RECORD": "host/app.py,sha256=z,6\n",
    }
    unread = {   # what two builds of the same dependencies write differently, and nothing reads when TALYX runs
        ".venv/pyvenv.cfg": "home = D:\\build-x\\python", ".venv/Lib/site-packages/pandas-2.3.0.dist-info/RECORD": "other",
        ".venv/Lib/site-packages/pynesys_pynecore-6.10.7.dist-info/uv_cache.json": '{"timestamp": 2}',
        ".venv/Lib/site-packages/pynesys_pynecore-6.10.7.dist-info/direct_url.json": '{"url": "file:///D:/build-y/app/pynecore.whl"}',
        "web/node_modules/.package-lock.json": '{"version": "0.2.4"}',
        ".venv/Lib/site-packages/pandas/__pycache__/__init__.cpython-313.pyc": "bytecode", "python/Lib/os.pyc": "bytecode",
    }
    assert fingerprint(tmp_path / "program", program) == same
    assert fingerprint(tmp_path / "unread", unread) == same


@pytest.mark.parametrize("change", [
    {"python/python.exe": "interpreter 3.13.14"},
    {"python/Lib/new.py": "new"},
    {".venv/Lib/site-packages/pandas/__init__.py": "pandas 2.3.1"},
    {".venv/Lib/site-packages/uv/__init__.py": "uv, added by the build"},
    {".venv/Lib/site-packages/talyxx/__init__.py": "a library whose name only starts like the project's"},
    {".venv/Scripts/pythonw.exe": "another launcher"},
    {"web/node_modules/react/index.js": "react 19"},
    {"modules/quant/runtime/wheels/nautilus_trader.whl": "another wheel"},
    {"modules/quant/runtime/upstream/nautilus_trader.tar.gz": "another source"},
    {"web/node_modules/react/index.js": None, "web/node_modules/react/main.js": "react"},   # the same content elsewhere
], ids=lambda change: next(iter(change)))
def test_any_change_in_the_dependencies_changes_the_fingerprint(tmp_path, change):
    assert fingerprint(tmp_path / "changed", change) != fingerprint(tmp_path / "base")


def test_the_update_package_holds_the_program_and_the_projects_copy_in_the_environment_and_nothing_else(tmp_path):
    app = tree(tmp_path / "app", {"dependencies.json": "{}"})
    build.program(app, tmp_path / "update")
    held = sorted(path.relative_to(tmp_path / "update").as_posix() for path in (tmp_path / "update").rglob("*") if path.is_file())
    assert held == sorted([
        ".venv/Lib/site-packages/host/app.py", ".venv/Lib/site-packages/talyx-0.2.3.dist-info/RECORD",
        ".venv/Lib/site-packages/talyx-0.2.3.dist-info/entry_points.txt", ".venv/Lib/site-packages/talyx_sdk/__init__.py",
        "host/updates.py", "launch.py", "modules/quant/backend/runs.py", "modules/quant/runtime/strategy.identity.json",
        "pyproject.toml", "web/dist/index.html", "web/src/main.tsx"])


def test_a_project_that_installs_more_than_the_update_package_replaces_stops_the_build(tmp_path):
    app = tree(tmp_path / "app", {".venv/Lib/site-packages/talyx-0.2.3.dist-info/RECORD": "host/app.py,,\n../../Scripts/talyx.exe,,\n"})
    with pytest.raises(ValueError, match="Scripts/talyx.exe"):
        build.program(app, tmp_path / "update")
