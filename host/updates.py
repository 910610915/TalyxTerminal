"""A newer TALYX: whether one is published, getting it, and this version's release notes once.

- Checking: the latest public release on GitHub against this installation's version. The desktop app asks when it starts
  and once a day while the General setting ``checkForUpdates`` is on; anyone can ask now (``platform.updates.check``).
  The request names no user and sends nothing but itself.
- Getting it (``platform.updates.download``): each release has two Windows installers (installer/build.py). The update
  package holds TALYX's own program alone and installs only over the dependencies it was built for (Python, the
  third-party libraries, the frontend's libraries, and bundled native runtimes), named by their fingerprint; the full
  installer holds everything. TALYX takes the update package when its fingerprint is the one this installation has
  (``dependencies.json`` beside the program), otherwise the full installer, and says how much that is. It is
  downloaded into the platform's data (``platform/updates``), with progress, going on from where it stopped when the
  connection broke (also after a restart), and checked against the SHA-256 GitHub publishes for it (the asset's
  ``digest``); one that does not match is deleted, never installed. The desktop then quits, runs it (Inno Setup's own
  progress window) and opens TALYX again (``desktop/src/updateInstall.ts``); the installer upgrades in place and keeps the
  user's data. An update package that finds other dependencies here installs nothing (``REFUSED``): TALYX opens again
  as it was and downloads the full installer instead. A release without such an installer is downloaded from its
  page, as before.
- Release notes: the first start of a new version (updated here or installed by hand) shows that version's notes once
  (``notes``, until ``platform.updates.notes_seen``). They come from the download when TALYX updated itself, otherwise
  from that version's release on GitHub. A new installation has nothing to tell and shows none.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shlex
import sys
import time
import tomllib
import webbrowser
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from talyx_sdk.atomic import write_json_atomic, write_text_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t
from talyx_sdk.network import system_route

from .module_packages import ALLOWED_GITHUB_HOSTS

log = logging.getLogger("talyx.updates")
REPO = "910610915/TalyxTerminal"
FEED = f"https://api.github.com/repos/{REPO}/releases"
RELEASES = f"https://github.com/{REPO}/releases"
INSTALLER = "TALYX-Fork-Setup-x64.exe"
MACOS_INSTALLER = "TALYX-Fork-macOS-arm64.dmg"
# The program alone, for an installation whose dependencies' fingerprint begins with these digits (installer/build.py).
UPDATE_PACKAGE = re.compile(r"^TALYX-Fork-Update-x64-([0-9a-f]{16})\.exe$")
# A download that stopped: named by its version and its file's SHA-256, so it goes on only with the same file.
PART = re.compile(r"^TALYX-Fork-(?:Setup|Update|macOS-arm64)-(.+)\.(?:exe|dmg)\.[0-9a-f]{16}\.part$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
# The exit code of an update package that found other dependencies than its own here (installer/setup.iss: Inno
# Setup's code when PrepareToInstall stops it); it changed nothing.
REFUSED = 7
DAY_SECONDS = 24 * 3600
NOTES_LIMIT = 20_000
PROGRESS_SECONDS = 0.25
RELEASE = re.compile(r"v?([0-9]{1,8})\.([0-9]{1,8})\.([0-9]{1,8})-Fork\.([1-9][0-9]{0,7})")
HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "TALYX-Fork"}


ROOT = Path(__file__).resolve().parents[1]


def current_version() -> str:
    """This installation's version: the one its installer was built with."""
    return tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def installed_dependencies() -> str | None:
    """The fingerprint of the dependencies installed with this program (written by installer/build.py), or None: a
    checkout, or an installation from before update packages; those take the full installer."""
    try:
        return str(json.loads((ROOT / "dependencies.json").read_text(encoding="utf-8"))["fingerprint"])
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


def fork_version() -> str:
    # Keep the original platform version for module compatibility and data migration.
    revision = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["talyx-fork"]["revision"]
    version = f"{current_version()}-Fork.{revision}"
    if not release(version):
        raise ValueError("Invalid TALYX-Fork version")
    return version


