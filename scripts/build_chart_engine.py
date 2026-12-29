"""Reproduce the approved dual-platform PyneCore 6.10.7 wheels; never edit an installation."""
# ruff: noqa: E501 -- native source lines are preserved verbatim for wheel identity

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from scripts.chart_engine import detect_eol, encode_with_eol, verify_and_decode

ROOT = Path(__file__).resolve().parents[1]
DESTINATION = ROOT / "modules/chart/backend/engine_materials"
DISTRIBUTION = "pynesys-pynecore"
VERSION = "6.10.7"
BUILD = "8talyx"
PATCH_ID = "talyx-security-accepted-observations-v2+runner-context-v1+own-symbol-feed-v1+last-history-bar-v1+captured-lookahead-v1"

ORIGINAL_SECURITY_SHA256 = {
    "\r\n": "988183fbc1289d7e986183c0bd7f4706051460eea262d89127c3b45543b2bbcf",
    "\n": "d1dd85188f3c02906b3065acb9212cf2b8a7c183a2ba9e56731f220f53bcd168",
}
PATCHED_SECURITY_SHA256 = {
    "\r\n": "e70060ba84dc55d1562cccae7dc8eabd8b86d77616617a396d40cce504c60d35",
    "\n": "9fecc29d4320e9cc97ffa8ee827cbeeb9d2b16ff4dc314436b9adcea86742438",
}


@dataclass(frozen=True)
class PlatformSpec:
    platform: str
    wheel_name: str
    upstream_url: str
    upstream_sha256: str


PLATFORM_SPECS: dict[str, PlatformSpec] = {
    "win_amd64": PlatformSpec(
        platform="win_amd64",
        wheel_name=f"pynesys_pynecore-{VERSION}-{BUILD}-cp313-cp313-win_amd64.whl",
        upstream_url="https://files.pythonhosted.org/packages/50/65/fb92c28e04b9481f87b054e9885975f55126ee7bbd45f7da63b0770164dd/pynesys_pynecore-6.10.7-cp313-cp313-win_amd64.whl",
        upstream_sha256="094efc66773f1c07c9b3c93950279dccfebf7c28931f4102419970417aed81c4",
    ),
    "macosx_11_0_arm64": PlatformSpec(
        platform="macosx_11_0_arm64",
        wheel_name=f"pynesys_pynecore-{VERSION}-{BUILD}-cp313-cp313-macosx_11_0_arm64.whl",
        upstream_url="https://files.pythonhosted.org/packages/dd/1b/2a1a2691615c6ac0d98f763f427016cfe336c09e0b6b07ae15ae2da027b3/pynesys_pynecore-6.10.7-cp313-cp313-macosx_11_0_arm64.whl",
        upstream_sha256="c90ff45caeea3c4c43d850fc545f2664325ede16c3deec71f1e87d3ffb661916",
    ),
}


def patched_security(raw: bytes) -> bytes:
    source, eol = verify_and_decode(raw, ORIGINAL_SECURITY_SHA256, "upstream security.py")
    replacements = [
        (
            "                    if prefill_target > state.last_confirmed:\n",
            "                    # Compare bar-open identities, not an exclusive boundary\n"
            "                    # against a previously consumed bar's open. An unnecessary\n"
            "                    # empty prefill would erase that bar's published value.\n"
            "                    if (containing is not None and state.bar_opens is not None\n"
            "                            and state.bar_closes is not None):\n"
            "                        prior = bisect_right(state.bar_closes, containing.period_start) - 1\n"
            "                        prefill_target = state.bar_opens[prior] if prior >= 0 else 0\n"
            "                    if prefill_target > state.last_confirmed:\n",
        ),
        (
            "        _buffer: list = []\n",
            "        _buffer: list = []\n        _window_start: int | None = None\n        _window_values: list = []\n",
        ),
        (
            "            published = _buffer[skip:]\n",
            "            nonlocal _window_start, _window_values\n"
            "            period_start = sync_block.get_ltf_period_start(sec_id)\n"
            "            if period_start != _window_start:\n"
            "                _window_start = period_start\n"
            "                _window_values = []\n"
            "            # The file cursor only visits newly closed intrabars. Repeat rounds\n"
            "            # must publish their whole chart window, including earlier writes.\n"
            "            # Values (including na) are retained verbatim, never forward-filled.\n"
            "            _window_values.extend(_buffer[skip:])\n"
            "            published = list(_window_values)\n",
        ),
    ]
    for before, after in replacements:
        if source.count(before) != 1:
            raise ValueError("Approved patch location differs")
        source = source.replace(before, after)
    patched = encode_with_eol(source, eol)
    if hashlib.sha256(patched).hexdigest() != PATCHED_SECURITY_SHA256[eol]:
        raise ValueError("The approved patched security.py identity differs")
    return patched


