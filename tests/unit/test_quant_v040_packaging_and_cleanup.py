"""v0.4.0 Wave 2C verification: G7 packaging/fetch/license/kernel-launch hygiene and B4 library rerun cancel."""

from __future__ import annotations

import asyncio
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import venv
from pathlib import Path

import pandas as pd
import pytest

from installer import build as installer_build
from modules.quant.native import kernel_launch
from modules.quant.native.strategy_engine import native_bridge
from scripts import build_quant_engine
from tests.unit.test_installer_dependencies import tree as make_installer_tree
from tests.unit.test_quant_edit_protection import research, snapshot

ROOT = Path(__file__).resolve().parents[2]
QUANT_MODULE = ROOT / "modules" / "quant"
ENGINE_DIR = QUANT_MODULE / "native" / "strategy_engine"


def _real_pyd() -> Path:
    found = sorted(ENGINE_DIR.glob("_talyx_quant_engine*.pyd")) + sorted(ENGINE_DIR.glob("_talyx_quant_engine*.so"))
    assert found, "Expected compiled _talyx_quant_engine binary under modules/quant/native/strategy_engine/"
    return found[0]


# ── G7: build_quant_engine, sanitization, licenses, fetch, installer wiring ───


def test_source_hash_and_sanitized_rustflags_ordering():
    h_script = build_quant_engine.compute_source_hash()
    h_bridge = native_bridge.compute_local_source_hash()
    assert h_bridge is not None
    assert h_script == h_bridge
    assert len(h_script) == 64

    flags = build_quant_engine.build_sanitized_rustflags(ROOT, ROOT / "output" / "cargo-target")
    remaps = [tok for tok in flags.split() if tok.startswith("--remap-path-prefix=")]
    prefixes = [tok.removeprefix("--remap-path-prefix=").split("=", 1)[0] for tok in remaps]
    assert prefixes == sorted(prefixes, key=lambda item: (len(item), item))
    home = str(Path(os.environ.get("USERPROFILE") or Path.home()).resolve())
    cargo_home = str(Path(os.environ.get("CARGO_HOME") or (Path(home) / ".cargo")).resolve())
    assert prefixes.index(home) < prefixes.index(cargo_home)
    if os.name == "nt":
        assert "/PDBALTPATH:%_PDB%" in flags


def test_verify_sanitized_binary_passes_real_pyd_and_flags_leaked_paths(tmp_path):
    pyd = _real_pyd()
    assert build_quant_engine.verify_sanitized_binary(pyd, ROOT) == []

    home = str(Path(os.environ.get("USERPROFILE") or Path.home()).resolve())
    bad_utf8 = tmp_path / "bad_utf8.pyd"
    bad_utf8.write_bytes(b"\x00\x01" + home.encode("utf-8") + b"\\secret.rs")
    hits_utf8 = build_quant_engine.verify_sanitized_binary(bad_utf8, ROOT)
    assert any("utf8" in hit for hit in hits_utf8)

    bad_utf16 = tmp_path / "bad_utf16.pyd"
    bad_utf16.write_bytes(b"\x00\x00" + str(ROOT).encode("utf-16-le") + b"\x00\x00")
    hits_utf16 = build_quant_engine.verify_sanitized_binary(bad_utf16, ROOT)
    assert any("utf16le" in hit for hit in hits_utf16)


def test_spdx_evaluator_and_crate_license_audit():
    allowed = frozenset({"Apache-2.0", "Apache-2.0 WITH LLVM-exception", "MIT", "BSD-3-Clause", "Zlib"})
    assert build_quant_engine.eval_spdx_expression("MIT OR Apache-2.0", allowed)
    assert build_quant_engine.eval_spdx_expression("MIT / Apache-2.0", allowed)
    assert build_quant_engine.eval_spdx_expression("(MIT OR GPL-3.0-only) AND Zlib", allowed)
    assert build_quant_engine.eval_spdx_expression("Apache-2.0 WITH LLVM-exception", allowed)
    assert not build_quant_engine.eval_spdx_expression("GPL-3.0-only", allowed)
    assert not build_quant_engine.eval_spdx_expression("MIT AND GPL-3.0-only", allowed)
    assert not build_quant_engine.eval_spdx_expression("", allowed)

    report = build_quant_engine.check_licenses()
    assert report["checked"] >= 50
    assert report["violations"] == []