def release(version: str) -> tuple[int, int, int, int] | None:
    match = RELEASE.fullmatch(version)
    return (int(match[1]), int(match[2]), int(match[3]), int(match[4])) if match else None


def update_folder(data_dir: Path) -> Path:
    """Where downloads, the version whose notes were seen and the last installer's result are kept."""
    return data_dir / "platform" / "updates"


def build_macos_install_command(url: str, sha256: str) -> str | None:
    """Build a deterministic SHA-256-verified macOS terminal install/update command for an official GitHub asset."""
    if not isinstance(url, str) or not isinstance(sha256, str):
        return None
    raw_url = url.strip()
    if not raw_url or any(ch in raw_url for ch in ("\r", "\n", "\x00")):
        return None
    parsed = urlsplit(raw_url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in ALLOWED_GITHUB_HOSTS or parsed.username or parsed.password:
        return None
    digest = sha256.strip().lower()
    if not SHA256_HEX.match(digest):
        return None
    return (
        "bash -c '"
        "set -euo pipefail; "
        'APP="/Applications/TALYX-Fork.app"; '
        'TMP="$(mktemp -d)"; MNT="$TMP/mnt"; DMG="$TMP/TALYX-macOS-arm64.dmg"; '
        'STAGE_DIR=""; BACKUP=""; '
        'cleanup() { '
        'hdiutil detach "$MNT" -quiet 2>/dev/null || true; '
        'if [ -n "$BACKUP" ] && [ -e "$BACKUP" ] && [ ! -e "$APP" ]; then mv "$BACKUP" "$APP" 2>/dev/null || true; fi; '
        'if [ -n "$STAGE_DIR" ]; then rm -rf "$STAGE_DIR" 2>/dev/null || true; fi; '
        'rm -rf "$TMP" 2>/dev/null || true; '
        '}; '
        'trap cleanup EXIT; '
        'curl -fsSL "$1" -o "$DMG"; '
        'printf "%s  %s\\n" "$2" "$DMG" | shasum -a 256 -c -; '
        'mkdir -p "$MNT"; hdiutil attach "$DMG" -nobrowse -readonly -mountpoint "$MNT" -quiet; '
        'STAGE_DIR="$(mktemp -d /Applications/.TALYX-Fork.update.XXXXXX)"; '
        'STAGE="$STAGE_DIR/TALYX-Fork.app"; BACKUP="$STAGE_DIR/TALYX-Fork.prev.app"; '
        'ditto "$MNT/TALYX-Fork.app" "$STAGE"; '
        'hdiutil detach "$MNT" -quiet; '
        'xattr -cr "$STAGE"; '
        'codesign --verify --deep --strict "$STAGE"; '
        'if [ -e "$APP" ]; then mv "$APP" "$BACKUP"; fi; '
        'if ! mv "$STAGE" "$APP"; then '
        'if [ -e "$BACKUP" ] && [ ! -e "$APP" ]; then mv "$BACKUP" "$APP" || true; fi; '
        'exit 1; fi; '
        'rm -rf "$BACKUP"'
        f"' _ {shlex.quote(raw_url)} {digest}"
    )


def package_of(found: dict, dependencies: str | None, *, platform: str | None = None) -> dict | None:
    """What updating uses for ``platform`` (default ``sys.platform``), with the SHA-256 GitHub publishes for it."""
    target_platform = platform if platform is not None else sys.platform
    tag = found.get("tag_name")
    if not isinstance(tag, str) or not release(tag) or not tag.startswith("v"):
        return None
    published = {}
    for asset in found.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name"))
        if (name in (INSTALLER, MACOS_INSTALLER) or UPDATE_PACKAGE.fullmatch(name)) and (
            asset.get("browser_download_url") == f"{RELEASES}/download/{tag}/{name}"
            and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", str(asset.get("digest")))
            and asset.get("state", "uploaded") == "uploaded"
            and type(asset.get("size")) is int and asset["size"] > 0
        ):
            published[name] = asset
    if target_platform == "win32":
        update = next((name for name in published if (match := UPDATE_PACKAGE.match(name))
                       and dependencies is not None and dependencies.startswith(match[1])), None)
        name = update or (INSTALLER if INSTALLER in published else None)
        if name is None:
            return None
        asset = published[name]
        return {
            "url": asset["browser_download_url"],
            "size": asset.get("size"),
            "kind": "Update" if update else "Setup",
            "ext": "exe",
            "sha256": str(asset["digest"]).removeprefix("sha256:").lower(),
        }
    if target_platform == "darwin":
        asset = published.get(MACOS_INSTALLER)
        if asset is None:
            return None
        return {
            "url": asset["browser_download_url"],
            "size": asset.get("size"),
            "kind": "macOS-arm64",
            "ext": "dmg",
            "sha256": str(asset["digest"]).removeprefix("sha256:").lower(),
        }
    return None


def _hash_into(path: Path, digest) -> int:
    """Feed what a stopped download already has into `digest`; its size."""
    with path.open("rb") as stream:
        while chunk := stream.read(1 << 20):
            digest.update(chunk)
    return path.stat().st_size


class _UpdateTransport(httpx.AsyncBaseTransport):
    """Follow the system route of each release URL, including redirects to GitHub's file hosts."""

    def __init__(self):
        self.transports = {}

    async def handle_async_request(self, request):
        route = await asyncio.to_thread(system_route, str(request.url))
        key = (route.proxy, route.username, route.password)
        if key not in self.transports:
            self.transports[key] = httpx.AsyncHTTPTransport(proxy=route.auth_url, trust_env=False)
        return await self.transports[key].handle_async_request(request)

    async def aclose(self):
        for transport in self.transports.values():
            await transport.aclose()


class Updates:
    def __init__(self, enabled: Callable[[], bool], folder: Path, *, fresh: bool = False, dependencies: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, platform: str | None = None):
        """`folder`: see `update_folder`. `fresh`: this start made the data folder, so no earlier version ran here.
        `dependencies`: the fingerprint installed here (`installed_dependencies`)."""
        self.enabled, self.folder, self.transport, self.dependencies = enabled, folder, transport, dependencies
        self.platform = platform
        self.state = {"current": fork_version(), "latest": None, "checkedAt": None, "problem": None, "download": None, "notes": None}
        self.asset: dict | None = None
        self.listeners: set[asyncio.Queue] = set()
        self.checking: asyncio.Task | None = None
        self.downloading: asyncio.Task | None = None
        self.install_problem: str | None = None   # the last installer's failure: kept through this session's checks
        self.refused: str | None = None   # the version whose update package refused this installation: it takes the full installer
        self.get_full = False   # this start follows such a refusal: the full installer is downloaded without asking again
        self.notes_due = self._settle(fresh)

    # ── what this start finds ───────────────────────────────────────────

    def _settle(self, fresh: bool) -> bool:
        """Clear what an earlier version left, read the last installer's result, and say whether this version's notes are
        still to be shown (taking them from the download when TALYX updated itself)."""
        current = self.state["current"]
        self.folder.mkdir(parents=True, exist_ok=True)
        for item in self.folder.glob("TALYX-Fork-*"):   # installers run before, and stopped downloads of what is now installed
            part = PART.match(item.name)
            if part is None or (release(part[1]) or (0, 0, 0, 0)) <= release(current):
                item.unlink()
        refused = self.folder / "refused.json"
        if refused.exists():
            try:
                self.refused = str(json.loads(refused.read_text(encoding="utf-8"))["version"])
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Unreadable refused update state %s; resetting", refused)
                self.refused = None
                refused.unlink(missing_ok=True)
            else:
                if (release(self.refused) or (0, 0, 0, 0)) <= release(current):
                    self.refused = None
                    refused.unlink(missing_ok=True)
        result = self.folder / "install.json"
        if result.exists():
            try:
                found = json.loads(result.read_text(encoding="utf-8-sig"))
                wanted = release(str(found["version"]))
                # A result written by an earlier version's helper names no installer.
                if found["code"] == REFUSED and str(found.get("installer", "")).startswith("TALYX-Fork-Update-"):
                    log.warning("The update package of %s found other dependencies here; getting the full installer", found["version"])
                    self.refused, self.get_full = str(found["version"]), True
                    write_json_atomic(refused, {"version": self.refused})
                elif wanted is not None and wanted > release(current):
                    raw_error = found.get("error")
                    detail = " ".join(raw_error.split())[:200] if isinstance(raw_error, str) and raw_error.strip() else ""
                    if found["code"] not in (0, REFUSED) and detail:
                        log.warning(
                            "The update to %s did not install (code %s): %s",
                            found["version"],
                            found["code"],
                            detail,
                        )
                        self.state["problem"] = self.install_problem = t(
                            "The update to {version} did not install (its installer ended with code {code}: {error}); this is still {current}.",
                            version=found["version"],
                            code=found["code"],
                            error=detail,
                            current=current,
                        )
                    else:
                        if found["code"] != 0:
                            log.warning(
                                "The update to %s did not install (code %s)",
                                found["version"],
                                found["code"],
                            )
                        self.state["problem"] = self.install_problem = t(
                            "The update to {version} did not install (its installer ended with code {code}); this is still {current}.",
                            version=found["version"],
                            code=found["code"],
                            current=current,
                        )
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Unreadable installer result %s", result)
            result.unlink(missing_ok=True)
        seen_file = self.folder / "seen.json"
        seen = None
        if seen_file.exists():
            try:
                seen = json.loads(seen_file.read_text(encoding="utf-8"))["version"]
            except (OSError, ValueError, KeyError, TypeError):
                log.warning("Unreadable seen release notes state %s; resetting", seen_file)
                seen_file.unlink(missing_ok=True)
        for item in self.folder.glob("notes-*.md"):
            if item.name != f"notes-{current}.md":
                item.unlink(missing_ok=True)
        if seen == current:
            return False
        if (seen is None and fresh) or (seen is not None and (release(seen) or (0, 0, 0, 0)) > release(current)):
            self._seen()
            return False
        kept = self.folder / f"notes-{current}.md"
        if kept.exists():
            try:
                self._show_notes(kept.read_text(encoding="utf-8"))
                return False
            except OSError:
                log.warning("Unreadable release notes %s", kept)
        return True

    def _seen(self) -> None:
        write_json_atomic(self.folder / "seen.json", {"version": self.state["current"]})

    def _show_notes(self, notes: str) -> None:
        if notes.strip():
            self.state["notes"] = {"version": self.state["current"], "notes": notes[:NOTES_LIMIT]}
        else:
            self._seen()

    def notes_seen(self) -> dict:
        """The user has read this version's notes: they are not shown again."""
        self._seen()
        (self.folder / f"notes-{self.state['current']}.md").unlink(missing_ok=True)
        self.notes_due = False
        self._set(notes=None)
        return self.state

    async def _fetch_notes(self) -> None:
        """This version's notes from its release, when TALYX was installed by hand (none were downloaded)."""
        try:
            async with self._client() as client:
                response = await client.get(f"{FEED}/tags/v{self.state['current']}")
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            data = response.json()
            if data.get("tag_name") != "v" + self.state["current"]:
                raise ValueError("Unexpected release notes")
            self.notes_due = False
            self._show_notes(str(data.get("body") or ""))
            self._publish()
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.info("Could not read the notes of this version: %s", exc)   # asked again at the next start

    # ── checking ────────────────────────────────────────────────────────

    def _client(self, **options) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=15, trust_env=False, transport=self.transport or _UpdateTransport(), headers=HEADERS, **options)

    def _set(self, **changes) -> None:
        self.state = {**self.state, **changes}
        self._publish()

    def _publish(self) -> None:
        for queue in self.listeners:
            queue.put_nowait(self.state)

    async def run(self) -> None:
        """While the desktop app runs: ask now, then once a day, whenever the setting is on. After an update package
        refused this installation, the full installer is downloaded now: the user already asked to update."""
        while True:
            get_full, self.get_full = self.get_full, False
            if self.enabled():
                if self.notes_due:
                    await self._fetch_notes()
                await self.check()
            elif get_full:
                await self.check()
            if get_full and self.asset is not None:
                await self.download()
            await asyncio.sleep(DAY_SECONDS)

    async def check(self) -> dict:
        """Ask GitHub for the latest release; one question at a time."""
        if self.checking is None or self.checking.done():
            self.checking = asyncio.create_task(self._ask())
        await asyncio.shield(self.checking)
        return self.state

    async def _ask(self) -> None:
        changes: dict = {}
        try:
            async with self._client() as client:
                response = await client.get(f"{FEED}/latest")
                # /latest returns 404 until the first stable public release. Distinguish
                # an empty public repository from an unreachable/private channel.
                if response.status_code == 404:
                    listing = await client.get(FEED + "?per_page=1")
                    if listing.status_code == 200 and isinstance(listing.json(), list):
                        self.asset = None
                        self._set(latest=None, problem=self.install_problem, checkedAt=int(time.time() * 1000))
                        return
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            found = response.json()
            tag = str(found["tag_name"])
            version = tag.removeprefix("v")
            newer = (tag.startswith("v") and not found.get("draft") and not found.get("prerelease")
                     and found.get("html_url") == f"{RELEASES}/tag/{tag}"
                     and release(tag) is not None and release(tag) > release(self.state["current"]))
            target_platform = self.platform if self.platform is not None else sys.platform
            matched = package_of(found, None if version == self.refused else self.dependencies, platform=target_platform) if newer else None
            install_mode = "manual"
            install_command: str | None = None
            downloadable: dict | None = None
            size: int | None = None
            if matched is not None:
                if target_platform == "win32":
                    install_mode = "in_app"
                    downloadable = matched
                    size = matched["size"]
                elif target_platform == "darwin":
                    if os.environ.get("TALYX_MAC_SIGNED") == "1":
                        install_mode = "in_app"
                        downloadable = matched
                        size = matched["size"]
                    else:
                        cmd = build_macos_install_command(matched["url"], matched["sha256"])
                        if cmd is not None:
                            install_mode = "command"
                            install_command = cmd
                            size = matched["size"]
                        else:
                            log.warning(
                                "Ignoring macOS update asset with disallowed host or invalid SHA-256: %s",
                                matched.get("url"),
                            )
            self.asset = downloadable
            latest = {
                "version": version,
                "url": found["html_url"],
                "notes": (found.get("body") or "")[:NOTES_LIMIT],
                "publishedAt": found.get("published_at"),
                "installer": install_mode == "in_app",
                "size": size,
                "installMode": install_mode,
                "installCommand": install_command,
            } if newer else None
            changes = {"latest": latest, "problem": self.install_problem}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            # A proxy configuration error is one of these (ValueError); the settings page names an unusable proxy script.
            log.info("Could not check for a newer TALYX: %s", exc)
            changes = {"problem": t("Can't reach {Source}. Check your network or proxy.", Source="GitHub")}
        self._set(**changes, checkedAt=int(time.time() * 1000))

    def open_download(self) -> None:
        latest = self.state["latest"]
        if latest is None:
            raise ContractError("not_found", t("No newer version is known; check for one first."))
        webbrowser.open(latest["url"])

    # ── downloading ─────────────────────────────────────────────────────

    async def download(self) -> dict:
        """Start downloading the newer version's installer (or go on with the download already running) and return at once."""
        latest = self.state["latest"]
        if latest is None or self.asset is None:
            raise ContractError("not_found", t("No newer version with an installer is known; check for one first."))
        download = self.state["download"]
        running = self.downloading is not None and not self.downloading.done()
        if not running and not (download and download["version"] == latest["version"] and download["state"] == "ready"):
            self.downloading = asyncio.create_task(self._fetch(latest, self.asset))
            await asyncio.sleep(0)
        return self.state

    async def _fetch(self, latest: dict, asset: dict) -> None:
        version = latest["version"]
        ext = asset.get("ext", "exe")
        target = self.folder / f"TALYX-Fork-{asset['kind']}-{version}.{ext}"
        part = self.folder / f"{target.name}.{asset['sha256'][:16]}.part"
        for item in self.folder.glob("*.part"):   # one stopped download at most: another file's is of no use now
            if item != part:
                item.unlink()
        digest = hashlib.sha256()
        progress = {"version": version, "state": "downloading", "received": 0, "total": asset["size"], "problem": None, "path": None}
        self._set(download=progress)
        last = 0.0
        try:
            have = await asyncio.to_thread(_hash_into, part, digest) if part.exists() else 0
            progress = {**progress, "received": have}
            self._set(download=progress)
            if asset["size"] is None or have < asset["size"]:
                headers = {"Accept": "application/octet-stream", **({"Range": f"bytes={have}-"} if have else {})}
                async with self._client(follow_redirects=True) as client, client.stream("GET", asset["url"], headers=headers,
                                                                                         timeout=httpx.Timeout(30, read=120)) as response:
                    if have and response.status_code == 206 and response.headers.get("content-range", "").startswith(f"bytes {have}-"):
                        mode = "ab"   # the rest, after what the stopped download has
                    elif response.status_code == 200:
                        mode, digest, have = "wb", hashlib.sha256(), 0   # the whole file
                    else:
                        raise ValueError(f"HTTP {response.status_code}")
                    length = int(response.headers.get("content-length") or 0)
                    progress = {**progress, "received": have, "total": have + length if length else asset["size"]}
                    out = await asyncio.to_thread(part.open, mode)
                    try:
                        def _write_and_hash(data: bytes) -> None:
                            out.write(data)
                            digest.update(data)

                        async for chunk in response.aiter_bytes(1 << 20):
                            await asyncio.to_thread(_write_and_hash, chunk)
                            progress = {**progress, "received": progress["received"] + len(chunk)}
                            if time.monotonic() - last >= PROGRESS_SECONDS:
                                last = time.monotonic()
                                self._set(download=progress)
                    finally:
                        await asyncio.to_thread(out.close)
        except (httpx.HTTPError, ValueError, OSError) as exc:
            # What arrived is kept: trying again goes on from there.
            log.info("The download of %s stopped: %s", version, exc)
            # OSError is the file being written; the network and proxy failures are the rest.
            problem = (t("The download stopped ({reason}). Try again.", reason=str(exc) or type(exc).__name__)
                       if isinstance(exc, OSError) else t("Can't reach {Source}. Check your network or proxy.", Source="GitHub"))
            self._set(download={**progress, "state": "failed", "problem": problem})
            return
        found = digest.hexdigest()
        if found != asset["sha256"]:
            await asyncio.to_thread(part.unlink)
            log.warning("The installer of %s does not match its checksum: %s, expected %s", version, found, asset["sha256"])
            self._set(download={**progress, "state": "failed", "problem": t(
                "The downloaded installer does not match the SHA-256 checksum GitHub publishes for it (expected {expected}, got {found}), "
                "so it was deleted and not installed. Try again; if it happens again, get the installer from the release page.",
                expected=asset["sha256"][:12] + "…", found=found[:12] + "…")})
            return
        await asyncio.to_thread(part.replace, target)
        await asyncio.to_thread(write_text_atomic, self.folder / f"notes-{version}.md", latest["notes"], encoding="utf-8")   # shown once it runs
        self._set(download={**progress, "state": "ready", "path": str(target)})

    async def changes(self) -> AsyncIterator[dict]:
        queue: asyncio.Queue = asyncio.Queue()
        self.listeners.add(queue)
        try:
            yield self.state
            while True:
                yield await queue.get()
        finally:
            self.listeners.discard(queue)
