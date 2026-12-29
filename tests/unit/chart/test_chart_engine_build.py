"""Dual-platform PyneCore wheel builder & engine_materials/identity.json integrity tests."""
from __future__ import annotations

import hashlib
import json
import stat
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import pytest

from scripts import build_chart_engine
from scripts.chart_engine import detect_eol, encode_with_eol, verify_and_decode

ENGINE_MATERIALS = Path(__file__).resolve().parents[3] / "modules" / "chart" / "backend" / "engine_materials"
PATCHED_PY_FILES = (
    "pynecore/core/security.py",
    "pynecore/core/live_runner.py",
    "pynecore/core/security_process.py",
    "pynecore/core/script_runner.py",
    "pynecore/core/runner_context.py",
)


def test_engine_materials_dual_platform_wheels_and_identity_integrity() -> None:
    """Verify both win_amd64 and macosx_11_0_arm64 wheels on disk match identity.json & PEP 427 RECORD."""
    identity = build_chart_engine.verify_identity(ENGINE_MATERIALS)
    assert identity["distribution"] == "pynesys-pynecore"
    assert identity["version"] == "6.10.7"
    assert identity["build"] == "8talyx"
    platforms = identity["platforms"]
    assert set(platforms.keys()) == {"win_amd64", "macosx_11_0_arm64"}

    win_whl = ENGINE_MATERIALS / platforms["win_amd64"]["wheel"]
    mac_whl = ENGINE_MATERIALS / platforms["macosx_11_0_arm64"]["wheel"]
    assert win_whl.name == "pynesys_pynecore-6.10.7-8talyx-cp313-cp313-win_amd64.whl"
    assert mac_whl.name == "pynesys_pynecore-6.10.7-8talyx-cp313-cp313-macosx_11_0_arm64.whl"

    # Existing win_amd64 patched wheel identity remains bit-for-bit stable.
    assert platforms["win_amd64"]["wheelSha256"] == "09bb9f6e748d678550ef68e613ca07e69871a2aebd2d5063728fcfdb3a135286"
    assert hashlib.sha256(win_whl.read_bytes()).hexdigest() == platforms["win_amd64"]["wheelSha256"]
    assert hashlib.sha256(mac_whl.read_bytes()).hexdigest() == platforms["macosx_11_0_arm64"]["wheelSha256"]

    with ZipFile(win_whl) as wz, ZipFile(mac_whl) as mz:
        # Patched Python sources preserve CRLF on win_amd64 and LF on macosx_11_0_arm64 with identical content.
        for rel in PATCHED_PY_FILES:
            win_raw = wz.read(rel)
            mac_raw = mz.read(rel)
            assert b"\r\n" in win_raw, f"win_amd64 {rel} must preserve CRLF"
            assert b"\r\n" not in mac_raw, f"macosx_11_0_arm64 {rel} must preserve LF"
            assert win_raw.replace(b"\r\n", b"\n") == mac_raw, f"{rel} differs across platforms after LF normalization"

        # macOS wheel contains executable Darwin .so binaries with POSIX create_system & S_IFREG mode, and no .pyd files.
        mac_infos = mz.infolist()
        mac_so = [info for info in mac_infos if info.filename.endswith(".so")]
        assert len(mac_so) == 2
        assert all(info.create_system == 3 for info in mac_infos)
        assert all((info.external_attr >> 16) == (stat.S_IFREG | 0o755) for info in mac_so)
        assert all(
            (info.external_attr >> 16) == (stat.S_IFREG | 0o644)
            for info in mac_infos
            if not info.filename.endswith(".so")
        )
        assert not any(name.endswith(".pyd") for name in mz.namelist())
        assert not any(name.endswith("/") for name in mz.namelist())

        # Windows wheel preserves create_system == 0 and contains .pyd binaries with no Darwin .so files.
        assert all(info.create_system == 0 for info in wz.infolist())
        assert any(name.endswith(".pyd") for name in wz.namelist())
        assert not any(name.endswith(".so") for name in wz.namelist())


def test_chart_engine_eol_verification_and_tamper_rejection(tmp_path: Path) -> None:
    lf_bytes = b"line1\nline2\n"
    crlf_bytes = b"line1\r\nline2\r\n"
    expected = {
        "\n": hashlib.sha256(lf_bytes).hexdigest(),
        "\r\n": hashlib.sha256(crlf_bytes).hexdigest(),
    }

    assert detect_eol(lf_bytes) == "\n"
    assert detect_eol(crlf_bytes) == "\r\n"

    src_lf, eol_lf = verify_and_decode(lf_bytes, expected, "sample")
    assert src_lf == "line1\nline2\n" and eol_lf == "\n"
    assert encode_with_eol(src_lf, eol_lf) == lf_bytes

    src_crlf, eol_crlf = verify_and_decode(crlf_bytes, expected, "sample")
    assert src_crlf == "line1\nline2\n" and eol_crlf == "\r\n"
    assert encode_with_eol(src_crlf, eol_crlf) == crlf_bytes

    with pytest.raises(ValueError, match="identity differs"):
        verify_and_decode(b"tampered\n", expected, "sample")

    with pytest.raises(ValueError, match="locked upstream wheel identity differs"):
        build_chart_engine.patch_wheel_bytes(b"not-a-valid-wheel", expected_sha256="0" * 64)

    # verify_identity rejects a tampered identity.json digest.
    bad_dir = tmp_path / "materials"
    bad_dir.mkdir()
    orig = json.loads((ENGINE_MATERIALS / "identity.json").read_text(encoding="utf-8"))
    orig["platforms"]["macosx_11_0_arm64"]["wheelSha256"] = "0" * 64
    (bad_dir / "identity.json").write_text(json.dumps(orig), encoding="utf-8")
    for plat_info in orig["platforms"].values():
        (bad_dir / plat_info["wheel"]).write_bytes((ENGINE_MATERIALS / plat_info["wheel"]).read_bytes())
    with pytest.raises(ValueError, match="wheel SHA-256 mismatch"):
        build_chart_engine.verify_identity(bad_dir)

    # verify_identity rejects a macOS wheel lacking create_system=3 or S_IFREG permissions.
    bad_meta_dir = tmp_path / "bad_meta"
    bad_meta_dir.mkdir()
    mac_name = orig["platforms"]["macosx_11_0_arm64"]["wheel"]
    win_name = orig["platforms"]["win_amd64"]["wheel"]
    (bad_meta_dir / win_name).write_bytes((ENGINE_MATERIALS / win_name).read_bytes())
    repacked_path = bad_meta_dir / mac_name
    with ZipFile(ENGINE_MATERIALS / mac_name) as src_z, ZipFile(repacked_path, "w", compression=ZIP_DEFLATED) as dst_z:
        for info in src_z.infolist():
            bad_info = ZipInfo(info.filename, info.date_time)
            bad_info.compress_type = ZIP_DEFLATED
            bad_info.create_system = 0
            bad_info.external_attr = (0o755 if info.filename.endswith(".so") else 0o644) << 16
            dst_z.writestr(bad_info, src_z.read(info.filename))
    tampered_id = json.loads((ENGINE_MATERIALS / "identity.json").read_text(encoding="utf-8"))
    tampered_id["platforms"]["macosx_11_0_arm64"]["wheelSha256"] = hashlib.sha256(repacked_path.read_bytes()).hexdigest()
    (bad_meta_dir / "identity.json").write_text(json.dumps(tampered_id), encoding="utf-8")
    with pytest.raises(ValueError, match="create_system must be 3"):
        build_chart_engine.verify_identity(bad_meta_dir)
