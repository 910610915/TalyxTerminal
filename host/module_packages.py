"""Third-party module package safety, two-layer staging, GitHub release/tag resolution and source metadata."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import ipaddress
import json
import logging
import re
import shutil
import time
import zipfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit
from uuid import uuid4

import aiohttp
from semantic_version import Version
from talyx_sdk import network
from talyx_sdk.atomic import write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from . import catalog as catalog_module
from .zip_safety import WINDOWS_RESERVED_NAMES as WINDOWS_RESERVED_NAMES
from .zip_safety import scan_zip_entries, validate_zip_member_path

log = logging.getLogger("talyx.module_packages")

MAX_ZIP_BYTES = 100 * 1024 * 1024        # 100 MiB compressed archive ceiling
MAX_UNZIPPED_BYTES = 300 * 1024 * 1024   # 300 MiB extracted content ceiling
MAX_ZIP_FILES = 5000
STAGE_TTL_SECONDS = 1800.0               # 30 minutes
MAX_REDIRECTS = 5
RENAME_RETRY_DELAYS = (0.05, 0.1, 0.2, 0.4, 0.8)

ALLOWED_GITHUB_HOSTS = frozenset({
    "github.com",
    "api.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "codeload.github.com",
})

STRICT_SEMVER_TAG_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
GITHUB_SHORTHAND_RE = re.compile(r"^([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$")
GITHUB_REPO_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
GITHUB_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "TALYX"}


def parse_semver(raw: str) -> Version:
    cleaned = raw.strip().lstrip("vV")
    try:
        return Version(cleaned)
    except ValueError as exc:
        raise ContractError("invalid_input", t("Invalid semantic version: {version}", version=raw)) from exc


def compare_versions(candidate: str, existing: str) -> int:
    a, b = parse_semver(candidate), parse_semver(existing)
    return -1 if a < b else 1 if a > b else 0


def is_strict_semver_tag(tag: str) -> bool:
    return STRICT_SEMVER_TAG_RE.match(tag.strip()) is not None


def tag_to_version(tag: str) -> str | None:
    match = STRICT_SEMVER_TAG_RE.match(tag.strip())
    if match:
        return f"{int(match[1])}.{int(match[2])}.{int(match[3])}"
    try:
        return str(parse_semver(tag))
    except ContractError:
        return None


def platform_version_satisfies(min_platform_version: str | None, current_platform_version: str) -> bool:
    if not min_platform_version:
        return True
    try:
        return parse_semver(current_platform_version) >= parse_semver(min_platform_version)
    except ContractError:
        return False


def requirements_hash(requirements: list[str]) -> str:
    payload = json.dumps(list(requirements), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def rename_with_retry(src: Path, dst: Path, *, delays: tuple[float, ...] = RENAME_RETRY_DELAYS) -> None:
    """Same-volume directory rename with bounded retries for transient Windows antivirus/file locks."""
    last_error: OSError | None = None
    for attempt in range(len(delays) + 1):
        try:
            src.rename(dst)
            return
        except FileNotFoundError:
            raise
        except (PermissionError, OSError) as exc:
            # Cross-volume moves (EXDEV / WinError 17) never succeed on retry; fail fast so callers fall back immediately.
            if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                raise
            last_error = exc
            if attempt >= len(delays):
                break
            time.sleep(delays[attempt])
    assert last_error is not None
    raise last_error


def rmtree_with_retry(
    path: Path,
    *,
    ignore_errors: bool = False,
    delays: tuple[float, ...] = RENAME_RETRY_DELAYS,
) -> bool:
    """Remove a directory tree with bounded retries for transient Windows file locks. Returns True if gone."""
    if not path.exists():
        return True
    last_error: OSError | None = None
    for attempt in range(len(delays) + 1):
        try:
            shutil.rmtree(path)
            return True
        except FileNotFoundError:
            return True
        except (PermissionError, OSError) as exc:
            last_error = exc
            if attempt >= len(delays):
                break
            time.sleep(delays[attempt])
    if ignore_errors:
        log.warning("Could not immediately remove %s (%s); leaving for later cleanup", path, last_error)
        return False
    assert last_error is not None
    raise last_error


def _validate_zip_member_path(member: str, destination: Path) -> Path:
    _, target = validate_zip_member_path(member, destination, error_code="invalid_module")
    return target


def extract_safe_zip(archive_path: Path, destination: Path) -> None:
    """Validate and extract a module ZIP safely: size/count limits, no traversal, symlinks, reserved names or collisions."""
    try:
        compressed_size = archive_path.stat().st_size
    except OSError as exc:
        raise ContractError("invalid_input", t("The archive cannot be read ({exc})", exc=exc)) from exc
    if compressed_size > MAX_ZIP_BYTES:
        raise ContractError(
            "invalid_module",
            t("The archive exceeds the {limit} MB size limit", limit=MAX_ZIP_BYTES // (1024 * 1024)),
        )
    try:
        archive_ctx = zipfile.ZipFile(archive_path)
    except (zipfile.BadZipFile, OSError) as exc:
        raise ContractError("invalid_module", t("The archive is not a valid ZIP file ({exc})", exc=exc)) from exc
    with archive_ctx as archive:
        validated = scan_zip_entries(
            archive,
            destination,
            max_files=MAX_ZIP_FILES,
            error_code="invalid_module",
            too_many_files_message=t("The archive contains too many files (maximum {limit})", limit=MAX_ZIP_FILES),
        )
        declared_total = sum(max(0, info.file_size) for info, _, _ in validated if not info.is_dir())
        if declared_total > MAX_UNZIPPED_BYTES:
            raise ContractError(
                "invalid_module",
                t("The extracted archive exceeds the {limit} MB limit", limit=MAX_UNZIPPED_BYTES // (1024 * 1024)),
            )
        written = 0
        try:
            for info, _, target in validated:
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info, "r") as src, target.open("wb") as dst:
                    while chunk := src.read(65536):
                        written += len(chunk)
                        if written > MAX_UNZIPPED_BYTES:
                            raise ContractError(
                                "invalid_module",
                                t("The extracted archive exceeds the {limit} MB limit", limit=MAX_UNZIPPED_BYTES // (1024 * 1024)),
                            )
                        dst.write(chunk)
        except OSError as exc:
            raise ContractError("invalid_module", t("Could not extract archive entry ({exc})", exc=exc)) from exc


def _locate_module_root(unpack_dir: Path) -> Path:
    if (unpack_dir / catalog_module.MANIFEST).is_file():
        return unpack_dir
    roots = [
        path for path in unpack_dir.iterdir()
        if path.is_dir() and not path.name.startswith(".") and (path / catalog_module.MANIFEST).is_file()
    ]
    if len(roots) == 1:
        return roots[0]
    raise ContractError("invalid_module", t("The package has no talyx.module.json"))


@dataclass
class SourceRecord:
    sourceType: str                       # "local" | "github"
    repo: str | None = None               # "owner/repo"
    sourceKind: str | None = None         # "release" | "tag" | None
    installedRef: str | None = None
    installedAsset: str | None = None
    etag: str | None = None
    latestVersion: str | None = None
    latestTag: str | None = None
    latestCheckedAt: int | None = None
    latestUrl: str | None = None
    latestSourceKind: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SourceRecord:
        kwargs = {f.name: data.get(f.name) for f in fields(cls)}
        kwargs["sourceType"] = str(kwargs["sourceType"] or "local")
        return cls(**kwargs)


@dataclass
class StagedPackage:
    token: str
    stage_container: Path                 # installed-modules/.stage-<uuid>
    module_dir: Path                      # installed-modules/.stage-<uuid>/<id>
    manifest: dict[str, Any]
    source_record: SourceRecord
    source_display: str
    created_at: float = field(default_factory=time.monotonic)


class StagingStore:
    """Tracks inspected two-layer staged packages with automatic 30-minute TTL eviction."""

    def __init__(self, installed_root: Path, *, ttl_seconds: float = STAGE_TTL_SECONDS):
        self.installed_root = installed_root
        self.ttl_seconds = ttl_seconds
        self._items: dict[str, StagedPackage] = {}

    def sweep(self) -> None:
        now = time.monotonic()
        expired = [token for token, pkg in self._items.items() if now - pkg.created_at > self.ttl_seconds]
        for token in expired:
            self.discard(token)

    def put(self, package: StagedPackage) -> StagedPackage:
        self.sweep()
        self._items[package.token] = package
        return package

    def get(self, token: str) -> StagedPackage:
        self.sweep()
        package = self._items.get(token)
        if package is None or not package.module_dir.is_dir():
            self._items.pop(token, None)
            raise ContractError("not_found", t("The inspected package has expired; inspect the source again."))
        return package

    def pop(self, token: str) -> StagedPackage:
        package = self.get(token)
        self._items.pop(token, None)
        return package

    def discard(self, token: str) -> None:
        package = self._items.pop(token, None)
        if package is not None:
            rmtree_with_retry(package.stage_container, ignore_errors=True)

    def clear_all(self) -> None:
        for token in list(self._items):
            self.discard(token)


def stage_to_two_layer(
    installed_root: Path,
    *,
    source_path: Path,
    source_record: SourceRecord,
    source_display: str,
) -> StagedPackage:
    """Copy a folder or safely unpack a ZIP into ``installed-modules/.stage-<uuid>/<id>/``."""
    installed_root.mkdir(parents=True, exist_ok=True)
    token = uuid4().hex
    stage_container = installed_root / f".stage-{token}"
    unpack_dir = stage_container / "_unpack"
    unpack_dir.mkdir(parents=True, exist_ok=True)
    try:
        if source_path.is_dir():
            shutil.copytree(
                source_path,
                unpack_dir,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "node_modules", ".git", ".venv", ".pytest_cache"),
            )
        elif source_path.is_file():
            extract_safe_zip(source_path, unpack_dir)
        else:
            raise ContractError("invalid_input", t("{source} is neither a folder nor a zip file", source=source_path))
        root = _locate_module_root(unpack_dir)
        manifest = catalog_module.read_manifest(root)
        module_id = manifest["id"]
        module_dir = stage_container / module_id
        rename_with_retry(root, module_dir)
        rmtree_with_retry(unpack_dir, ignore_errors=True)
        return StagedPackage(
            token=token,
            stage_container=stage_container,
            module_dir=module_dir,
            manifest=manifest,
            source_record=source_record,
            source_display=source_display,
        )
    except BaseException:
        rmtree_with_retry(stage_container, ignore_errors=True)
        raise


@dataclass(frozen=True)
class GitHubTarget:
    owner: str
    repo: str
    tag: str | None = None

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}"


def normalize_repository_slug(repository_url: str | None) -> str | None:
    if not repository_url or not isinstance(repository_url, str):
        return None
    target = parse_github_source(repository_url, strict_url_only=True)
    return target.slug if target is not None else None


def parse_github_source(raw: str, *, strict_url_only: bool = False) -> GitHubTarget | None:
    """Parse ``owner/repo`` or a GitHub HTTPS repository/release/tag URL. Raises on disallowed URLs."""
    text = raw.strip()
    if not text:
        return None
    lowered = text.lower()
    if "://" in text:
        parsed = urlsplit(text)
        if parsed.scheme != "https":
            raise ContractError("invalid_input", t("Only HTTPS GitHub URLs are supported."))
        host = (parsed.hostname or "").lower()
        if host != "github.com" or parsed.username is not None or parsed.password is not None or parsed.port not in (None, 443):
            raise ContractError("invalid_input", t("Only official github.com repository URLs are supported."))
        parts = [segment for segment in parsed.path.split("/") if segment]
        if len(parts) < 2:
            raise ContractError("invalid_input", t("Specify a GitHub repository as owner/repo or https://github.com/owner/repo."))
        owner, repo = parts[0], parts[1].removesuffix(".git")
        if (
            owner in (".", "..")
            or repo in (".", "..")
            or not GITHUB_REPO_SEGMENT_RE.match(owner)
            or not GITHUB_REPO_SEGMENT_RE.match(repo)
        ):
            raise ContractError("invalid_input", t("Invalid GitHub repository name."))
        tag = None
        if len(parts) == 2:
            return GitHubTarget(owner, repo, None)
        if len(parts) == 3 and parts[2] == "releases":
            return GitHubTarget(owner, repo, None)
        if len(parts) == 4 and parts[2] == "releases" and parts[3] == "latest":
            return GitHubTarget(owner, repo, None)
        if len(parts) == 5 and parts[2] == "releases" and parts[3] == "tag" and parts[4]:
            tag = parts[4]
            if tag in (".", "..") or not GITHUB_REPO_SEGMENT_RE.match(tag):
                raise ContractError("invalid_input", t("Invalid GitHub release tag."))
            return GitHubTarget(owner, repo, tag)
        if len(parts) == 4 and parts[2] == "tree" and parts[3]:
            tag = parts[3]
            if tag in (".", "..") or not GITHUB_REPO_SEGMENT_RE.match(tag):
                raise ContractError("invalid_input", t("Invalid GitHub release tag."))
            return GitHubTarget(owner, repo, tag)
        raise ContractError(
            "invalid_input",
            t("Unsupported GitHub URL; use a repository, release, or version tag URL."),
        )
    if strict_url_only:
        return None
    # Treat ``owner/repo`` as GitHub shorthand only when it is not an existing local path and has no drive prefix.
    if "\\" not in text and ":" not in text and not lowered.startswith((".", "/")):
        match = GITHUB_SHORTHAND_RE.match(text)
        if match:
            owner, repo = match[1], match[2].removesuffix(".git")
            if owner not in (".", "..") and repo not in (".", "..") and not Path(text).exists():
                return GitHubTarget(owner, repo, None)
    return None


def validate_allowed_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    allowed_loopback_origin: tuple[str, int] | None = None,
) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.username is not None or parsed.password is not None:
        raise ContractError("invalid_input", t("Refused URL containing embedded credentials."))
    if parsed.scheme == "http":
        if (
            allowed_loopback_origin is not None
            and host == allowed_loopback_origin[0]
            and parsed.port == allowed_loopback_origin[1]
        ):
            return url
        raise ContractError("invalid_input", t("Refused non-HTTPS download URL: {url}", url=url))
    if parsed.scheme != "https":
        raise ContractError("invalid_input", t("Refused non-HTTPS download URL: {url}", url=url))
    if parsed.port not in (None, 443):
        raise ContractError("invalid_input", t("Refused non-standard port in GitHub URL."))
    if host not in allowed_hosts:
        raise ContractError("invalid_input", t("Refused redirect to disallowed host: {host}", host=host or "(empty)"))
    return url


def validate_github_url(url: str) -> str:
    return validate_allowed_url(url, allowed_hosts=ALLOWED_GITHUB_HOSTS)


@dataclass
class HttpAnswer:
    status: int
    headers: dict[str, str]
    body: bytes


_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def is_allowed_routable_ip(
    address: str,
    host: str = "",
    *,
    allowed_hosts: frozenset[str] = ALLOWED_GITHUB_HOSTS,
) -> bool:
    """Allow globally routable IPs, plus RFC 2544 TUN fake-IP (198.18.0.0/15) ONLY for TLS-verified allowlist hosts.
    Loopback, LAN (RFC1918), link-local (169.254/16, fe80::/10), multicast, and other reserved IPs remain blocked."""
    if network.is_public_ip(address):
        return True
    if host.lower() in allowed_hosts:
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            return False
        if parsed.version == 4 and parsed in _TUN_FAKE_IP_NET:
            return True
    return False


def is_github_routable_ip(address: str, host: str = "") -> bool:
    """Allow globally routable IPs, plus RFC 2544 TUN fake-IP (198.18.0.0/15) ONLY for TLS-verified GitHub allowlist hosts.
    Loopback, LAN (RFC1918), link-local (169.254/16, fe80::/10), multicast, and other reserved IPs remain blocked."""
    return is_allowed_routable_ip(address, host, allowed_hosts=ALLOWED_GITHUB_HOSTS)


class _AllowlistedSafeResolver(aiohttp.ThreadedResolver):
    """DNS resolver blocking private/loopback/link-local targets while tolerating TUN fake-IP on allowlisted hosts."""

    def __init__(self, allowed_hosts: frozenset[str] = ALLOWED_GITHUB_HOSTS):
        super().__init__()
        self._allowed_hosts = allowed_hosts

    async def resolve(self, host: str, port: int = 0, family: int = 0):
        records = await super().resolve(host, port, family)
        if not records:
            raise OSError(f"Host {host!r} resolved to no address")
        for record in records:
            if not is_allowed_routable_ip(str(record["host"]), host, allowed_hosts=self._allowed_hosts):
                raise network.PublicTargetError(
                    "Public HTTP(S) connections cannot target local, private, or reserved addresses"
                )
        return records


class _GitHubSafeResolver(_AllowlistedSafeResolver):
    """DNS resolver blocking private/loopback/link-local targets while tolerating TUN fake-IP on allowlisted GitHub hosts."""

    def __init__(self):
        super().__init__(ALLOWED_GITHUB_HOSTS)


def build_allowed_session(
    *,
    allowed_hosts: frozenset[str],
    is_loopback: bool = False,
    connect_timeout: float = 15,
    read_timeout: float | None = None,
    total_timeout: float | None = 60,
    limit: int = 16,
    limit_per_host: int = 8,
    keepalive_timeout: float = 30.0,
) -> aiohttp.ClientSession:
    """Create an allowlisted, proxy-aware ``aiohttp.ClientSession`` suitable for reuse across requests."""
    connector: aiohttp.BaseConnector
    if is_loopback:
        connector = aiohttp.TCPConnector(
            use_dns_cache=False,
            limit=limit,
            limit_per_host=limit_per_host,
            keepalive_timeout=keepalive_timeout,
        )
    else:
        connector = network.SystemConnector(
            public_only=False,
            proxy_remote_dns=True,
            resolver=_AllowlistedSafeResolver(allowed_hosts),
            use_dns_cache=False,
            limit=limit,
            limit_per_host=limit_per_host,
            keepalive_timeout=keepalive_timeout,
        )
    timeout = aiohttp.ClientTimeout(
        total=total_timeout,
        connect=connect_timeout,
        sock_connect=connect_timeout,
        sock_read=read_timeout,
    )
    return aiohttp.ClientSession(connector=connector, timeout=timeout)


async def fetch_allowed_bytes(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    allowed_loopback_origin: tuple[str, int] | None = None,
    headers: dict[str, str] | None = None,
    default_headers: dict[str, str] | None = None,
    max_bytes: int = MAX_ZIP_BYTES,
    connect_timeout: float = 15,
    read_timeout: float | None = None,
    total_timeout: float | None = 60,
    max_redirects: int = MAX_REDIRECTS,
    source_name: str = "GitHub",
    too_large_code: str = "invalid_module",
    session_factory: Callable[[], aiohttp.ClientSession] | None = None,
    session: aiohttp.ClientSession | None = None,
) -> HttpAnswer:
    """Fetch a URL with caller-supplied host allowlist, manual redirect validation (<= max_redirects hops),
    system proxy + TUN compatibility, and non-public IP blocking (plus optional pinned loopback origin for local dev)."""
    current = validate_allowed_url(
        url,
        allowed_hosts=allowed_hosts,
        allowed_loopback_origin=allowed_loopback_origin,
    )
    initial_parsed = urlsplit(current)
    initial_host = (initial_parsed.hostname or "").lower()
    is_loopback = (
        allowed_loopback_origin is not None
        and initial_parsed.scheme == "http"
        and initial_host == allowed_loopback_origin[0]
        and initial_parsed.port == allowed_loopback_origin[1]
    )
    req_headers = {**(default_headers or {}), **(headers or {})}

    def default_factory() -> aiohttp.ClientSession:
        return build_allowed_session(
            allowed_hosts=allowed_hosts,
            is_loopback=is_loopback,
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
            total_timeout=total_timeout,
        )

    async def _run(active_session: aiohttp.ClientSession) -> HttpAnswer:
        nonlocal current
        for _hop in range(max_redirects + 1):
            validate_allowed_url(
                current,
                allowed_hosts=allowed_hosts,
                allowed_loopback_origin=allowed_loopback_origin,
            )
            hop_host = (urlsplit(current).hostname or "").lower()
            hop_headers = dict(req_headers)
            if hop_host != initial_host:
                hop_headers.pop("If-None-Match", None)
            async with active_session.get(current, headers=hop_headers, allow_redirects=False) as response:
                resp_headers = {k.lower(): v for k, v in response.headers.items()}
                if response.status in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        raise ContractError("unavailable", t("GitHub returned a redirect without a destination."))
                    current = validate_allowed_url(
                        urljoin(current, location),
                        allowed_hosts=allowed_hosts,
                        allowed_loopback_origin=allowed_loopback_origin,
                    )
                    continue
                buf = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        raise ContractError(
                            too_large_code,
                            t("The download exceeds the {limit} MB size limit", limit=max(1, max_bytes // (1024 * 1024))),
                        )
                return HttpAnswer(response.status, resp_headers, bytes(buf))
        raise ContractError("unavailable", t("Too many redirects while contacting GitHub."))

    try:
        if session is not None:
            return await _run(session)
        factory = session_factory or default_factory
        async with factory() as owned_session:
            return await _run(owned_session)
    except ContractError:
        raise
    except network.PublicTargetError as exc:
        raise ContractError("invalid_input", str(exc)) from exc
    except (aiohttp.ClientError, TimeoutError, OSError, network.NetworkConfigurationError) as exc:
        raise ContractError(
            "unavailable",
            t("Can't reach {Source}. Check your network or proxy.", Source=source_name),
        ) from exc


async def fetch_github_bytes(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int = MAX_ZIP_BYTES,
    session_factory: Callable[[], aiohttp.ClientSession] | None = None,
) -> HttpAnswer:
    """Fetch a GitHub URL with strict host allowlist, manual redirect validation (<= 5 hops),
    system proxy + TUN compatibility, and non-public IP blocking."""
    return await fetch_allowed_bytes(
        url,
        allowed_hosts=ALLOWED_GITHUB_HOSTS,
        headers=headers,
        default_headers=GITHUB_HEADERS,
        max_bytes=max_bytes,
        connect_timeout=15,
        total_timeout=60,
        source_name="GitHub",
        too_large_code="invalid_module",
        session_factory=session_factory,
    )


def _raise_if_rate_limited(answer: HttpAnswer) -> None:
    if answer.status in (403, 429):
        remaining = answer.headers.get("x-ratelimit-remaining")
        if answer.status == 429 or remaining == "0" or b"rate limit" in answer.body.lower():
            raise ContractError(
                "rate_limited",
                t("GitHub API rate limit reached. Try again later."),
            )


@dataclass
class GitHubResolution:
    repo: str
    source_kind: str                      # "release" | "tag"
    tag: str
    version: str
    download_url: str
    asset_name: str | None
    html_url: str
    etag: str | None = None


def _pick_release_download(owner: str, repo: str, release_obj: dict[str, Any]) -> tuple[str, str | None]:
    tag_name = release_obj.get("tag_name")
    if not isinstance(tag_name, str) or not tag_name.strip():
        raise ContractError("unavailable", t("GitHub returned an unreadable release payload."))
    assets = release_obj.get("assets") or []
    zip_assets = [
        asset for asset in assets
        if isinstance(asset, dict)
        and isinstance(asset.get("name"), str)
        and asset["name"].lower().endswith(".zip")
        and isinstance(asset.get("browser_download_url"), str)
    ]
    if zip_assets:
        chosen = zip_assets[0]
        return chosen["browser_download_url"], chosen["name"]
    return f"https://codeload.github.com/{owner}/{repo}/zip/refs/tags/{tag_name}", None


def _resolution_from_release(
    target: GitHubTarget,
    release_obj: Any,
    etag: str | None,
) -> GitHubResolution:
    raw_tag = release_obj.get("tag_name") if isinstance(release_obj, dict) else None
    if not isinstance(raw_tag, str) or not raw_tag.strip():
        raise ContractError("unavailable", t("GitHub returned an unreadable release payload."))
    version = tag_to_version(raw_tag)
    if not version:
        raise ContractError("invalid_module", t("Release tag {tag} is not a valid semantic version.", tag=raw_tag))
    download_url, asset_name = _pick_release_download(target.owner, target.repo, release_obj)
    return GitHubResolution(
        repo=target.slug,
        source_kind="release",
        tag=raw_tag,
        version=version,
        download_url=download_url,
        asset_name=asset_name,
        html_url=str(release_obj.get("html_url") or f"{target.url}/releases/tag/{raw_tag}"),
        etag=etag,
    )


async def resolve_github_target(
    target: GitHubTarget,
    *,
    etag: str | None = None,
    session_factory: Callable[[], aiohttp.ClientSession] | None = None,
) -> GitHubResolution | None:
    """Resolve latest non-draft, non-prerelease GitHub Release, or fall back to strict SemVer tag.

    Returns ``None`` when ``etag`` matches (HTTP 304 Not Modified). Never falls back to default branch HEAD.
    """
    owner, repo = target.owner, target.repo
    if target.tag:
        tag_url = f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{target.tag}"
        ans = await fetch_github_bytes(tag_url, max_bytes=2 * 1024 * 1024, session_factory=session_factory)
        _raise_if_rate_limited(ans)
        if ans.status == 200:
            try:
                release_obj = json.loads(ans.body)
            except ValueError as exc:
                raise ContractError("unavailable", t("GitHub returned an unreadable release payload.")) from exc
            return _resolution_from_release(target, release_obj, ans.headers.get("etag"))
        if ans.status != 404:
            raise ContractError("unavailable", t("GitHub returned HTTP {status} for {repo}.", status=ans.status, repo=target.slug))
        if not is_strict_semver_tag(target.tag):
            raise ContractError(
                "invalid_module",
                t("Tag {tag} is not a strict semantic version (vX.Y.Z); branch refs are not allowed.", tag=target.tag),
            )
        tags_url = f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=100"
        tags_ans = await fetch_github_bytes(tags_url, max_bytes=2 * 1024 * 1024, session_factory=session_factory)
        _raise_if_rate_limited(tags_ans)
        if tags_ans.status != 200:
            raise ContractError("not_found", t("GitHub repository {repo} or tag {tag} was not found.", repo=target.slug, tag=target.tag))
        try:
            tags = json.loads(tags_ans.body)
        except ValueError as exc:
            raise ContractError("unavailable", t("GitHub returned an unreadable tags payload.")) from exc
        if not any(isinstance(item, dict) and item.get("name") == target.tag for item in tags):
            raise ContractError("not_found", t("Tag {tag} was not found in {repo}.", tag=target.tag, repo=target.slug))
        version = tag_to_version(target.tag)
        assert version is not None
        return GitHubResolution(
            repo=target.slug,
            source_kind="tag",
            tag=target.tag,
            version=version,
            download_url=f"https://codeload.github.com/{owner}/{repo}/zip/refs/tags/{target.tag}",
            asset_name=None,
            html_url=f"{target.url}/releases/tag/{target.tag}",
            etag=tags_ans.headers.get("etag"),
        )

    # Latest non-draft, non-prerelease release first (with ETag support).
    latest_url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    extra_headers = {"If-None-Match": etag} if etag else {}
    ans = await fetch_github_bytes(latest_url, headers=extra_headers, max_bytes=2 * 1024 * 1024, session_factory=session_factory)
    _raise_if_rate_limited(ans)
    if ans.status == 304:
        return None
    if ans.status == 200:
        try:
            release_obj = json.loads(ans.body)
        except ValueError as exc:
            raise ContractError("unavailable", t("GitHub returned an unreadable release payload.")) from exc
        if isinstance(release_obj, dict) and not release_obj.get("draft") and not release_obj.get("prerelease"):
            return _resolution_from_release(target, release_obj, ans.headers.get("etag"))
    elif ans.status != 404:
        raise ContractError("unavailable", t("GitHub returned HTTP {status} for {repo}.", status=ans.status, repo=target.slug))

    # No published release (404): fall back to latest strict SemVer tag (v?X.Y.Z), NEVER default branch HEAD.
    tags_url = f"https://api.github.com/repos/{owner}/{repo}/tags?per_page=100"
    tags_ans = await fetch_github_bytes(tags_url, headers=extra_headers, max_bytes=2 * 1024 * 1024, session_factory=session_factory)
    _raise_if_rate_limited(tags_ans)
    if tags_ans.status == 304:
        return None
    if tags_ans.status == 404:
        raise ContractError("not_found", t("GitHub repository {repo} was not found.", repo=target.slug))
    if tags_ans.status != 200:
        raise ContractError("unavailable", t("GitHub returned HTTP {status} for {repo}.", status=tags_ans.status, repo=target.slug))
    try:
        tags = json.loads(tags_ans.body)
    except ValueError as exc:
        raise ContractError("unavailable", t("GitHub returned an unreadable tags payload.")) from exc
    candidates: list[tuple[Version, str, str]] = []
    for entry in tags if isinstance(tags, list) else []:
        name = entry.get("name") if isinstance(entry, dict) else None
        if isinstance(name, str) and is_strict_semver_tag(name):
            ver = tag_to_version(name)
            if ver is not None:
                candidates.append((parse_semver(ver), name, ver))
    if not candidates:
        raise ContractError(
            "not_found",
            t("Repository {repo} has no published release or semantic version tag (vX.Y.Z).", repo=target.slug),
        )
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_tag, best_version = candidates[0]
    return GitHubResolution(
        repo=target.slug,
        source_kind="tag",
        tag=best_tag,
        version=best_version,
        download_url=f"https://codeload.github.com/{owner}/{repo}/zip/refs/tags/{best_tag}",
        asset_name=None,
        html_url=f"{target.url}/releases/tag/{best_tag}",
        etag=tags_ans.headers.get("etag"),
    )


async def download_github_package(
    resolution: GitHubResolution,
    installed_root: Path,
    *,
    session_factory: Callable[[], aiohttp.ClientSession] | None = None,
) -> StagedPackage:
    """Download the resolved GitHub ZIP and unpack into a two-layer staging directory."""
    ans = await fetch_github_bytes(
        resolution.download_url,
        headers={"Accept": "application/octet-stream"},
        max_bytes=MAX_ZIP_BYTES,
        session_factory=session_factory,
    )
    _raise_if_rate_limited(ans)
    if ans.status != 200:
        raise ContractError(
            "unavailable",
            t("GitHub returned HTTP {status} while downloading {repo}.", status=ans.status, repo=resolution.repo),
        )
    installed_root.mkdir(parents=True, exist_ok=True)
    tmp_zip = installed_root / f".download-{uuid4().hex}.zip"
    try:
        await asyncio.to_thread(tmp_zip.write_bytes, ans.body)
        record = SourceRecord(
            sourceType="github",
            repo=resolution.repo,
            sourceKind=resolution.source_kind,
            installedRef=resolution.tag,
            installedAsset=resolution.asset_name,
            etag=resolution.etag,
            latestVersion=resolution.version,
            latestTag=resolution.tag,
            latestCheckedAt=int(time.time() * 1000),
            latestUrl=resolution.html_url,
            latestSourceKind=resolution.source_kind,
        )
        return await asyncio.to_thread(
            stage_to_two_layer,
            installed_root,
            source_path=tmp_zip,
            source_record=record,
            source_display=f"https://github.com/{resolution.repo} ({resolution.tag})",
        )
    finally:
        with contextlib.suppress(OSError):
            tmp_zip.unlink(missing_ok=True)


class ModuleSourcesStore:
    """Persists external module source & update tracking in ``<dataDir>/platform/module-sources.json``."""

    def __init__(self, path: Path):
        self.path = path
        self._records: dict[str, SourceRecord] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("Unreadable module sources file %s; starting empty", self.path)
            return
        if isinstance(raw, dict):
            for module_id, entry in raw.items():
                if isinstance(module_id, str) and isinstance(entry, dict):
                    self._records[module_id] = SourceRecord.from_dict(entry)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(self.path, {mid: rec.to_dict() for mid, rec in sorted(self._records.items())})

    def get(self, module_id: str) -> SourceRecord | None:
        return self._records.get(module_id)

    def all(self) -> dict[str, SourceRecord]:
        return dict(self._records)

    def set(self, module_id: str, record: SourceRecord) -> None:
        self._records[module_id] = record
        self._save()

    def remove(self, module_id: str) -> None:
        if module_id in self._records:
            del self._records[module_id]
            self._save()
