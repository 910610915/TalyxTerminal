"""Unit tests for installer/build_macos.py pure helpers, metadata pins, bundle staging, and POSIX venv sanitization."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import plistlib
import re
import tarfile
import zipfile
from pathlib import Path

import pytest

from installer import build as win_build
from installer import build_macos

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MACHO_64_LE = b"\xcf\xfa\xed\xfe" + b"\x00" * 60


class _SymlinkFixture:
    """Create real OS symlinks where permitted; on unprivileged Windows, simulate symlink metadata cleanly."""

    def __init__(self, monkeypatch):
        self._monkeypatch = monkeypatch
        self._virtual: dict[Path, str] = {}
        self._patched = False

    def _enable_virtual(self) -> None:
        if self._patched:
            return
        self._patched = True
        virtual = self._virtual
        real_readlink = os.readlink
        real_is_symlink = Path.is_symlink
        real_resolve = Path.resolve
        real_unlink = Path.unlink

        def _norm_key(p: Path | str) -> Path:
            return Path(os.path.abspath(str(p)))

        def fake_symlink(src, dst, target_is_directory=False):
            dst_path = Path(dst)
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_bytes(b"")
            virtual[_norm_key(dst_path)] = str(src)

        def fake_readlink(path):
            key = _norm_key(path)
            if key in virtual:
                return virtual[key]
            return real_readlink(path)

        def fake_is_symlink(self: Path) -> bool:
            if _norm_key(self) in virtual:
                return True
            return real_is_symlink(self)

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            cur = self
            seen: set[Path] = set()
            while True:
                key = _norm_key(cur)
                if key not in virtual:
                    return real_resolve(cur, strict=strict)
                if key in seen:
                    raise RuntimeError(f"Symlink loop: {cur}")
                seen.add(key)
                target = virtual[key]
                cur = Path(target) if (target.startswith("/") or os.path.isabs(target)) else (cur.parent / target)

        def fake_unlink(self: Path, missing_ok: bool = False) -> None:
            virtual.pop(_norm_key(self), None)
            real_unlink(self, missing_ok=missing_ok)

        self._monkeypatch.setattr(os, "symlink", fake_symlink)
        self._monkeypatch.setattr(os, "readlink", fake_readlink)
        self._monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
        self._monkeypatch.setattr(Path, "resolve", fake_resolve)
        self._monkeypatch.setattr(Path, "unlink", fake_unlink)

    def make(self, target: str | Path, link_path: Path) -> None:
        if self._patched:
            os.symlink(str(target), link_path)
            return
        try:
            os.symlink(str(target), link_path)
        except OSError:
            self._enable_virtual()
            os.symlink(str(target), link_path)


def test_macos_installer_pins_are_valid_sha256_and_aligned_with_windows():
    assert build_macos.ELECTRON_VERSION == win_build.ELECTRON_VERSION == "35.7.5"
    assert build_macos.ELECTRON_ARCHIVE_NAME == "electron-v35.7.5-darwin-arm64.zip"
    assert _SHA256_RE.fullmatch(build_macos.ELECTRON_HASH) is not None
    assert build_macos.ELECTRON_HASH != win_build.ELECTRON_HASH

    # macOS uv wheel uses exact same uv version as Windows build.py and has a real 64-hex SHA-256 pin.
    win_uv_ver = re.search(r"uv-([0-9.]+)-", win_build.UV_WHEEL)
    mac_uv_ver = re.search(r"uv-([0-9.]+)-py3-none-macosx_11_0_arm64\.whl#sha256=([0-9a-f]{64})$", build_macos.UV_WHEEL)
    assert win_uv_ver is not None and mac_uv_ver is not None
    assert mac_uv_ver.group(1) == win_uv_ver.group(1)

    # libomp tarball, dylib, and license hashes are all valid 64-hex SHA-256 digests.
    assert _SHA256_RE.fullmatch(build_macos.LIBOMP_TARBALL_HASH) is not None
    assert _SHA256_RE.fullmatch(build_macos.LIBOMP_DYLIB_HASH) is not None
    assert _SHA256_RE.fullmatch(build_macos.LIBOMP_LICENSE_HASH) is not None

    # Thin app shim delegates to ../desktop/dist/main.cjs inside Contents/Resources/.
    pkg = json.loads(build_macos.ELECTRON_APP_SHIM["package.json"].decode("utf-8"))
    assert pkg["productName"] == "TALYX"
    assert pkg["main"] == "index.cjs"
    assert build_macos.ELECTRON_APP_SHIM["index.cjs"] == b'require("../desktop/dist/main.cjs");\n'


def test_info_plist_and_helper_plist_generation():
    base = {"CFBundlePackageType": "APPL", "CFBundleName": "Electron", "CFBundleExecutable": "Electron"}
    plist = build_macos.build_info_plist(base, version="0.5.0")
    assert plist["CFBundleName"] == "TALYX"
    assert plist["CFBundleDisplayName"] == "TALYX"
    assert plist["CFBundleExecutable"] == "TALYX"
    assert plist["CFBundleIdentifier"] == "com.talyx.desktop"
    assert plist["CFBundleIconFile"] == "talyx.icns"
    assert plist["CFBundleShortVersionString"] == "0.5.0"
    assert plist["CFBundleVersion"] == "0.5.0"
    assert plist["LSMinimumSystemVersion"] == "14.0"
    assert plist["NSHighResolutionCapable"] is True

    for suffix, bid_suffix in build_macos.HELPER_SPECS:
        hp = build_macos.build_helper_info_plist(
            {"CFBundleName": f"Electron {suffix}"},
            helper_suffix=suffix,
            bundle_id_suffix=bid_suffix,
        )
        assert hp["CFBundleName"] == f"TALYX {suffix}"
        assert hp["CFBundleExecutable"] == f"TALYX {suffix}"
        assert hp["CFBundleIdentifier"] == f"com.talyx.desktop.{bid_suffix}"


def test_stage_electron_app_rebrands_bundle_helpers_icon_and_shim(tmp_path: Path, monkeypatch):
    # Create synthetic official Electron macOS zip matching real Electron.app layout.
    zip_path = tmp_path / "electron-v35.7.5-darwin-arm64.zip"
    base_plist = plistlib.dumps({"CFBundleName": "Electron", "CFBundleExecutable": "Electron"}, fmt=plistlib.FMT_XML)
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("Electron.app/Contents/Info.plist", base_plist)
        zf.writestr("Electron.app/Contents/PkgInfo", b"APPL????")
        zf.writestr("Electron.app/Contents/MacOS/Electron", b"MAIN-BIN")
        zf.writestr("Electron.app/Contents/Resources/electron.icns", b"OLD-ICON")
        zf.writestr("Electron.app/Contents/Resources/default_app.asar", b"DEFAULT-ASAR")
        zf.writestr("Electron.app/Contents/Resources/en.lproj/InfoPlist.strings", b"EN")
        zf.writestr("Electron.app/Contents/Frameworks/Electron Framework.framework/Electron Framework", b"FW-BIN")
        for suffix, _bid in build_macos.HELPER_SPECS:
            hp = plistlib.dumps({"CFBundleName": f"Electron {suffix}", "CFBundleExecutable": f"Electron {suffix}"}, fmt=plistlib.FMT_XML)
            zf.writestr(f"Electron.app/Contents/Frameworks/Electron {suffix}.app/Contents/Info.plist", hp)
            zf.writestr(f"Electron.app/Contents/Frameworks/Electron {suffix}.app/Contents/MacOS/Electron {suffix}", f"BIN-{suffix}".encode())

    fake_hash = hashlib.sha256(zip_path.read_bytes()).hexdigest()
    monkeypatch.setattr(build_macos, "ELECTRON_HASH", fake_hash)

    icon_path = tmp_path / "talyx.icns"
    icon_path.write_bytes(b"ICNS-TALYX-BYTES")

    app_bundle, archive, renames, generated = build_macos.stage_electron_app(
        tmp_path / "work",
        version="0.5.1",
        icon_path=icon_path,
        electron_zip=zip_path,
    )
    assert archive == zip_path
    assert app_bundle.name == "TALYX.app"
    assert (app_bundle / "Contents/MacOS/TALYX").read_bytes() == b"MAIN-BIN"
    assert not (app_bundle / "Contents/MacOS/Electron").exists()
    assert (app_bundle / "Contents/Resources/talyx.icns").read_bytes() == b"ICNS-TALYX-BYTES"
    assert not (app_bundle / "Contents/Resources/electron.icns").exists()
    assert not (app_bundle / "Contents/Resources/default_app.asar").exists()
    assert (app_bundle / "Contents/Resources/app/index.cjs").read_bytes() == build_macos.ELECTRON_APP_SHIM["index.cjs"]

    parsed_plist = plistlib.loads((app_bundle / "Contents/Info.plist").read_bytes())
    assert parsed_plist["CFBundleIdentifier"] == "com.talyx.desktop"
    assert parsed_plist["CFBundleShortVersionString"] == "0.5.1"
    assert renames["Contents/MacOS/TALYX"] == "Contents/MacOS/Electron"
    assert "Contents/Info.plist" in generated
    assert "Contents/Resources/talyx.icns" in generated
    assert "Contents/Resources/app/index.cjs" in generated

    for suffix, bid in build_macos.HELPER_SPECS:
        helper_bin = app_bundle / f"Contents/Frameworks/TALYX {suffix}.app/Contents/MacOS/TALYX {suffix}"
        assert helper_bin.read_bytes() == f"BIN-{suffix}".encode()
        helper_plist = plistlib.loads(
            (app_bundle / f"Contents/Frameworks/TALYX {suffix}.app/Contents/Info.plist").read_bytes()
        )
        assert helper_plist["CFBundleIdentifier"] == f"com.talyx.desktop.{bid}"
        assert renames[f"Contents/Frameworks/TALYX {suffix}.app/Contents/MacOS/TALYX {suffix}"] == (
            f"Contents/Frameworks/Electron {suffix}.app/Contents/MacOS/Electron {suffix}"
        )


def test_compute_lightgbm_rpath_and_sanitize_posix_venv(tmp_path: Path, monkeypatch):
    resources = tmp_path / "TALYX.app/Contents/Resources"
    lgbm_dylib = resources / ".venv/lib/python3.13/site-packages/lightgbm/lib/lib_lightgbm.dylib"
    lib_dir = resources / "lib"
    lgbm_dylib.parent.mkdir(parents=True)
    lib_dir.mkdir(parents=True)

    assert build_macos.compute_lightgbm_rpath(lgbm_dylib, lib_dir) == "@loader_path/../../../../../../lib"

    # Create bundled python/bin/python3.13 and absolute + relative .venv/bin symlinks.
    py_bin = resources / "python/bin/python3.13"
    py_bin.parent.mkdir(parents=True)
    py_bin.write_bytes(_MACHO_64_LE)
    venv_bin = resources / ".venv/bin"
    venv_bin.mkdir(parents=True)

    links = _SymlinkFixture(monkeypatch)
    links.make(py_bin.resolve(), venv_bin / "python3.13")
    links.make(py_bin.resolve(), venv_bin / "python3")
    links.make("python3.13", venv_bin / "python")

    # sanitize_posix_venv omits `home = ...` (no CWD-relative home), ensures include-system-site-packages = false,
    # rewrites absolute .venv/bin symlinks to relative paths, and strips build-dir direct_url.json.
    (resources / ".venv/pyvenv.cfg").write_text(
        "home = /Users/runner/build/python/bin\n"
        "implementation = CPython\n"
        "version_info = 3.13.14\n"
        "relocatable = true\n",
        encoding="utf-8",
    )
    dist_info = resources / ".venv/lib/python3.13/site-packages/talyx-0.5.0.dist-info"
    dist_info.mkdir(parents=True)
    (dist_info / "direct_url.json").write_text(
        json.dumps({"url": resources.resolve().as_uri()}),
        encoding="utf-8",
    )
    (dist_info / "RECORD").write_text(
        "talyx-0.5.0.dist-info/METADATA,sha256=abc,10\n"
        "talyx-0.5.0.dist-info/direct_url.json,sha256=def,20\n",
        encoding="utf-8",
    )

    build_macos.sanitize_posix_venv(resources)

    cfg_text = (resources / ".venv/pyvenv.cfg").read_text(encoding="utf-8")
    assert "home =" not in cfg_text
    assert "../python/bin" not in cfg_text
    assert "/Users/runner" not in cfg_text
    assert "include-system-site-packages = false" in cfg_text
    assert "version_info = 3.13.14" in cfg_text
    assert "relocatable = true" in cfg_text

    assert os.readlink(venv_bin / "python3.13") == "../../python/bin/python3.13"
    assert os.readlink(venv_bin / "python3") == "../../python/bin/python3.13"
    assert os.readlink(venv_bin / "python") == "python3.13"
    assert (venv_bin / "python").resolve() == py_bin.resolve()

    assert not (dist_info / "direct_url.json").exists()
    assert "direct_url.json" not in (dist_info / "RECORD").read_text(encoding="utf-8")

    # Absolute symlink escaping resources_dir MUST fail loudly.
    outside_target = tmp_path / "outside_python"
    outside_target.write_bytes(_MACHO_64_LE)
    links.make(outside_target.resolve(), venv_bin / "python_escape")
    with pytest.raises(RuntimeError, match="escapes bundle resources"):
        build_macos.sanitize_posix_venv(resources)


def test_patch_lightgbm_rpath_strips_arbitrary_homebrew_paths_and_asserts_post_state(tmp_path: Path):
    resources = tmp_path / "TALYX.app/Contents/Resources"
    lgbm_dylib = resources / ".venv/lib/python3.13/site-packages/lightgbm/lib/lib_lightgbm.dylib"
    lib_dir = resources / "lib"
    lgbm_dylib.parent.mkdir(parents=True)
    lib_dir.mkdir(parents=True)
    lgbm_dylib.write_bytes(_MACHO_64_LE)
    (lib_dir / "libomp.dylib").write_bytes(_MACHO_64_LE)

    # Stateful fake Mach-O header tracker exercised by patch_lightgbm_rpath()
    deps = ["/opt/homebrew/Cellar/libomp/19.1.0/lib/libomp.dylib", "/usr/lib/libSystem.B.dylib"]
    rpaths = [
        "/opt/homebrew/Cellar/libomp/19.1.0/lib",
        "/opt/homebrew/lib",
        "/usr/local/opt/libomp/lib",
        "/opt/local/lib/libomp",
    ]
    commands: list[list[str]] = []

    def fake_otool(args: list[str]) -> str:
        if args[1] == "-L":
            return f"{lgbm_dylib}:\n" + "\n".join(f"\t{d} (compatibility version 1.0.0)" for d in deps) + "\n"
        assert args[1] == "-l"
        blocks = []
        for idx, rp in enumerate(rpaths):
            blocks.append(f"Load command {idx}\n      cmd LC_RPATH\n  cmdsize 48\n     path {rp} (offset 12)\n")
        return "".join(blocks)

    def fake_int(args: list[str]) -> None:
        commands.append(list(args))
        if args[1] == "-change":
            old, new = args[2], args[3]
            deps[:] = [new if d == old else d for d in deps]
        elif args[1] == "-delete_rpath":
            rpaths.remove(args[2])
        elif args[1] == "-add_rpath":
            rpaths.append(args[2])

    patched = build_macos.patch_lightgbm_rpath(resources, otool_runner=fake_otool, install_name_tool_runner=fake_int)
    assert patched == lgbm_dylib
    assert deps == ["@rpath/libomp.dylib", "/usr/lib/libSystem.B.dylib"]
    assert rpaths == ["@loader_path/../../../../../../lib"]
    assert any(cmd[1] == "-delete_rpath" and cmd[2] == "/opt/homebrew/Cellar/libomp/19.1.0/lib" for cmd in commands)
    assert any(cmd[1] == "-delete_rpath" and cmd[2] == "/opt/homebrew/lib" for cmd in commands)

    # Post-patch assertion fails closed if any /opt/homebrew rpath remains.
    def broken_otool(args: list[str]) -> str:
        if args[1] == "-L":
            return f"{lgbm_dylib}:\n\t@rpath/libomp.dylib (compatibility version 1.0.0)\n"
        return (
            "Load command 0\n      cmd LC_RPATH\n     path /opt/homebrew/lib (offset 12)\n"
            "Load command 1\n      cmd LC_RPATH\n     path @loader_path/../../../../../../lib (offset 12)\n"
        )

    with pytest.raises(RuntimeError, match="forbidden external rpaths"):
        build_macos.patch_lightgbm_rpath(resources, otool_runner=broken_otool, install_name_tool_runner=lambda _a: None)


def test_macho_detection_and_macos_14_minos_validator(tmp_path: Path):
    resources = tmp_path / "TALYX.app/Contents/Resources"
    ok_so = resources / ".venv/lib/python3.13/site-packages/orjson/orjson.cpython-313-darwin.so"
    bad_so = resources / ".venv/lib/python3.13/site-packages/debugpy/_vendored/attach.so"
    rust_so = resources / "modules/quant/native/strategy_engine/_talyx_quant_engine.cpython-313-darwin.so"
    omp_dylib = resources / "lib/libomp.dylib"
    java_cls = resources / ".venv/lib/python3.13/site-packages/demo/Test.class"
    py_script = resources / ".venv/bin/activate"
    for p in (ok_so, bad_so, rust_so, omp_dylib, java_cls, py_script):
        p.parent.mkdir(parents=True, exist_ok=True)
    ok_so.write_bytes(_MACHO_64_LE)
    bad_so.write_bytes(_MACHO_64_LE)
    rust_so.write_bytes(_MACHO_64_LE)
    # Universal fat binary (2 slices)
    omp_dylib.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x02" + b"\x00" * 32)
    # Java .class starts with CAFEBABE + class version (0x00000041 = 65 > 20 and .class suffix)
    java_cls.write_bytes(b"\xca\xfe\xba\xbe\x00\x00\x00\x41" + b"\x00" * 32)
    py_script.write_text("#!/bin/sh\n", encoding="utf-8")

    assert build_macos.is_macho_file(ok_so) is True
    assert build_macos.is_macho_file(omp_dylib) is True
    assert build_macos.is_macho_file(java_cls) is False
    assert build_macos.is_macho_file(py_script) is False

    assert build_macos.parse_macho_minos("cmd LC_BUILD_VERSION\n platform 1\n minos 11.0\n sdk 15.2\n") == [(11, 0, 0)]
    assert build_macos.parse_macho_minos("cmd LC_VERSION_MIN_MACOSX\n cmdsize 16\n version 10.15\n sdk 11.1\n") == [
        (10, 15, 0)
    ]
    assert build_macos.parse_macho_minos("cmd LC_BUILD_VERSION\n minos 14.1.2\n") == [(14, 1, 2)]

    # Fail when any binary reports minos > 14.0
    def inspect_with_bad(path: Path) -> str:
        if path == bad_so:
            return "Load command 8\n cmd LC_BUILD_VERSION\n platform 1\n minos 15.0\n sdk 15.2\n"
        return "Load command 8\n cmd LC_BUILD_VERSION\n platform 1\n minos 14.0\n sdk 15.2\n"

    violations = build_macos.verify_macho_deployment_target(resources, inspect_output=inspect_with_bad)
    assert len(violations) == 1
    assert "attach.so" in violations[0] and "15.0" in violations[0]

    # Clean pass when all Mach-O binaries are <= 14.0
    assert (
        build_macos.verify_macho_deployment_target(
            resources,
            inspect_output=lambda _p: "cmd LC_BUILD_VERSION\n minos 11.0\n sdk 14.5\n",
        )
        == []
    )


def test_ad_hoc_sign_runs_xattr_first_and_signs_inside_out_without_deep(tmp_path: Path, monkeypatch):
    app = tmp_path / "TALYX.app"
    resources = app / "Contents/Resources"
    libomp = resources / "lib/libomp.dylib"
    lgbm = resources / ".venv/lib/python3.13/site-packages/lightgbm/lib/lib_lightgbm.dylib"
    rust_so = resources / "modules/quant/native/strategy_engine/_talyx_quant_engine.cpython-313-darwin.so"
    py_bin = resources / "python/bin/python3.13"
    fw = app / "Contents/Frameworks/Electron Framework.framework"
    fw_ffmpeg = fw / "Versions/A/Libraries/libffmpeg.dylib"
    fw_main = fw / "Versions/A/Electron Framework"
    helper = app / "Contents/Frameworks/TALYX Helper.app"
    helper_bin = helper / "Contents/MacOS/TALYX Helper"

    for p in (libomp, lgbm, rust_so, py_bin, fw_ffmpeg, fw_main, helper_bin):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_MACHO_64_LE)

    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(build_macos, "run", lambda *args, **_kw: calls.append(tuple(str(a) for a in args)))

    build_macos.ad_hoc_sign(app)

    assert calls[0] == ("xattr", "-cr", str(app))
    assert calls[-2] == ("codesign", "--force", "-s", "-", str(app))
    assert calls[-1] == ("codesign", "--verify", "--deep", "--strict", str(app))
    # Never uses --deep for signing, only for --verify.
    sign_calls = [c for c in calls if c[0] == "codesign" and "--verify" not in c]
    assert all("--deep" not in c for c in sign_calls)

    targets = [c[-1] for c in sign_calls]
    assert str(lgbm) in targets
    assert str(rust_so) in targets
    assert str(libomp) in targets
    assert str(py_bin) in targets
    # Inside-out ordering: Resources Mach-O -> framework inner dylib -> .framework -> helper .app -> TALYX.app
    assert targets.index(str(lgbm)) < targets.index(str(fw_ffmpeg))
    assert targets.index(str(fw_ffmpeg)) < targets.index(str(fw))
    assert targets.index(str(fw)) < targets.index(str(helper))
    assert targets.index(str(helper)) < targets.index(str(app))


def test_fallback_public_bundle_scan_runner_exemption_and_strict_rejections(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(build_macos.socket, "gethostname", lambda: "mac-ci-host.local")
    monkeypatch.setattr(build_macos.Path, "home", classmethod(lambda cls: Path("/Users/runner")))

    # Build a synthetic Electron archive containing `/Users/runner` inside its upstream binary.
    electron_bin = b"ELECTRON-BINARY /Users/runner/src/electron"
    electron_zip = tmp_path / "electron-v35.7.5-darwin-arm64.zip"
    base_plist = plistlib.dumps({"CFBundleName": "Electron", "CFBundleExecutable": "Electron"}, fmt=plistlib.FMT_XML)
    with zipfile.ZipFile(electron_zip, "w") as zf:
        zf.writestr("Electron.app/Contents/Info.plist", base_plist)
        zf.writestr("Electron.app/Contents/MacOS/Electron", electron_bin)
        zf.writestr("Electron.app/Contents/Resources/electron.icns", b"OLD")
    monkeypatch.setattr(build_macos, "ELECTRON_HASH", hashlib.sha256(electron_zip.read_bytes()).hexdigest())

    icon = tmp_path / "talyx.icns"
    icon.write_bytes(b"ICNS")
    work = tmp_path / "work"
    app_bundle, archive, renames, generated = build_macos.stage_electron_app(
        work,
        version="0.5.0",
        icon_path=icon,
        electron_zip=electron_zip,
    )
    resources = app_bundle / "Contents/Resources"

    # Pinned libomp.dylib containing `/Users/runner`
    libomp_bytes = b"LIBOMP /Users/runner/build"
    lic_bytes = b"Apache License v2.0\n"
    (resources / "lib").mkdir(parents=True, exist_ok=True)
    (resources / "lib/libomp.dylib").write_bytes(libomp_bytes)
    (resources / "lib/LICENSE-libomp.txt").write_bytes(lic_bytes)
    monkeypatch.setattr(build_macos, "LIBOMP_DYLIB_HASH", hashlib.sha256(libomp_bytes).hexdigest())
    monkeypatch.setattr(build_macos, "LIBOMP_LICENSE_HASH", hashlib.sha256(lic_bytes).hexdigest())

    # Byte-verified managed Python binary containing `/Users/runner`
    managed_py = tmp_path / "managed_py"
    py_bytes = b"PYTHON /Users/runner/python-build"
    (managed_py / "bin").mkdir(parents=True)
    (managed_py / "bin/python3.13").write_bytes(py_bytes)
    (resources / "python/bin").mkdir(parents=True)
    (resources / "python/bin/python3.13").write_bytes(py_bytes)

    # RECORD-verified wheel file in .venv containing `/Users/runner`
    (resources / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "demo-wheel"\nversion = "1.0.0"\nsource = { registry = "https://pypi.org/simple" }\n',
        encoding="utf-8",
    )
    site = resources / ".venv/lib/python3.13/site-packages"
    dist = site / "demo_wheel-1.0.0.dist-info"
    dist.mkdir(parents=True)
    wheel_so = site / "demo_wheel.so"
    wheel_bytes = b"WHEEL /Users/runner/wheel-build"
    wheel_so.write_bytes(wheel_bytes)
    rec_digest = base64.urlsafe_b64encode(hashlib.sha256(wheel_bytes).digest()).rstrip(b"=").decode("ascii")
    (dist / "METADATA").write_text("Name: demo-wheel\nVersion: 1.0.0\n", encoding="utf-8")
    (dist / "RECORD").write_text(f"demo_wheel.so,sha256={rec_digest},{len(wheel_bytes)}\n", encoding="utf-8")

    # 1. Clean bundle with ONLY upstream `/Users/runner` hits passes with 0 findings!
    assert (
        build_macos._fallback_public_bundle_scan(
            app_bundle,
            resources,
            work,
            electron_archive=archive,
            renames=renames,
            generated=generated,
            managed_python=managed_py,
        )
        == []
    )

    # 2. TALYX-owned file containing `/Users/runner` MUST fail.
    talyx_file = resources / "host/leaked.py"
    talyx_file.parent.mkdir(parents=True, exist_ok=True)
    talyx_file.write_text('PATH = "/Users/runner/secret"\n', encoding="utf-8")
    findings_talyx = build_macos._fallback_public_bundle_scan(
        app_bundle,
        resources,
        work,
        electron_archive=archive,
        renames=renames,
        generated=generated,
        managed_python=managed_py,
    )
    assert any("host/leaked.py" in f for f in findings_talyx)
    talyx_file.unlink()

    # 3. Symlink containing `/Users/runner` MUST fail (symlinks are never exempted).
    links = _SymlinkFixture(monkeypatch)
    bad_link = resources / ".venv/bin/python_bad"
    bad_link.parent.mkdir(parents=True, exist_ok=True)
    links.make("/Users/runner/python/bin/python3.13", bad_link)
    findings_link = build_macos._fallback_public_bundle_scan(
        app_bundle,
        resources,
        work,
        electron_archive=archive,
        renames=renames,
        generated=generated,
        managed_python=managed_py,
    )
    assert any("python_bad" in f and "symlink" in f for f in findings_link)
    bad_link.unlink()

    # 4. `work` path or hostname inside ANY file (even a verified upstream file!) MUST fail.
    leaked_work_bytes = f"PYTHON /Users/runner {work.resolve()}".encode()
    (managed_py / "bin/python3.13").write_bytes(leaked_work_bytes)
    (resources / "python/bin/python3.13").write_bytes(leaked_work_bytes)
    findings_work = build_macos._fallback_public_bundle_scan(
        app_bundle,
        resources,
        work,
        electron_archive=archive,
        renames=renames,
        generated=generated,
        managed_python=managed_py,
    )
    assert any("python/bin/python3.13" in f for f in findings_work)


def test_extract_libomp_from_tarball_verifies_all_hashes(tmp_path: Path, monkeypatch):
    dylib_bytes = b"FAKE-ARM64-LIBOMP-DYLIB"
    lic_bytes = b"Apache License v2.0 with LLVM Exceptions\n"
    tbz = tmp_path / "llvm-openmp.tar.bz2"
    with tarfile.open(tbz, "w:bz2") as tf:
        for member_name, payload in (
            (build_macos.LIBOMP_DYLIB_MEMBER, dylib_bytes),
            (build_macos.LIBOMP_LICENSE_MEMBER, lic_bytes),
        ):
            info = tarfile.TarInfo(member_name)
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))

    monkeypatch.setattr(build_macos, "LIBOMP_TARBALL_HASH", hashlib.sha256(tbz.read_bytes()).hexdigest())
    monkeypatch.setattr(build_macos, "LIBOMP_DYLIB_HASH", hashlib.sha256(dylib_bytes).hexdigest())
    monkeypatch.setattr(build_macos, "LIBOMP_LICENSE_HASH", hashlib.sha256(lic_bytes).hexdigest())

    dylib_out, lic_out = build_macos.extract_libomp_from_tarball(tbz, tmp_path / "lib")
    assert dylib_out.read_bytes() == dylib_bytes
    assert lic_out.read_bytes() == lic_bytes

    # Tampered dylib hash fails closed.
    monkeypatch.setattr(build_macos, "LIBOMP_DYLIB_HASH", "0" * 64)
    with pytest.raises(ValueError, match="libomp.dylib SHA-256 mismatch"):
        build_macos.extract_libomp_from_tarball(tbz, tmp_path / "lib2")