def _default_fetch(url: str) -> bytes:
    with urlopen(url, timeout=60) as response:
        return response.read()


def patch_wheel_bytes(
    upstream: bytes,
    *,
    expected_sha256: str,
    platform: str = "win_amd64",
) -> tuple[bytes, dict[str, str]]:
    """Verify and patch one upstream wheel archive, returning ``(wheel_bytes, file_hashes)``."""
    if hashlib.sha256(upstream).hexdigest() != expected_sha256:
        raise ValueError("The locked upstream wheel identity differs")
    with ZipFile(io.BytesIO(upstream)) as archive:
        files = {
            info.filename: archive.read(info.filename)
            for info in archive.infolist()
            if not info.is_dir()
        }
    source_eol = detect_eol(files["pynecore/core/script_runner.py"])
    files["pynecore/core/security.py"] = patched_security(files["pynecore/core/security.py"])
    from scripts.chart_engine.captured_patch import (
        patched_captured_lookahead,
        patched_last_history_bar,
        patched_live_runner,
        patched_own_symbol_feed,
        patched_security_dispatch,
        patched_security_process,
    )
    from scripts.chart_engine.isolation_patch import patched_script_runner, runner_context

    files["pynecore/core/security.py"] = patched_security_dispatch(
        files["pynecore/core/security.py"]
    )
    files["pynecore/core/live_runner.py"] = patched_live_runner(
        files["pynecore/core/live_runner.py"]
    )
    files["pynecore/core/security_process.py"] = patched_security_process(
        files["pynecore/core/security_process.py"]
    )
    files["pynecore/core/script_runner.py"] = patched_script_runner(
        files["pynecore/core/script_runner.py"]
    )
    files["pynecore/core/runner_context.py"] = runner_context(eol=source_eol)
    files["pynecore/core/security.py"], files["pynecore/core/script_runner.py"] = patched_own_symbol_feed(
        files["pynecore/core/security.py"], files["pynecore/core/script_runner.py"]
    )
    files["pynecore/core/script_runner.py"] = patched_last_history_bar(files["pynecore/core/script_runner.py"])
    files["pynecore/core/security.py"] = patched_captured_lookahead(files["pynecore/core/security.py"])
    # Build metadata records the local wheel identity without changing the
    # locked upstream version or adding another executable code modification.
    wheel = f"pynesys_pynecore-{VERSION}.dist-info/WHEEL"
    files[wheel] += f"Build: {BUILD}\n".encode()
    record = f"pynesys_pynecore-{VERSION}.dist-info/RECORD"
    listing = io.StringIO(newline="")
    writer = csv.writer(listing, lineterminator="\n")
    for name in sorted(set(files) - {record}):
        raw = files[name]
        encoded = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
        writer.writerow([name, "sha256=" + encoded, len(raw)])
    writer.writerow([record, "", ""])
    files[record] = listing.getvalue().encode()

    buffer = io.BytesIO()
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, raw in sorted(files.items()):
            entry = ZipInfo(name, (2026, 11, 14, 0, 0, 0))
            entry.compress_type = ZIP_DEFLATED
            mode = 0o755 if name.endswith(".so") else 0o644
            if platform == "win_amd64":
                entry.create_system = 0
                entry.external_attr = mode << 16
            else:
                entry.create_system = 3
                entry.external_attr = (stat.S_IFREG | mode) << 16
            archive.writestr(entry, raw)

    file_hashes = {
        name: hashlib.sha256(raw).hexdigest()
        for name, raw in sorted(files.items())
        if name.startswith("pynecore/") or name.endswith(("/METADATA", "/WHEEL"))
    }
    return buffer.getvalue(), file_hashes


