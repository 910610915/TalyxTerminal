"""A newer TALYX: what GitHub's latest release says against this installation's version, which of its installers fits
this installation (the update package only over the dependencies it was built for), downloading it against the published
checksum and going on after a break, and this version's notes once (no network)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex

import httpx
import pytest
from talyx_sdk.errors import ContractError
from host.updates import MACOS_INSTALLER, build_macos_install_command
from host.updates import INSTALLER, REFUSED, Updates, fork_version as current_version, release, RELEASES

SETUP = b"MZ" + bytes(range(256)) * 9000   # about 2.3 MB: several chunks, so progress is reported along the way
UPDATE = b"MZ" + bytes(range(255, -1, -1)) * 2000   # the update package: the program alone, smaller
INSTALLED = "0123456789abcdef" + "f" * 48   # the fingerprint of the dependencies installed here


def newer() -> str:
    major, minor, patch, revision = release(current_version())
    return f"{major}.{minor}.{patch}-Fork.{revision + 1}"


def latest(version: str, digest: str | None = "sha256:" + hashlib.sha256(SETUP).hexdigest(), body: str = "Fixes",
           built_for: str | None = None) -> dict:
    """The release, with its update package when `built_for` names the dependencies it was built for."""
    assets = [{"name": INSTALLER, "browser_download_url": "https://github.com/download/setup.exe", "size": len(SETUP),
               **({"digest": digest} if digest else {})}]
    if built_for:
        assets.append({"name": f"TALYX-Fork-Update-x64-{built_for[:16]}.exe", "browser_download_url": "https://github.com/download/update.exe",
                       "size": len(UPDATE), "digest": "sha256:" + hashlib.sha256(UPDATE).hexdigest()})
    for asset in assets:
        asset["browser_download_url"] = f"{RELEASES}/download/v{version}/{asset['name']}"
    return {"tag_name": f"v{version}", "html_url": f"{RELEASES}/tag/v{version}",
            "body": body, "published_at": "2026-12-01T00:00:00Z", "assets": assets}


def server(release_json: dict | None = None, setup: bytes = SETUP, tag: dict | None = None):
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json=release_json) if release_json is not None else httpx.Response(403, json={})
        if "/tags/" in request.url.path:
            return httpx.Response(200, json=tag) if tag is not None else httpx.Response(404, json={})
        body = UPDATE if "/TALYX-Fork-Update-" in request.url.path else setup
        return httpx.Response(200, content=body, headers={"content-length": str(len(body))})
    return httpx.MockTransport(answer)


def updates(folder, transport, fresh=False, dependencies=None, platform="win32") -> Updates:
    return Updates(lambda: True, folder, fresh=fresh, dependencies=dependencies, transport=transport, platform=platform)


async def downloaded(found: Updates) -> list[dict]:
    """Check, download, and every download state published on the way."""
    seen: list[dict] = []
    stream = found.changes()
    await anext(stream)
    await found.check()
    await found.download()
    while True:
        state = await asyncio.wait_for(anext(stream), 10)
        if state["download"] is not None:
            seen.append(state["download"])
            if state["download"]["state"] != "downloading":
                return seen


def test_a_newer_published_version_is_offered_with_its_page_notes_and_installer(tmp_path):
    state = asyncio.run(updates(tmp_path, server(latest(newer()))).check())
    assert state["latest"] == {"version": newer(), "url": f"{RELEASES}/tag/v{newer()}",
                               "notes": "Fixes", "publishedAt": "2026-12-01T00:00:00Z", "installer": True, "size": len(SETUP),
                               "installMode": "in_app", "installCommand": None}
    assert state["problem"] is None and state["checkedAt"] is not None


def test_the_same_or_an_older_version_offers_nothing(tmp_path):
    for version in (current_version(), "0.0.1"):
        state = asyncio.run(updates(tmp_path, server(latest(version))).check())
        assert state["latest"] is None and state["problem"] is None


def test_a_failed_check_says_why_and_keeps_what_was_known(tmp_path):
    state = asyncio.run(updates(tmp_path, server(None)).check())
    assert state["latest"] is None and state["problem"] == "Can't reach GitHub. Check your network or proxy."


def test_a_download_the_network_cuts_says_to_check_the_network(tmp_path):
    release_json = latest(newer())
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json=release_json)
        raise httpx.ConnectError("connection refused by 203.0.113.9")
    last = asyncio.run(downloaded(updates(tmp_path, httpx.MockTransport(answer))))[-1]
    assert last["state"] == "failed" and last["problem"] == "Can't reach GitHub. Check your network or proxy."


def test_versions_compare_as_numbers():
    assert release("v0.10.0-Fork.1") > release("0.9.9-Fork.99")
    assert release("v1.2.3-beta") is None
    assert release("v0.4.0-Fork.11") > release("0.4.0-Fork.2")


def test_the_installer_downloads_with_progress_and_is_ready_only_when_its_sha256_matches(tmp_path):
    found = updates(tmp_path, server(latest(newer())))
    steps = asyncio.run(downloaded(found))
    assert steps[0]["state"] == "downloading" and steps[0]["total"] == len(SETUP)
    assert any(0 < step["received"] < len(SETUP) for step in steps[:-1]), "progress is reported before the end"
    last = steps[-1]
    assert last["state"] == "ready" and last["received"] == len(SETUP) and last["problem"] is None
    assert (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP and last["path"] == str(tmp_path / f"TALYX-Fork-Setup-{newer()}.exe")
    assert not list(tmp_path.glob("*.part"))


def test_an_installer_that_does_not_match_its_sha256_is_deleted_and_never_ready(tmp_path):
    found = updates(tmp_path, server(latest(newer()), setup=SETUP[:-1] + b"X"))
    last = asyncio.run(downloaded(found))[-1]
    assert last["state"] == "failed" and last["path"] is None
    assert "does not match the SHA-256 checksum" in last["problem"] and hashlib.sha256(SETUP).hexdigest()[:12] in last["problem"]
    assert not list(tmp_path.glob("TALYX-Fork-Setup-*")), "nothing that failed the check is kept"


def test_a_release_without_a_published_checksum_is_not_downloaded(tmp_path):
    found = updates(tmp_path, server(latest(newer(), digest=None)))
    state = asyncio.run(found.check())
    assert state["latest"]["installer"] is False
    with pytest.raises(ContractError):
        asyncio.run(found.download())


def test_a_new_installation_shows_no_notes(tmp_path):
    assert updates(tmp_path, server(), fresh=True).state["notes"] is None
    assert json.loads((tmp_path / "seen.json").read_text())["version"] == current_version()


def test_after_updating_itself_this_versions_notes_show_once(tmp_path):
    (tmp_path / "seen.json").write_text(json.dumps({"version": "0.0.1"}))
    (tmp_path / f"notes-{current_version()}.md").write_text("**Faster** backtests", encoding="utf-8")   # kept by the download
    first = updates(tmp_path, server())
    assert first.state["notes"] == {"version": current_version(), "notes": "**Faster** backtests"}
    first.notes_seen()
    assert first.state["notes"] is None
    assert updates(tmp_path, server()).state["notes"] is None, "not again at the next start"


def test_a_version_installed_by_hand_shows_its_releases_notes_once(tmp_path):
    found = updates(tmp_path, server(tag={"tag_name": f"v{current_version()}", "body": "Hong Kong backtests"}))   # no seen.json: an older TALYX ran here
    assert found.notes_due and found.state["notes"] is None
    asyncio.run(found._fetch_notes())
    assert found.state["notes"] == {"version": current_version(), "notes": "Hong Kong backtests"}
    found.notes_seen()
    again = updates(tmp_path, server(tag={"tag_name": f"v{current_version()}", "body": "Hong Kong backtests"}))
    assert not again.notes_due and again.state["notes"] is None


def test_notes_that_cannot_be_read_are_asked_for_again_at_the_next_start(tmp_path):
    found = updates(tmp_path, server(tag=None))
    asyncio.run(found._fetch_notes())
    assert found.notes_due and found.state["notes"] is None
    assert updates(tmp_path, server()).notes_due


def test_an_installer_that_failed_is_reported_once_and_its_download_cleared(tmp_path):
    (tmp_path / "install.json").write_text(json.dumps({"version": newer(), "code": 2}))
    (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").write_bytes(SETUP)
    found = updates(tmp_path, server(), fresh=True)
    assert f"did not install (its installer ended with code 2); this is still {current_version()}" in found.state["problem"]
    assert not (tmp_path / "install.json").exists() and not list(tmp_path.glob("TALYX-Fork-Setup-*"))
    found.transport = server(latest(newer()))
    assert "did not install" in asyncio.run(found.check())["problem"], "a check that succeeds does not hide it"
    assert updates(tmp_path, server()).state["problem"] is None


def test_the_same_dependencies_take_the_update_package_and_say_its_size(tmp_path):
    found = updates(tmp_path, server(latest(newer(), built_for=INSTALLED)), dependencies=INSTALLED)
    last = asyncio.run(downloaded(found))[-1]
    assert found.state["latest"]["size"] == len(UPDATE)
    assert last["state"] == "ready" and last["total"] == len(UPDATE)
    assert (tmp_path / f"TALYX-Fork-Update-{newer()}.exe").read_bytes() == UPDATE and last["path"].endswith(f"TALYX-Fork-Update-{newer()}.exe")


def test_other_or_unknown_dependencies_take_the_full_installer(tmp_path):
    other = "0123456789abcdee" + "f" * 48   # one digit apart
    for installed in (other, None):   # None: a checkout, or an installation from before update packages
        found = updates(tmp_path, server(latest(newer(), built_for=INSTALLED)), dependencies=installed)
        last = asyncio.run(downloaded(found))[-1]
        assert found.state["latest"]["size"] == len(SETUP)
        assert last["state"] == "ready" and (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP


def test_a_release_with_an_update_package_but_no_full_installer_is_installed_by_hand_elsewhere(tmp_path):
    release_json = latest(newer(), built_for=INSTALLED)
    release_json["assets"] = [asset for asset in release_json["assets"] if asset["name"] != INSTALLER]
    assert asyncio.run(updates(tmp_path, server(release_json), dependencies=INSTALLED).check())["latest"]["size"] == len(UPDATE)
    state = asyncio.run(updates(tmp_path, server(release_json), dependencies="f" * 64).check())
    assert state["latest"]["installer"] is False and state["latest"]["size"] is None


def refused(folder) -> None:
    """What the install helper leaves when the update package found other dependencies here and changed nothing."""
    (folder / "install.json").write_text(json.dumps({"version": newer(), "installer": f"TALYX-Fork-Update-{newer()}.exe", "code": REFUSED}))


def test_an_update_package_that_refused_this_installation_is_followed_by_the_full_installer_without_asking(tmp_path):
    refused(tmp_path)
    found = updates(tmp_path, server(latest(newer(), built_for=INSTALLED)), dependencies=INSTALLED)
    assert found.state["problem"] is None, "nothing failed that the user has to do something about"
    assert found.get_full

    async def follow() -> dict:
        running = asyncio.create_task(found.run())
        try:
            while not (found.state["download"] and found.state["download"]["state"] == "ready"):
                await asyncio.sleep(0.01)
        finally:
            running.cancel()
        return found.state
    state = asyncio.run(asyncio.wait_for(follow(), 10))
    assert state["latest"]["size"] == len(SETUP) and (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP
    again = updates(tmp_path, server(latest(newer(), built_for=INSTALLED)), dependencies=INSTALLED)
    assert not again.get_full and asyncio.run(again.check())["latest"]["size"] == len(SETUP), "and at the next starts too"


def test_a_refusal_is_forgotten_once_that_version_is_installed(tmp_path):
    (tmp_path / "refused.json").write_text(json.dumps({"version": current_version()}))
    assert updates(tmp_path, server()).refused is None and not (tmp_path / "refused.json").exists()


def test_a_full_installer_that_stopped_before_installing_is_a_failure_not_a_refusal(tmp_path):
    (tmp_path / "install.json").write_text(json.dumps({"version": newer(), "installer": f"TALYX-Fork-Setup-{newer()}.exe", "code": REFUSED}))
    found = updates(tmp_path, server(), dependencies=INSTALLED)
    assert "did not install" in found.state["problem"] and not found.get_full and found.refused is None


def test_an_installer_result_written_by_an_earlier_version_is_still_read(tmp_path):
    (tmp_path / "install.json").write_text(json.dumps({"version": newer(), "code": 2}))   # 0.2.2's helper names no installer
    assert "did not install (its installer ended with code 2)" in updates(tmp_path, server()).state["problem"]


# ── going on after a break ──

class Broken(httpx.AsyncByteStream):
    """A body the connection drops after `keep` bytes."""

    def __init__(self, body: bytes, keep: int):
        self.body, self.keep = body, keep

    async def __aiter__(self):
        yield self.body[:self.keep]
        raise httpx.ReadError("connection reset by peer")


def ranged(release_json: dict, body: bytes, cut: int | None = None, honour_range: bool = True):
    """A server that answers byte ranges; the first full download breaks after `cut` bytes. Records the ranges asked."""
    asked: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/latest"):
            return httpx.Response(200, json=release_json)
        asked.append(request.headers.get("range"))
        start = int(request.headers["range"].removeprefix("bytes=").removesuffix("-")) if request.headers.get("range") and honour_range else 0
        rest = body[start:]
        headers = {"content-length": str(len(rest)), **({"content-range": f"bytes {start}-{len(body) - 1}/{len(body)}"} if start else {})}
        if cut is not None and len(asked) == 1:
            return httpx.Response(200, headers=headers, stream=Broken(rest, cut))
        return httpx.Response(206 if start else 200, headers=headers, content=rest)
    return httpx.MockTransport(answer), asked


async def retried(found: Updates) -> list[dict]:
    """Download again after a download that stopped; every state on the way."""
    seen: list[dict] = []
    stream = found.changes()
    await anext(stream)
    await found.download()
    while True:
        state = await asyncio.wait_for(anext(stream), 10)
        if state["download"] is not None:
            seen.append(state["download"])
            if state["download"]["state"] != "downloading":
                return seen


KEPT = 1 << 20   # what a download writes at a time: a break loses less than that


def test_a_download_the_connection_breaks_goes_on_from_where_it_stopped(tmp_path):
    transport, asked = ranged(latest(newer()), SETUP, cut=KEPT + 500_000)
    found = updates(tmp_path, transport)
    first = asyncio.run(downloaded(found))[-1]
    assert first["state"] == "failed" and first["problem"] == "Can't reach GitHub. Check your network or proxy."
    assert [part.stat().st_size for part in tmp_path.glob("*.part")] == [KEPT], "what arrived is kept"
    steps = asyncio.run(retried(found))
    assert asked == [None, f"bytes={KEPT}-"], "only the rest is asked for"
    assert steps[1]["received"] == KEPT and not any(0 < step["received"] < KEPT for step in steps), "counted from what was kept"
    assert steps[-1]["state"] == "ready" and steps[-1]["received"] == len(SETUP)
    assert (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP and not list(tmp_path.glob("*.part"))


def test_a_stopped_download_goes_on_after_a_restart_and_older_ones_are_cleared(tmp_path):
    cut = 700_000
    sha = hashlib.sha256(SETUP).hexdigest()
    (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe.{sha[:16]}.part").write_bytes(SETUP[:cut])
    (tmp_path / f"TALYX-Fork-Setup-{current_version()}.exe.{sha[:16]}.part").write_bytes(b"MZ")   # of what is installed now
    (tmp_path / f"TALYX-Fork-Setup-{current_version()}.exe.part").write_bytes(b"MZ")   # named as 0.2.2 did
    transport, asked = ranged(latest(newer()), SETUP)
    found = updates(tmp_path, transport)
    assert [item.name for item in tmp_path.glob("TALYX-*")] == [f"TALYX-Fork-Setup-{newer()}.exe.{sha[:16]}.part"]
    asyncio.run(found.check())
    assert asyncio.run(retried(found))[-1]["state"] == "ready" and asked == [f"bytes={cut}-"]
    assert (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP


def test_a_resumed_download_that_does_not_match_its_sha256_is_deleted_and_never_ready(tmp_path):
    cut = 700_000
    sha = hashlib.sha256(SETUP).hexdigest()
    (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe.{sha[:16]}.part").write_bytes(b"X" * cut)   # not the start of this file
    transport, _ = ranged(latest(newer()), SETUP)
    found = updates(tmp_path, transport)
    asyncio.run(found.check())
    last = asyncio.run(retried(found))[-1]
    assert last["state"] == "failed" and "does not match the SHA-256 checksum" in last["problem"]
    assert not list(tmp_path.glob("TALYX-*")), "nothing that failed the check is kept, so the next try starts over"


def test_a_server_that_sends_the_whole_file_again_starts_it_over(tmp_path):
    transport, asked = ranged(latest(newer()), SETUP, cut=KEPT + 500_000, honour_range=False)
    found = updates(tmp_path, transport)
    assert asyncio.run(downloaded(found))[-1]["state"] == "failed"
    assert asyncio.run(retried(found))[-1]["state"] == "ready" and asked[1] == f"bytes={KEPT}-"
    assert (tmp_path / f"TALYX-Fork-Setup-{newer()}.exe").read_bytes() == SETUP


def test_update_check_selects_full_installer_on_dep_fingerprint_change(tmp_path, monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from host import updates as host_updates

    setup_bytes = b"MZ" + b"x" * 1024
    update_bytes = b"MZ" + b"y" * 512
    old_deps, new_deps = "a" * 64, "b" * 64
    payload = json.dumps({
        "tag_name": "v0.4.0-Fork.1",
        "html_url": f"{RELEASES}/tag/v0.4.0-Fork.1",
        "body": "Release with changed dependency fingerprint.",
        "published_at": "2026-12-03T00:00:00Z",
        "assets": [
            {"name": host_updates.INSTALLER, "browser_download_url": f"{RELEASES}/download/v0.4.0-Fork.1/{INSTALLER}",
             "size": len(setup_bytes), "digest": "sha256:" + hashlib.sha256(setup_bytes).hexdigest()},
            {"name": f"TALYX-Fork-Update-x64-{new_deps[:16]}.exe", "browser_download_url": f"{RELEASES}/download/v0.4.0-Fork.1/TALYX-Fork-Update-x64-{new_deps[:16]}.exe",
             "size": len(update_bytes), "digest": "sha256:" + hashlib.sha256(update_bytes).hexdigest()},
        ],
    }).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):  # noqa: A002
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(host_updates, "FEED", f"http://127.0.0.1:{server.server_address[1]}/releases")
        monkeypatch.setattr(host_updates, "current_version", lambda: "0.2.282")
        service = host_updates.Updates(lambda: True, tmp_path / "data", dependencies=old_deps)
        result = asyncio.run(service.check())
        assert result["problem"] is None and result["latest"]["version"] == "0.4.0-Fork.1"
        assert result["latest"]["installer"] is True and result["latest"]["size"] == len(setup_bytes)
        assert service.asset["url"].endswith(host_updates.INSTALLER) and not service.asset.get("update")
    finally:
        server.shutdown()
        server.server_close()


def test_fork_does_not_follow_upstream_or_unsigned_external_assets(tmp_path):
    from host.updates import FEED
    assert FEED == "https://api.github.com/repos/910610915/TalyxTerminal/releases"
    for patch in ({"draft": True}, {"prerelease": True}, {"tag_name": "v99.0.0"},
                  {"html_url": "https://github.com/TalyxTerminal/TalyxTerminal/releases/latest"}):
        result = asyncio.run(updates(tmp_path, server({**latest(newer()), **patch})).check())
        assert result["latest"] is None
    for patch in ({"name": "TALYX-Setup-x64.exe"}, {"browser_download_url": "https://example.org/installer.exe"},
                  {"digest": "sha256:short"}, {"state": "uploading"}):
        info = latest(newer())
        info["assets"][0].update(patch)
        result = asyncio.run(updates(tmp_path, server(info)).check())
        assert not result["latest"]["installer"]


def test_empty_public_fork_is_not_network_failure(tmp_path):
    def serve(request):
        return httpx.Response(404 if request.url.path.endswith("/latest") else 200, json=[])
    result = asyncio.run(updates(tmp_path, httpx.MockTransport(serve)).check())
    assert result["latest"] is None and result["problem"] is None


def _macos_release(version: str, dmg_bytes: bytes, *, url: str | None = None, digest: str | None = None) -> dict:
    sha = hashlib.sha256(dmg_bytes).hexdigest()
    asset_url = url or f"https://github.com/910610915/TalyxTerminal/releases/download/v{version}/{MACOS_INSTALLER}"
    asset = {"name": MACOS_INSTALLER, "browser_download_url": asset_url, "size": len(dmg_bytes)}
    if digest != "":
        asset["digest"] = digest if digest is not None else f"sha256:{sha}"
    return {
        "tag_name": f"v{version}",
        "html_url": f"https://github.com/910610915/TalyxTerminal/releases/tag/v{version}",
        "body": "macOS release notes",
        "published_at": "2026-12-05T00:00:00Z",
        "assets": [asset],
    }


def test_macos_unsigned_release_uses_verified_command_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("TALYX_MAC_SIGNED", raising=False)
    dmg = b"DMG" + b"\xab" * 4096
    sha = hashlib.sha256(dmg).hexdigest()
    ver = newer()
    rel = _macos_release(ver, dmg)

    found = updates(tmp_path, server(rel, setup=dmg), platform="darwin")
    state = asyncio.run(found.check())
    lat = state["latest"]
    assert lat is not None
    assert lat["installMode"] == "command"
    assert lat["installer"] is False
    assert lat["size"] == len(dmg)
    cmd = lat["installCommand"]
    assert isinstance(cmd, str)
    assert f"https://github.com/910610915/TalyxTerminal/releases/download/v{ver}/{MACOS_INSTALLER}" in cmd
    assert sha in cmd
    assert "shasum -a 256 -c -" in cmd
    assert "hdiutil attach" in cmd
    assert 'ditto "$MNT/TALYX-Fork.app" "$STAGE"' in cmd
    assert 'xattr -cr "$STAGE"' in cmd
    assert 'codesign --verify --deep --strict "$STAGE"' in cmd
    assert "codesign --force" not in cmd
    assert "--force --deep" not in cmd
    assert "rm -rf /Applications/TALYX-Fork.app" not in cmd

    # In command mode, in-app download() is refused
    with pytest.raises(ContractError) as exc:
        asyncio.run(found.download())
    assert exc.value.code == "not_found"


def test_macos_install_command_stages_verifies_and_rolls_back_safely():
    url = f"https://github.com/910610915/TalyxTerminal/releases/download/v9.9.9/{MACOS_INSTALLER}"
    digest = "0123456789abcdef" * 4
    cmd = build_macos_install_command(url, digest)
    assert cmd is not None

    # Outer command parses cleanly with shlex and passes URL + digest as positional args.
    argv = shlex.split(cmd)
    assert argv[:2] == ["bash", "-c"]
    assert argv[3:] == ["_", url, digest]
    script = argv[2]

    # Never destructively deletes /Applications/TALYX-Fork.app up front or re-signs with deprecated --force --deep.
    assert "rm -rf /Applications/TALYX-Fork.app" not in script
    assert 'rm -rf "$APP"' not in script
    assert "codesign --force" not in script
    assert "--force --deep" not in script

    # Stages on the same volume (/Applications), verifies quarantine/signature, swaps via backup with rollback,
    # and removes the backup only after the final move succeeds.
    ordered_steps = [
        'trap cleanup EXIT',
        'shasum -a 256 -c -',
        'hdiutil attach "$DMG" -nobrowse -readonly -mountpoint "$MNT" -quiet',
        'STAGE_DIR="$(mktemp -d /Applications/.TALYX-Fork.update.XXXXXX)"',
        'ditto "$MNT/TALYX-Fork.app" "$STAGE"',
        'xattr -cr "$STAGE"',
        'codesign --verify --deep --strict "$STAGE"',
        'if [ -e "$APP" ]; then mv "$APP" "$BACKUP"; fi',
        'if ! mv "$STAGE" "$APP"; then',
        'mv "$BACKUP" "$APP" || true',
        'rm -rf "$BACKUP"',
    ]
    pos = -1
    for step in ordered_steps:
        idx = script.find(step, pos + 1)
        assert idx > pos, f"Expected step {step!r} in order inside macOS install command"
        pos = idx

    # Trap cleanup guards rollback on unexpected interruption and removes staged temp directories.
    cleanup_section = script[:script.index("trap cleanup EXIT")]
    assert 'hdiutil detach "$MNT" -quiet 2>/dev/null || true' in cleanup_section
    assert 'mv "$BACKUP" "$APP" 2>/dev/null || true' in cleanup_section
    assert 'rm -rf "$STAGE_DIR" 2>/dev/null || true' in cleanup_section
    assert 'rm -rf "$TMP" 2>/dev/null || true' in cleanup_section


def test_macos_signed_release_uses_in_app_mode_and_downloads_dmg(tmp_path, monkeypatch):
    monkeypatch.setenv("TALYX_MAC_SIGNED", "1")
    dmg = b"DMG" + bytes(range(256)) * 2000
    ver = newer()
    rel = _macos_release(ver, dmg)

    found = updates(tmp_path, server(rel, setup=dmg), platform="darwin")
    steps = asyncio.run(downloaded(found))
    lat = found.state["latest"]
    assert lat["installMode"] == "in_app"
    assert lat["installer"] is True
    assert lat["installCommand"] is None
    assert lat["size"] == len(dmg)

    last = steps[-1]
    assert last["state"] == "ready"
    expected_path = tmp_path / f"TALYX-Fork-macOS-arm64-{ver}.dmg"
    assert last["path"] == str(expected_path)
    assert expected_path.read_bytes() == dmg


def test_macos_command_validates_allowed_github_hosts_and_sha256(tmp_path, monkeypatch):
    monkeypatch.delenv("TALYX_MAC_SIGNED", raising=False)
    valid_sha = "a" * 64

    # Allowed GitHub asset hosts succeed
    for host_name in ("github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"):
        cmd = build_macos_install_command(f"https://{host_name}/TalyxTerminal/TALYX-Fork-macOS-arm64.dmg", valid_sha)
        assert cmd is not None and host_name in cmd

    # Untrusted host, non-HTTPS, credentials, control chars, or malformed SHA-256 are rejected
    bad_inputs = [
        ("https://evil.example/TALYX-Fork-macOS-arm64.dmg", valid_sha),
        ("http://github.com/TalyxTerminal/TALYX-Fork-macOS-arm64.dmg", valid_sha),
        ("https://user:pass@github.com/TalyxTerminal/TALYX-Fork-macOS-arm64.dmg", valid_sha),
        ("https://github.com/TalyxTerminal/a\nrm -rf /", valid_sha),
        ("https://github.com/TalyxTerminal/TALYX-Fork-macOS-arm64.dmg", "not-a-sha"),
        ("https://github.com/TalyxTerminal/TALYX-Fork-macOS-arm64.dmg", "a" * 63),
    ]
    for bad_url, bad_sha in bad_inputs:
        assert build_macos_install_command(bad_url, bad_sha) is None

    # End-to-end check downgrades untrusted macOS asset URL to manual mode with no command
    dmg = b"DMG-DATA"
    rel = _macos_release(newer(), dmg, url="https://evil.example/TALYX-Fork-macOS-arm64.dmg")
    state = asyncio.run(updates(tmp_path, server(rel), platform="darwin").check())
    assert state["latest"]["installMode"] == "manual"
    assert state["latest"]["installCommand"] is None
    assert state["latest"]["installer"] is False
    assert state["latest"]["size"] is None


def test_missing_platform_asset_falls_back_to_manual_mode(tmp_path, monkeypatch):
    monkeypatch.delenv("TALYX_MAC_SIGNED", raising=False)
    # Windows-only release checked from macOS -> manual mode
    win_only = latest(newer())
    mac_state = asyncio.run(updates(tmp_path, server(win_only), platform="darwin").check())
    assert mac_state["latest"]["installMode"] == "manual"
    assert mac_state["latest"]["installCommand"] is None
    assert mac_state["latest"]["installer"] is False
    assert mac_state["latest"]["size"] is None

    # Unsupported platform -> manual mode
    linux_state = asyncio.run(updates(tmp_path, server(win_only), platform="linux").check())
    assert linux_state["latest"]["installMode"] == "manual"
    assert linux_state["latest"]["installCommand"] is None
    assert linux_state["latest"]["installer"] is False
    assert linux_state["latest"]["size"] is None

def test_electron_transition_requires_full_setup_and_matching_runtime_uses_patch(tmp_path):
    from host.updates import FEED, package_of
    assert FEED == "https://api.github.com/repos/910610915/TalyxTerminal/releases"
    found = latest(newer(), built_for=INSTALLED)
    assert package_of(found, "0" * 64, platform="win32")["kind"] == "Setup"
    assert package_of(found, INSTALLED, platform="win32")["kind"] == "Update"
    found["assets"][1]["browser_download_url"] = "https://github.com/TalyxTerminal/TalyxTerminal/releases/download/x/other.exe"
    assert package_of(found, INSTALLED, platform="win32")["kind"] == "Setup"
    for extra in ({"draft": True}, {"prerelease": True}, {"html_url": "https://example.invalid/"}, {"tag_name": "v999.0.0"}):
        assert asyncio.run(updates(tmp_path, server({**found, **extra})).check())["latest"] is None