def test_fetch_prebuilt_from_local_dir_and_http_verifies_sha256_and_source_hash(tmp_path):
    pyd = _real_pyd()
    binary_name = build_quant_engine.expected_binary_name()
    src_hash = build_quant_engine.compute_source_hash()
    raw = pyd.read_bytes()
    good_sha = hashlib.sha256(raw).hexdigest()

    mirror = tmp_path / "mirror"
    bucket = mirror / src_hash[:12]
    bucket.mkdir(parents=True)
    shutil.copy2(pyd, bucket / binary_name)
    manifest = {
        "sourceHash": src_hash,
        "artifacts": {binary_name: {"sha256": good_sha, "path": binary_name}},
    }
    (bucket / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # 1) Local directory fetch with manifest + subprocess load/source_hash verification.
    dest_local = tmp_path / "dest_local"
    installed = build_quant_engine.fetch_prebuilt(source=str(mirror), dest_dir=dest_local, verify_load=True)
    assert installed.name == binary_name
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == good_sha

    # 2) Local HTTP server fetch (zero external network).
    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(mirror), **kwargs)

        def log_message(self, format, *args):  # noqa: A002
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        dest_http = tmp_path / "dest_http"
        installed_http = build_quant_engine.fetch_prebuilt(
            source=f"http://127.0.0.1:{port}",
            dest_dir=dest_http,
            verify_load=True,
        )
        assert installed_http.is_file()
        assert hashlib.sha256(installed_http.read_bytes()).hexdigest() == good_sha
    finally:
        server.shutdown()
        server.server_close()

    # 3) Corrupted SHA-256 must fail and leave destination clean.
    bad_manifest = {
        "sourceHash": src_hash,
        "artifacts": {binary_name: {"sha256": "0" * 64, "path": binary_name}},
    }
    (bucket / "manifest.json").write_text(json.dumps(bad_manifest), encoding="utf-8")
    dest_bad = tmp_path / "dest_bad"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        build_quant_engine.fetch_prebuilt(source=str(mirror), dest_dir=dest_bad, verify_load=False)
    assert not list(dest_bad.glob("*"))

    # 4) Stale sourceHash in manifest must fail.
    stale_manifest = {
        "sourceHash": "f" * 64,
        "artifacts": {binary_name: {"sha256": good_sha, "path": binary_name}},
    }
    (bucket / "manifest.json").write_text(json.dumps(stale_manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="sourceHash mismatch"):
        build_quant_engine.fetch_prebuilt(source=str(mirror), dest_dir=dest_bad, verify_load=False)

    # 5) Missing verification metadata must fail (no unverified install).
    (bucket / "manifest.json").unlink()
    with pytest.raises(ValueError, match="refusing to install unverified"):
        build_quant_engine.fetch_prebuilt(source=str(mirror), dest_dir=dest_bad, verify_load=False)


def test_installer_ships_pyd_in_program_payload_without_changing_dependency_fingerprint(tmp_path, monkeypatch):
    monkeypatch.setattr(installer_build.subprocess, "check_output", lambda *a, **kw: "3.13.13\n")
    assert "crates" not in installer_build.ARCHIVE_PATHS

    base_app = make_installer_tree(tmp_path / "base")
    with_pyd = make_installer_tree(
        tmp_path / "with_pyd",
        {"modules/quant/native/strategy_engine/_talyx_quant_engine.cp313-win_amd64.pyd": "native-binary"},
    )
    assert installer_build.dependencies(base_app)["fingerprint"] == installer_build.dependencies(with_pyd)["fingerprint"]

    update_dir = tmp_path / "update"
    installer_build.program(with_pyd, update_dir)
    assert (update_dir / "modules/quant/native/strategy_engine/_talyx_quant_engine.cp313-win_amd64.pyd").is_file()
    assert not any(p.name.startswith("_talyx_quant_engine") for p in (with_pyd / ".venv").rglob("*"))

    captured: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(installer_build, "run", lambda *args, **kwargs: captured.append((args, kwargs)))
    dest = installer_build.build_quant_engine(with_pyd, with_pyd / ".venv/Scripts/python.exe", repo_root=ROOT)
    assert dest == with_pyd / "modules/quant/native/strategy_engine"
    assert len(captured) == 1
    cmd = [str(part) for part in captured[0][0]]
    assert "--build" in cmd
    assert "--repo-root" in cmd
    assert cmd[cmd.index("--repo-root") + 1] == str(ROOT)
    assert str(dest) in cmd


def test_source_hash_includes_build_rs_and_installed_mode_skips_source_hash(tmp_path, monkeypatch):
    crate_copy = tmp_path / "crate"
    (crate_copy / "src").mkdir(parents=True)
    (crate_copy / "src" / "lib.rs").write_text("pub fn x() {}\n", encoding="utf-8")
    (crate_copy / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    (crate_copy / "build.rs").write_text("fn main() {}\n", encoding="utf-8")

    h1 = native_bridge.compute_local_source_hash(crate_copy)
    assert h1 == build_quant_engine.compute_source_hash(crate_copy)

    # Editing build.rs MUST change the source hash in both native_bridge and build_quant_engine
    (crate_copy / "build.rs").write_text("fn main() { /* v2 */ }\n", encoding="utf-8")
    h2 = native_bridge.compute_local_source_hash(crate_copy)
    assert h2 == build_quant_engine.compute_source_hash(crate_copy)
    assert h2 != h1

    # Installed build (no crates/ directory -> _crate_root() returns None): skips source_hash check while checking ABI
    class _FakeMod:
        def abi_version(self) -> int:
            return native_bridge.EXPECTED_ABI_VERSION

        def source_hash(self) -> str:
            raise AssertionError("source_hash() must not be required when crates/ source tree is absent")

    monkeypatch.setattr(native_bridge, "_CACHED_MODULE", None)
    monkeypatch.setattr(native_bridge, "_crate_root", lambda: None)
    monkeypatch.setattr(native_bridge.importlib, "import_module", lambda *_a, **_kw: _FakeMod())
    loaded = native_bridge.load_rust_engine(verify_source_hash=True)
    assert loaded.abi_version() == native_bridge.EXPECTED_ABI_VERSION
    monkeypatch.setattr(native_bridge, "_CACHED_MODULE", None)


def test_kernel_launch_path_imports_rust_engine_in_host_and_derived_overlay_env(tmp_path):
    probe = (
        "import pathlib, sys; "
        "sys.path.insert(0, str(pathlib.Path(sys.argv[1]).parent)); "
        "import kernel_launch; "
        "kernel_launch.configure_sys_path([sys.argv[2]], here=pathlib.Path(sys.argv[1]).parent); "
        "assert str(pathlib.Path(sys.argv[1]).parent) not in sys.path; "
        "from native.strategy_engine import native_bridge; "
        "mod = native_bridge.load_rust_engine(verify_source_hash=True); "
        "print(mod.abi_version(), mod.source_hash(), pathlib.Path(mod.__file__).resolve())"
    )
    launch_file = str(Path(kernel_launch.__file__).resolve())
    expected_hash = build_quant_engine.compute_source_hash()

    # 1) Host .venv subprocess
    host_out = subprocess.check_output(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", probe, launch_file, str(QUANT_MODULE)],
        encoding="utf-8",
    ).strip()
    abi_s, hash_s, file_s = host_out.split(" ", 2)
    assert int(abi_s) == build_quant_engine.EXPECTED_ABI_VERSION
    assert hash_s == expected_hash
    assert Path(file_s).parent == ENGINE_DIR.resolve()

    # 2) Simulated derived Quant overlay virtual environment (isolated site-packages, shared base Python 3.13)
    overlay_dir = tmp_path / "quant_overlay_venv"
    venv.EnvBuilder(system_site_packages=False, with_pip=False).create(overlay_dir)
    overlay_python = overlay_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert overlay_python.is_file()
    overlay_out = subprocess.check_output(
        [str(overlay_python), "-I", "-B", "-X", "utf8", "-c", probe, launch_file, str(QUANT_MODULE)],
        encoding="utf-8",
    ).strip()
    abi_o, hash_o, file_o = overlay_out.split(" ", 2)
    assert int(abi_o) == build_quant_engine.EXPECTED_ABI_VERSION
    assert hash_o == expected_hash
    assert Path(file_o).parent == ENGINE_DIR.resolve()


# ── B4: Quant library recompute cancellation & terminal state ─────────────────


def _setup_slow_rerun_snapshot(app, tmp_path: Path):
    """Publish v1 of a signal snapshot whose code blocks on a gate file when rerun."""
    from tests.unit.test_quant_signal_alloc_review_fixes import _make_bars_and_info

    bars, info = _make_bars_and_info(n_days=90)
    freeze = app.freeze_store.write_freeze(
        fingerprint_payload={"b4_cancel": True},
        timeframe="1d",
        start_date=info["coverage"]["start"],
        end_date=info["coverage"]["end"],
        bars=bars,
        info=info,
    )
    gate = tmp_path / "slow.gate"
    started = tmp_path / "started.flag"
    code = f"""from pathlib import Path
import time

GATE = Path({str(gate)!r})
STARTED = Path({str(started)!r})

def compute(data):
    if GATE.exists():
        STARTED.write_text("running", encoding="utf-8")
        deadline = time.monotonic() + 20.0
        while GATE.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    return data.close.pct_change(5)
"""
    obj = app.store.create(
        {
            "kind": "signal",
            "mode": "code",
            "data": {"freezeId": freeze["freezeId"]},
            "code": code,
            "run": {"filters": {"newListingDays": 0, "illiquidPercentile": 0.0}},
        },
        workspace_id="A",
    )
    return obj, gate, started


@pytest.mark.parametrize("cancel_mode", ["manage_run", "task_cancel"])
def test_library_rerun_midway_cancel_reaches_cancelled_without_dirty_artifacts(tmp_path, cancel_mode):
    async def scenario():
        with research(tmp_path) as app:
            obj, gate, started = _setup_slow_rerun_snapshot(app, tmp_path)
            handlers = app.ctx.handlers

            run1 = await handlers["start_run"]({"objectId": obj["id"]}, None)
            v1 = await handlers["publish_snapshot"](
                {"source": "from_run", "runId": run1["runId"], "name": "cancel_target"},
                None,
            )
            v1_frame = app.library.store.read_values_frame(v1["versionId"])
            values_before = sorted(p.name for p in app.library.store.values_root.iterdir())

            # Enable slow gate so the rerun blocks inside the worker subprocess.
            gate.write_text("block", encoding="utf-8")
            rerun_task = asyncio.create_task(
                handlers["publish_snapshot"](
                    {"source": "rerun", "itemId": v1["itemId"], "baseVersionId": v1["versionId"]},
                    None,
                )
            )

            deadline = time.monotonic() + 15.0
            while not started.exists():
                assert not rerun_task.done(), f"rerun finished prematurely: {rerun_task.exception()}"
                assert time.monotonic() < deadline, "Timed out waiting for rerun worker to enter compute()"
                await asyncio.sleep(0.05)

            active_runs = [
                r for r in app.run_store.list_for_object(obj["id"], workspace_id="A")
                if r["id"] != run1["runId"]
            ]
            assert len(active_runs) == 1
            rerun_id = active_runs[0]["id"]
            assert active_runs[0]["state"] in {"queued", "preparing", "running"}

            t0 = time.monotonic()
            if cancel_mode == "manage_run":
                cancel_res = await handlers["manage_run"]({"op": "cancel", "runId": rerun_id}, None)
                assert cancel_res["state"] == "cancelled"
            else:
                rerun_task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(rerun_task, timeout=10.0)
            elapsed = time.monotonic() - t0
            assert elapsed < 10.0, f"Cancel took too long ({elapsed:.2f}s); worker was not terminated"

            # Terminal state MUST be cancelled (never stuck in running, never completed/failed).
            final_run = app.run_store.get(rerun_id)
            assert final_run["state"] == "cancelled"

            # Zero leaked run_pending refs, zero dirty value dirs, original v1 intact.
            refs = app.library.store.version_refs(v1["versionId"])
            assert not any(ref["ownerKind"] == "run_pending" for ref in refs)
            assert len(app.library.store.list_versions(v1["itemId"])) == 1
            assert sorted(p.name for p in app.library.store.values_root.iterdir()) == values_before
            pd.testing.assert_frame_equal(app.library.store.read_values_frame(v1["versionId"]), v1_frame)

            # Removing the slow gate allows a fresh rerun to complete cleanly as v2.
            gate.unlink()
            v2 = await handlers["publish_snapshot"](
                {"source": "rerun", "itemId": v1["itemId"], "baseVersionId": v1["versionId"]},
                None,
            )
            assert v2["version"] == 2
            assert v2["baseVersionId"] == v1["versionId"]
            assert len(app.library.store.list_versions(v1["itemId"])) == 2

    asyncio.run(scenario())


def test_library_publish_transaction_abort_and_interrupted_orphan_cleanup(tmp_path, monkeypatch):
    with research(tmp_path) as app:
        v1_id = snapshot(app, "Original")
        v1_frame = app.library.store.read_values_frame(v1_id)
        before_dirs = {p.name for p in app.library.store.values_root.iterdir()}

        # Simulate cancellation right before transaction commit inside publish_from_frame.
        def boom(*_args, **_kwargs):
            raise asyncio.CancelledError("cancelled during commit")

        monkeypatch.setattr(app.records.triggers, "record_snapshot_published", boom)
        frame = pd.DataFrame({"date": ["2024-06-14"], "availableAt": ["2024-06-14T20:00:00Z"], "value": [2.0]})
        with pytest.raises(asyncio.CancelledError):
            app.library.publish_from_frame(
                kind="signal",
                name="Original",
                values=frame,
                source_kind="rerun",
                workspace_id="A",
            )

        # Rollback must leave zero orphan directories and preserve original v1.
        after_dirs = {p.name for p in app.library.store.values_root.iterdir()}
        assert after_dirs == before_dirs
        pd.testing.assert_frame_equal(app.library.store.read_values_frame(v1_id), v1_frame)

        # Orphaned sv_* directory + transient run_pending ref must be swept by release_interrupted_tasks().
        orphan_dir = app.library.store.values_root / "sv_orphan_deadbeef"
        orphan_dir.mkdir(parents=True)
        (orphan_dir / "values.parquet").write_bytes(b"corrupt")
        app.library.store.sync_owner_refs(
            owner_id="rerun-dead",
            workspace_id="A",
            owner_kind="run_pending",
            owner_name="Original",
            bindings=[(v1_id, "rerun")],
        )
        app.library.store.release_interrupted_tasks()
        assert not orphan_dir.exists()
        assert (app.library.store.values_root / v1_id).is_dir()
        assert app.library.store.version_refs(v1_id) == []


def test_review_a_m7_encoded_rustflags_space_paths_installer_archive_and_build_rs(tmp_path, monkeypatch):
    """A-M7: CARGO_ENCODED_RUSTFLAGS supports paths with spaces, installer exports crate from commit, build.rs watches src dir."""
    # 1) Paths containing spaces remain intact in 0x1f-delimited CARGO_ENCODED_RUSTFLAGS
    spaced_repo = tmp_path / "My Repo With Spaces"
    spaced_target = tmp_path / "Cargo Target Dir"
    encoded = build_quant_engine.build_sanitized_encoded_rustflags(spaced_repo, spaced_target)
    tokens = encoded.split("\x1f")
    assert f"--remap-path-prefix={spaced_repo.resolve()}=/repo" in tokens
    assert f"--remap-path-prefix={spaced_target.resolve()}=/target" in tokens
    if os.name == "nt":
        assert "-C" in tokens and "link-arg=/PDBALTPATH:%_PDB%" in tokens

    # 2) build_engine() sets CARGO_ENCODED_RUSTFLAGS and clears RUSTFLAGS (even when external env sets both)
    fake_repo = tmp_path / "Repo With Space"
    fake_crate = fake_repo / "crates" / "talyx_quant_engine"
    fake_crate.mkdir(parents=True)
    (fake_crate / "Cargo.toml").write_text('[package]\nname = "talyx_quant_engine"\n', encoding="utf-8")
    fake_target = tmp_path / "target_out"
    (fake_target / "release").mkdir(parents=True)
    lib_name = "talyx_quant_engine.dll" if os.name == "nt" else ("libtalyx_quant_engine.dylib" if sys.platform == "darwin" else "libtalyx_quant_engine.so")
    (fake_target / "release" / lib_name).write_bytes(b"fake-sanitized-binary")

    seen_env: dict[str, str] = {}

    def _fake_subproc_run(cmd, *, cwd=None, env=None, check=True):
        seen_env.update(env or {})

    monkeypatch.setenv("RUSTFLAGS", "--evil-override")
    monkeypatch.setenv("CARGO_ENCODED_RUSTFLAGS", "--stale-encoded")
    monkeypatch.setattr(build_quant_engine, "find_cargo", lambda: Path("cargo"))
    monkeypatch.setattr(build_quant_engine.subprocess, "run", _fake_subproc_run)
    dest_out = tmp_path / "dest_pyd"
    out_pyd = build_quant_engine.build_engine(
        repo_root=fake_repo,
        dest_dir=dest_out,
        cargo_target_dir=fake_target,
        verify_sanitized=False,
    )
    assert out_pyd.is_file()
    assert "RUSTFLAGS" not in seen_env
    assert "\x1f" in seen_env["CARGO_ENCODED_RUSTFLAGS"]
    assert f"--remap-path-prefix={fake_repo.resolve()}=/repo" in seen_env["CARGO_ENCODED_RUSTFLAGS"].split("\x1f")

    # 3) installer/build.py with commit= exports crates/talyx_quant_engine from git archive (never dirty workspace)
    work_dir = tmp_path / "inst_work"
    app_dir = work_dir / "app"
    app_dir.mkdir(parents=True)
    captured_cmds: list[tuple[tuple, dict]] = []

    def _fake_inst_run(*args, **kwargs):
        captured_cmds.append((args, kwargs))
        if len(args) >= 3 and str(args[0]) == "git" and str(args[1]) == "archive":
            import tarfile

            out_tar = Path(args[3])
            with tarfile.open(out_tar, "w") as tf:
                import io

                for rel in ("crates/talyx_quant_engine/Cargo.toml", "scripts/build_quant_engine.py"):
                    data = b"# archived\n"
                    ti = tarfile.TarInfo(name=rel)
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))

    monkeypatch.setattr(installer_build, "run", _fake_inst_run)
    installer_build.build_quant_engine(app_dir, app_dir / ".venv/Scripts/python.exe", repo_root=ROOT, commit="HEAD", work=work_dir)
    assert len(captured_cmds) == 2
    assert str(captured_cmds[0][0][0]) == "git" and str(captured_cmds[0][0][1]) == "archive"
    assert "crates/talyx_quant_engine" in [str(x) for x in captured_cmds[0][0]]
    build_cmd = [str(x) for x in captured_cmds[1][0]]
    exported_root = str(work_dir / "quant-engine-src")
    assert build_cmd[build_cmd.index("--repo-root") + 1] == exported_root

    # 4) build.rs emits directory-level cargo:rerun-if-changed for src/ so file additions/deletions retrigger hashing
    build_rs_text = (ROOT / "crates" / "talyx_quant_engine" / "build.rs").read_text(encoding="utf-8")
    assert "cargo:rerun-if-changed={rel_dir}" in build_rs_text
    assert "dirs.push(dir.to_path_buf())" in build_rs_text