def build_platform(
    platform: str,
    destination: Path = DESTINATION,
    *,
    fetcher: Callable[[str], bytes] = _default_fetch,
) -> dict[str, object]:
    """Download, verify, patch, and write one platform wheel, returning its identity record."""
    if platform not in PLATFORM_SPECS:
        raise ValueError(f"Unsupported chart engine platform: {platform!r}")
    spec = PLATFORM_SPECS[platform]
    upstream = fetcher(spec.upstream_url)
    wheel_bytes, file_hashes = patch_wheel_bytes(
        upstream,
        expected_sha256=spec.upstream_sha256,
        platform=spec.platform,
    )
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / spec.wheel_name
    path.write_bytes(wheel_bytes)
    return {
        "wheel": spec.wheel_name,
        "wheelSha256": hashlib.sha256(wheel_bytes).hexdigest(),
        "upstreamUrl": spec.upstream_url,
        "upstreamSha256": spec.upstream_sha256,
        "files": file_hashes,
    }


def build(
    destination: Path = DESTINATION,
    *,
    platforms: Sequence[str] | None = None,
    fetcher: Callable[[str], bytes] = _default_fetch,
) -> dict[str, object]:
    """Build patched PyneCore wheels for all requested platforms and write multi-platform ``identity.json``."""
    selected = tuple(platforms) if platforms is not None else tuple(PLATFORM_SPECS.keys())
    unknown = [p for p in selected if p not in PLATFORM_SPECS]
    if unknown:
        raise ValueError(f"Unsupported chart engine platform(s): {unknown!r}")
    identity_path = destination / "identity.json"
    existing_platforms: dict[str, object] = {}
    if len(selected) < len(PLATFORM_SPECS) and identity_path.is_file():
        loaded = json.loads(identity_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and isinstance(loaded.get("platforms"), dict):
            existing_platforms = dict(loaded["platforms"])
    platform_records = dict(existing_platforms)
    for platform in selected:
        platform_records[platform] = build_platform(platform, destination=destination, fetcher=fetcher)
    ordered_platforms = {
        key: platform_records[key]
        for key in PLATFORM_SPECS
        if key in platform_records
    }
    identity: dict[str, object] = {
        "distribution": DISTRIBUTION,
        "version": VERSION,
        "build": BUILD,
        "patchId": PATCH_ID,
        "platforms": ordered_platforms,
    }
    destination.mkdir(parents=True, exist_ok=True)
    identity_path.write_text(json.dumps(identity, indent=2) + "\n", encoding="utf-8")
    return identity


def verify_identity(destination: Path = DESTINATION) -> dict[str, object]:
    """Verify every platform wheel on disk against ``identity.json`` and PEP 427 ``RECORD`` hashes."""
    identity_path = destination / "identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    if identity.get("distribution") != DISTRIBUTION or identity.get("version") != VERSION:
        raise ValueError("identity.json distribution or version mismatch")
    if identity.get("build") != BUILD or identity.get("patchId") != PATCH_ID:
        raise ValueError("identity.json build or patchId mismatch")
    platforms = identity.get("platforms")
    if not isinstance(platforms, dict) or set(platforms.keys()) != set(PLATFORM_SPECS.keys()):
        raise ValueError(f"identity.json must define platforms {sorted(PLATFORM_SPECS.keys())}")
    for platform, spec in PLATFORM_SPECS.items():
        record = platforms[platform]
        if record.get("wheel") != spec.wheel_name:
            raise ValueError(f"{platform}: wheel filename mismatch")
        if record.get("upstreamUrl") != spec.upstream_url or record.get("upstreamSha256") != spec.upstream_sha256:
            raise ValueError(f"{platform}: upstream metadata mismatch")
        wheel_path = destination / spec.wheel_name
        raw_wheel = wheel_path.read_bytes()
        actual_wheel_sha = hashlib.sha256(raw_wheel).hexdigest()
        if actual_wheel_sha != record.get("wheelSha256"):
            raise ValueError(f"{platform}: wheel SHA-256 mismatch")
        with ZipFile(io.BytesIO(raw_wheel)) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if any(name.endswith("/") for name in names):
                raise ValueError(f"{platform}: wheel must not contain directory entries")
            if platform == "macosx_11_0_arm64":
                if not any(info.filename.endswith(".so") for info in infos):
                    raise ValueError(f"{platform}: wheel missing expected Darwin .so binaries")
                for info in infos:
                    expected_mode = 0o755 if info.filename.endswith(".so") else 0o644
                    if info.create_system != 3:
                        raise ValueError(
                            f"{platform}: {info.filename} create_system must be 3, got {info.create_system}"
                        )
                    if (info.external_attr >> 16) != (stat.S_IFREG | expected_mode):
                        raise ValueError(
                            f"{platform}: {info.filename} external_attr mode mismatch: {oct(info.external_attr >> 16)}"
                        )
            elif platform == "win_amd64":
                for info in infos:
                    if info.create_system != 0:
                        raise ValueError(
                            f"{platform}: {info.filename} create_system must be 0, got {info.create_system}"
                        )
            record_name = f"pynesys_pynecore-{VERSION}.dist-info/RECORD"
            rows = list(csv.reader(archive.read(record_name).decode("utf-8").splitlines()))
            recorded = {row[0]: (row[1], row[2]) for row in rows}
            if set(recorded.keys()) != set(names):
                raise ValueError(f"{platform}: RECORD entry set differs from archive members")
            for name in names:
                raw = archive.read(name)
                if name == record_name:
                    if recorded[name] != ("", ""):
                        raise ValueError(f"{platform}: RECORD self-entry must be blank")
                    continue
                digest_b64 = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode()
                if recorded[name] != (digest_b64, str(len(raw))):
                    raise ValueError(f"{platform}: RECORD hash/size mismatch for {name}")
            expected_files = record.get("files") or {}
            actual_files = {
                name: hashlib.sha256(archive.read(name)).hexdigest()
                for name in sorted(names)
                if name.startswith("pynecore/") or name.endswith(("/METADATA", "/WHEEL"))
            }
            if actual_files != expected_files:
                raise ValueError(f"{platform}: identity.json files hash map mismatch")
    return identity


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Build approved dual-platform PyneCore wheels.")
    parser.add_argument(
        "--platform",
        action="append",
        choices=tuple(PLATFORM_SPECS.keys()),
        help="Build only the specified platform(s); defaults to all platforms.",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="Verify existing wheels and identity.json without downloading.",
    )
    args = parser.parse_args(argv)
    result = verify_identity() if args.verify else build(platforms=args.platform)
    print(json.dumps({
        "distribution": result["distribution"],
        "version": result["version"],
        "build": result["build"],
        "platforms": {
            plat: {
                "wheel": info["wheel"],
                "wheelSha256": info["wheelSha256"],
                "upstreamSha256": info["upstreamSha256"],
                "fileCount": len(info["files"]),
            }
            for plat, info in result["platforms"].items()
        },
    }, indent=2))


if __name__ == "__main__":
    main()
