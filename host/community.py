"""Community Discover catalog, strict content verification, atomic cache, preview proxy, and import forwarding."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from talyx_sdk.atomic import write_atomic, write_json_atomic
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

from .catalog import MAX_PREVIEW_BYTES
from .module_packages import (
    build_allowed_session,
    fetch_allowed_bytes,
    parse_semver,
    platform_version_satisfies,
)
from .updates import current_version

if TYPE_CHECKING:
    from .app import Host

log = logging.getLogger("talyx.community")

COMMUNITY_GITHUB_HOSTS = frozenset({"raw.githubusercontent.com"})
DEFAULT_COMMUNITY_BASE = "https://raw.githubusercontent.com/TalyxTerminal/tt-community"
COMMUNITY_FEED_ENV = "TALYX_COMMUNITY_FEED"
COMMUNITY_HEADERS = {"Accept": "*/*", "User-Agent": "TALYX"}

CONNECT_TIMEOUT_SECONDS = 5.0
READ_TIMEOUT_SECONDS = 12.0
TOTAL_TIMEOUT_SECONDS = 20.0
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_ITEM_TEXT_BYTES = 512 * 1024
PREVIEW_CACHE_MAX_BYTES = 150 * 1024 * 1024

ITEM_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
ITEM_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
GITHUB_HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
UPDATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
VALID_DOMAINS = frozenset({"universal", "us", "cn", "hktw", "crypto", "fx"})
SAFE_PATH_CHARS_RE = re.compile(r"^[A-Za-z0-9_./-]+$")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _detect_bitmap_format(data: bytes) -> tuple[str, str] | None:
    """Return ``(ext, media_type)`` for valid PNG/JPEG/WebP headers; ``None`` for SVG or anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def _resolve_feed_base(raw_override: str | None = None) -> tuple[str, tuple[str, int] | None]:
    """Return ``(base_url, allowed_loopback_origin)``.

    Production uses ``https://raw.githubusercontent.com/TalyxTerminal/tt-community``.
    ``TALYX_COMMUNITY_FEED`` only allows explicit ``http://127.0.0.1:<port>`` or ``http://localhost:<port>``.
    """
    raw = raw_override if raw_override is not None else os.environ.get(COMMUNITY_FEED_ENV, "")
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return DEFAULT_COMMUNITY_BASE, None
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
    except ValueError as exc:
        raise ContractError(
            "invalid_input",
            t("TALYX_COMMUNITY_FEED must be an http://127.0.0.1:<port> or http://localhost:<port> URL."),
        ) from exc
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "http"
        or host not in ("127.0.0.1", "localhost")
        or port is None
        or not (1 <= port <= 65535)
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ContractError(
            "invalid_input",
            t("TALYX_COMMUNITY_FEED must be an http://127.0.0.1:<port> or http://localhost:<port> URL."),
        )
    return cleaned, (host, port)


def _validate_item_path(item_id: str, path: Any, *, must_be_files: bool = False) -> str:
    if not isinstance(path, str) or not path or "\\" in path or path.startswith("/") or path.endswith("/"):
        raise ContractError("invalid_input", t("Community catalog entry contains an invalid file path."))
    if ".." in path or "//" in path or not SAFE_PATH_CHARS_RE.match(path):
        raise ContractError("invalid_input", t("Community catalog entry contains an invalid file path."))
    prefix = f"items/{item_id}/files/" if must_be_files else f"items/{item_id}/"
    if not path.startswith(prefix) or len(path) <= len(prefix):
        raise ContractError("invalid_input", t("Community catalog entry path escapes its item directory."))
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ContractError("invalid_input", t("Community catalog entry contains an invalid file path."))
    return path


def _validate_blob_ref(item_id: str, raw: Any, *, must_be_files: bool = False, max_size: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ContractError("invalid_input", t("Community catalog file reference must be an object."))
    path = _validate_item_path(item_id, raw.get("path"), must_be_files=must_be_files)
    sha = raw.get("sha256")
    if not isinstance(sha, str) or not SHA256_RE.match(sha):
        raise ContractError("invalid_input", t("Community catalog file reference has an invalid sha256."))
    size = raw.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0 or size > max_size:
        raise ContractError("invalid_input", t("Community catalog file reference has an invalid size."))
    return {"path": path, "sha256": sha, "size": size}


def _validate_index(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        raise ContractError("invalid_input", t("Unsupported community catalog schemaVersion."))
    generated_at = raw.get("generatedAt")
    if not isinstance(generated_at, str) or not generated_at.strip():
        raise ContractError("invalid_input", t("Community catalog is missing generatedAt."))
    raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        raise ContractError("invalid_input", t("Community catalog items must be a list."))

    seen_ids: set[str] = set()
    items: list[dict[str, Any]] = []
    for entry in raw_items:
        if not isinstance(entry, dict):
            raise ContractError("invalid_input", t("Community catalog item must be an object."))
        item_id = entry.get("id")
        if not isinstance(item_id, str) or not ITEM_ID_RE.match(item_id):
            raise ContractError("invalid_input", t("Community catalog item has an invalid id."))
        if item_id in seen_ids:
            raise ContractError("invalid_input", t("Community catalog contains duplicate item id {id}.", id=item_id))
        seen_ids.add(item_id)

        module_id = entry.get("module")
        category = entry.get("category")
        if not isinstance(module_id, str) or not module_id.strip() or not isinstance(category, str) or not category.strip():
            raise ContractError("invalid_input", t("Community catalog item {id} is missing module or category.", id=item_id))

        official = entry.get("official")
        if not isinstance(official, bool):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid official flag.", id=item_id))

        featured = entry.get("featured")
        if featured is not None and (not isinstance(featured, int) or isinstance(featured, bool) or featured < 0):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid featured rank.", id=item_id))

        version = entry.get("version")
        min_platform = entry.get("minPlatformVersion")
        if not isinstance(version, str) or not isinstance(min_platform, str):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid version metadata.", id=item_id))
        parse_semver(version)
        parse_semver(min_platform)

        license_id = entry.get("license")
        if not isinstance(license_id, str) or not license_id.strip():
            raise ContractError("invalid_input", t("Community catalog item {id} is missing license.", id=item_id))

        author = entry.get("author")
        if not isinstance(author, dict):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid author.", id=item_id))
        author_name = author.get("name")
        author_github = author.get("github")
        if (
            not isinstance(author_name, str)
            or not author_name.strip()
            or not isinstance(author_github, str)
            or not GITHUB_HANDLE_RE.match(author_github)
        ):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid author handle.", id=item_id))

        domains = entry.get("domains")
        if not isinstance(domains, list) or not domains or any(
            not isinstance(m, str) or m not in VALID_DOMAINS for m in domains
        ):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid domains.", id=item_id))

        tags = entry.get("tags")
        if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag.strip() for tag in tags):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid tags.", id=item_id))

        updated_at = entry.get("updatedAt")
        if not isinstance(updated_at, str) or not UPDATED_AT_RE.match(updated_at):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid updatedAt date.", id=item_id))

        default_locale = entry.get("defaultLocale")
        locales_raw = entry.get("locales")
        if not isinstance(default_locale, str) or not default_locale.strip() or not isinstance(locales_raw, dict) or not locales_raw:
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid locales.", id=item_id))
        locales: dict[str, dict[str, str]] = {}
        for loc_key, loc_val in locales_raw.items():
            if (
                not isinstance(loc_key, str)
                or not loc_key.strip()
                or not isinstance(loc_val, dict)
                or not isinstance(loc_val.get("title"), str)
                or not loc_val["title"].strip()
                or not isinstance(loc_val.get("summary"), str)
            ):
                raise ContractError("invalid_input", t("Community catalog item {id} has invalid locale entry.", id=item_id))
            locales[loc_key] = {"title": loc_val["title"], "summary": loc_val["summary"]}
        if default_locale not in locales:
            raise ContractError("invalid_input", t("Community catalog item {id} defaultLocale is missing from locales.", id=item_id))

        item_commit = entry.get("itemCommit")
        if not isinstance(item_commit, str) or not ITEM_COMMIT_RE.match(item_commit):
            raise ContractError("invalid_input", t("Community catalog item {id} has invalid itemCommit.", id=item_id))

        detail = _validate_blob_ref(item_id, entry.get("detail"), max_size=MAX_ITEM_TEXT_BYTES)

        readmes_raw = entry.get("readmes")
        if not isinstance(readmes_raw, dict) or not readmes_raw:
            raise ContractError("invalid_input", t("Community catalog item {id} is missing readmes.", id=item_id))
        readmes: dict[str, dict[str, Any]] = {}
        for loc_key, ref in readmes_raw.items():
            if not isinstance(loc_key, str) or not loc_key.strip():
                raise ContractError("invalid_input", t("Community catalog item {id} has invalid readme locale.", id=item_id))
            readmes[loc_key] = _validate_blob_ref(item_id, ref, max_size=MAX_ITEM_TEXT_BYTES)

        preview = None
        if entry.get("preview") is not None:
            preview = _validate_blob_ref(item_id, entry["preview"], max_size=MAX_PREVIEW_BYTES)
        preview_light = None
        if entry.get("previewLight") is not None:
            preview_light = _validate_blob_ref(item_id, entry["previewLight"], max_size=MAX_PREVIEW_BYTES)

        rule_snippet = entry.get("ruleSnippet")
        if rule_snippet is not None:
            if not isinstance(rule_snippet, str) or len(rule_snippet) > 300:
                raise ContractError("invalid_input", t("Community catalog item {id} has invalid ruleSnippet.", id=item_id))

        items.append({
            "id": item_id,
            "module": module_id,
            "category": category,
            "official": official,
            "featured": featured,
            "version": version,
            "license": license_id,
            "minPlatformVersion": min_platform,
            "author": {"name": author_name, "github": author_github},
            "domains": list(domains),
            "tags": list(tags),
            "updatedAt": updated_at,
            "defaultLocale": default_locale,
            "locales": locales,
            "itemCommit": item_commit,
            "detail": detail,
            "readmes": readmes,
            "preview": preview,
            "previewLight": preview_light,
            "ruleSnippet": rule_snippet,
        })

    return {"schemaVersion": 1, "generatedAt": generated_at, "items": items}


def _validate_item_document(index_item: dict[str, Any], raw: Any) -> dict[str, Any]:
    item_id = index_item["id"]
    if not isinstance(raw, dict):
        raise ContractError("invalid_input", t("Community item {id} metadata must be an object.", id=item_id))
    for field_name in ("id", "module", "category", "version"):
        if raw.get(field_name) != index_item[field_name]:
            raise ContractError(
                "invalid_input",
                t("Community item {id} metadata does not match catalog index ({field}).", id=item_id, field=field_name),
            )
    data_reqs = raw.get("dataRequirements")
    if not isinstance(data_reqs, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in data_reqs.items()
    ):
        raise ContractError("invalid_input", t("Community item {id} has invalid dataRequirements.", id=item_id))
    extra_packages = raw.get("extraPackages")
    if not isinstance(extra_packages, list) or any(not isinstance(pkg, str) or not pkg.strip() for pkg in extra_packages):
        raise ContractError("invalid_input", t("Community item {id} has invalid extraPackages.", id=item_id))
    payload = raw.get("payload")
    if not isinstance(payload, dict):
        raise ContractError("invalid_input", t("Community item {id} payload must be an object.", id=item_id))
    files_raw = raw.get("files")
    if not isinstance(files_raw, list):
        raise ContractError("invalid_input", t("Community item {id} files must be a list.", id=item_id))
    files: list[dict[str, Any]] = []
    seen_rel: set[str] = set()
    prefix = f"items/{item_id}/files/"
    declared_total = 0
    for f_entry in files_raw:
        ref = _validate_blob_ref(item_id, f_entry, must_be_files=True, max_size=MAX_ITEM_TEXT_BYTES)
        rel_path = ref["path"][len(prefix):]
        if rel_path in seen_rel:
            raise ContractError("invalid_input", t("Community item {id} lists duplicate file {path}.", id=item_id, path=rel_path))
        seen_rel.add(rel_path)
        declared_total += ref["size"]
        if declared_total > MAX_ITEM_TEXT_BYTES:
            raise ContractError("invalid_input", t("Community item {id} exceeds the 512 KB total text limit.", id=item_id))
        files.append({**ref, "relPath": rel_path})

    methodology = raw.get("methodology")
    if methodology is not None:
        if not isinstance(methodology, dict):
            raise ContractError("invalid_input", t("Community item {id} has invalid methodology.", id=item_id))
        for loc_key, meth in methodology.items():
            if not isinstance(loc_key, str) or not isinstance(meth, dict):
                raise ContractError("invalid_input", t("Community item {id} has invalid methodology.", id=item_id))
            for k in ("universe", "period", "timeframe", "costs", "source"):
                if not isinstance(meth.get(k), str):
                    raise ContractError("invalid_input", t("Community item {id} has invalid methodology field {field}.", id=item_id, field=k))

    params = raw.get("params")
    if params is not None:
        if not isinstance(params, dict):
            raise ContractError("invalid_input", t("Community item {id} has invalid params.", id=item_id))
        for loc_key, plist in params.items():
            if not isinstance(loc_key, str) or not isinstance(plist, list):
                raise ContractError("invalid_input", t("Community item {id} has invalid params.", id=item_id))
            for p_item in plist:
                if not isinstance(p_item, dict) or not all(
                    isinstance(p_item.get(k), str) for k in ("name", "default", "description")
                ):
                    raise ContractError("invalid_input", t("Community item {id} has invalid param entry.", id=item_id))

    return {
        "id": item_id,
        "module": raw["module"],
        "category": raw["category"],
        "version": raw["version"],
        "dataRequirements": dict(data_reqs),
        "extraPackages": [pkg.strip() for pkg in extra_packages],
        "payload": payload,
        "files": files,
        "methodology": methodology,
        "params": params,
    }


def _ordered_locale_keys(mapping: dict[str, Any] | None, locale: str | None, default_locale: str) -> list[str]:
    if not mapping:
        return []
    ordered: list[str] = []

    def _add(key: str | None) -> None:
        if key and key in mapping and key not in ordered:
            ordered.append(key)

    _add(locale)
    if locale and "-" in locale:
        prefix = locale.split("-", 1)[0]
        for key in mapping:
            if key == prefix or key.startswith(prefix + "-"):
                _add(key)
    _add(default_locale)
    _add("en")
    for key in mapping:
        _add(key)
    return ordered


def _pick_locale(mapping: dict[str, Any] | None, locale: str | None, default_locale: str) -> Any:
    if not mapping:
        return None
    candidates = [loc for loc in (locale, default_locale, "en") if loc]
    for cand in candidates:
        if cand in mapping:
            return mapping[cand]
    if locale and "-" in locale:
        prefix = locale.split("-", 1)[0]
        for key, value in mapping.items():
            if key == prefix or key.startswith(prefix + "-"):
                return value
    return next(iter(mapping.values()))


class CommunityService:
    """Fetches, verifies, caches, and dispatches Community Discover items."""

    def __init__(
        self,
        host: Host,
        *,
        cache_dir: Path | None = None,
        feed_override: str | None = None,
        session_factory: Callable[[], aiohttp.ClientSession] | None = None,
        preview_cache_max_bytes: int = PREVIEW_CACHE_MAX_BYTES,
    ):
        self.host = host
        self.cache_dir = cache_dir or (host.config.data_dir / "platform" / "community-cache")
        self.blobs_dir = self.cache_dir / "blobs"
        self.previews_dir = self.cache_dir / "previews"
        self.index_path = self.cache_dir / "index.json"
        self.index_meta_path = self.cache_dir / "index.meta.json"
        self._feed_override = feed_override
        self._session_factory = session_factory
        self._preview_cache_max_bytes = preview_cache_max_bytes
        self._sha_locks: dict[str, asyncio.Lock] = {}
        self._index_lock = asyncio.Lock()
        self._active_previews: dict[Path, int] = {}
        self._index_cache: dict[str, Any] | None = None
        self._index_meta: dict[str, Any] = {}
        self._last_status: str = "offline_empty"
        self._last_stale_reason: str | None = None
        self._pooled_session: aiohttp.ClientSession | None = None
        self._pooled_key: tuple[tuple[str, int] | None, int, int] | None = None
        self._session_generation: int = 0
        self._session_inflight: dict[aiohttp.ClientSession, int] = {}
        self._retired_sessions: set[aiohttp.ClientSession] = set()
        self._closing_tasks: set[asyncio.Task[Any]] = set()

    def _schedule_session_close(self, session: aiohttp.ClientSession | None) -> None:
        if session is None or session.closed:
            if session is not None:
                self._retired_sessions.discard(session)
                self._session_inflight.pop(session, None)
            return
        if self._session_inflight.get(session, 0) > 0:
            self._retired_sessions.add(session)
            return
        self._retired_sessions.discard(session)
        self._session_inflight.pop(session, None)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(session.close())
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    def invalidate_session(self) -> None:
        """Retire the pooled HTTP session (e.g., after proxy changes or OS sleep/wake)."""
        self._session_generation += 1
        old = self._pooled_session
        self._pooled_session = None
        self._pooled_key = None
        self._schedule_session_close(old)

    async def close(self) -> None:
        """Close any active or retiring pooled HTTP sessions cleanly on Host shutdown."""
        self._session_generation += 1
        sessions_to_close: list[aiohttp.ClientSession] = []
        if self._pooled_session is not None:
            sessions_to_close.append(self._pooled_session)
            self._pooled_session = None
            self._pooled_key = None
        sessions_to_close.extend(self._retired_sessions)
        self._retired_sessions.clear()
        self._session_inflight.clear()
        for sess in sessions_to_close:
            if not sess.closed:
                with contextlib.suppress(Exception):
                    await sess.close()
        pending = list(self._closing_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _get_pooled_session(self, loopback: tuple[str, int] | None) -> aiohttp.ClientSession:
        loop_id = id(asyncio.get_running_loop())
        key = (loopback, self._session_generation, loop_id)
        if self._pooled_session is not None and not self._pooled_session.closed and self._pooled_key == key:
            return self._pooled_session
        old = self._pooled_session
        self._pooled_session = build_allowed_session(
            allowed_hosts=self._allowed_hosts(loopback),
            is_loopback=loopback is not None,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            read_timeout=READ_TIMEOUT_SECONDS,
            total_timeout=TOTAL_TIMEOUT_SECONDS,
        )
        self._pooled_key = key
        self._schedule_session_close(old)
        return self._pooled_session

    async def _fetch_remote_bytes(self, url: str, *, headers: dict[str, str] | None = None, max_bytes: int) -> Any:
        _base, loopback = self._feed()
        allowed_hosts = self._allowed_hosts(loopback)
        if self._session_factory is not None:
            return await fetch_allowed_bytes(
                url,
                allowed_hosts=allowed_hosts,
                allowed_loopback_origin=loopback,
                headers=headers,
                default_headers=COMMUNITY_HEADERS,
                max_bytes=max_bytes,
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                read_timeout=READ_TIMEOUT_SECONDS,
                total_timeout=TOTAL_TIMEOUT_SECONDS,
                source_name="Community",
                too_large_code="invalid_input",
                session_factory=self._session_factory,
            )
        for attempt in range(2):
            session = self._get_pooled_session(loopback)
            self._session_inflight[session] = self._session_inflight.get(session, 0) + 1
            try:
                return await fetch_allowed_bytes(
                    url,
                    allowed_hosts=allowed_hosts,
                    allowed_loopback_origin=loopback,
                    headers=headers,
                    default_headers=COMMUNITY_HEADERS,
                    max_bytes=max_bytes,
                    connect_timeout=CONNECT_TIMEOUT_SECONDS,
                    read_timeout=READ_TIMEOUT_SECONDS,
                    total_timeout=TOTAL_TIMEOUT_SECONDS,
                    source_name="Community",
                    too_large_code="invalid_input",
                    session=session,
                )
            except ContractError as exc:
                cause = exc.__cause__
                is_stale_conn = isinstance(cause, aiohttp.ServerDisconnectedError) or (
                    type(cause).__name__ == "NetworkRouteChanged"
                )
                if attempt == 0 and exc.code == "unavailable" and is_stale_conn:
                    if self._pooled_session is session:
                        self.invalidate_session()
                    continue
                raise
            finally:
                remaining = self._session_inflight.get(session, 1) - 1
                if remaining <= 0:
                    self._session_inflight.pop(session, None)
                    if session in self._retired_sessions:
                        self._schedule_session_close(session)
                else:
                    self._session_inflight[session] = remaining

    def _lock_for_sha(self, sha: str) -> asyncio.Lock:
        lock = self._sha_locks.get(sha)
        if lock is None:
            lock = asyncio.Lock()
            self._sha_locks[sha] = lock
        return lock

    def _feed(self) -> tuple[str, tuple[str, int] | None]:
        return _resolve_feed_base(self._feed_override)

    def _allowed_hosts(self, loopback_origin: tuple[str, int] | None) -> frozenset[str]:
        return frozenset() if loopback_origin is not None else COMMUNITY_GITHUB_HOSTS

    # ── category discovery (zero hardcoded module names) ─────────────────────

    def discover_categories(self) -> list[dict[str, Any]]:
        """Enumerate all ``platform.community_content`` descriptors from ALL installed modules (enabled or not).

        Rejects any descriptor whose ``importAction`` or ``checkConflictAction`` does not begin with ``<moduleId>.``.
        """
        categories: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for mod in self.host.catalog.modules.values():
            entries = mod.manifest.get("provides", {}).get("platform.community_content") or []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                desc = entry.get("descriptor")
                if not isinstance(desc, dict):
                    continue
                category = desc.get("category")
                label = desc.get("label")
                scope = desc.get("scope")
                import_action = desc.get("importAction")
                check_action = desc.get("checkConflictAction")
                has_image = desc.get("hasImage", True)
                if (
                    not isinstance(category, str)
                    or not category.strip()
                    or not isinstance(label, str)
                    or not label.strip()
                    or scope not in ("global", "workspace")
                    or not isinstance(import_action, str)
                    or not isinstance(has_image, bool)
                ):
                    log.warning("Ignoring malformed platform.community_content entry from %s", mod.id)
                    continue
                prefix = f"{mod.id}."
                if not import_action.startswith(prefix):
                    log.warning(
                        "Refusing cross-module community importAction %r declared by %s",
                        import_action,
                        mod.id,
                    )
                    continue
                if check_action is not None:
                    if not isinstance(check_action, str) or not check_action.startswith(prefix):
                        log.warning(
                            "Refusing cross-module community checkConflictAction %r declared by %s",
                            check_action,
                            mod.id,
                        )
                        continue
                key = (mod.id, category)
                if key in seen:
                    continue
                seen.add(key)
                order = desc.get("order")
                categories.append({
                    "category": category,
                    "module": mod.id,
                    "label": label,
                    "scope": scope,
                    "hasImage": has_image,
                    "importAction": import_action,
                    "checkConflictAction": check_action,
                    "primaryLabel": desc.get("primaryLabel") if isinstance(desc.get("primaryLabel"), str) else None,
                    "openInWorkspaceLabel": desc.get("openInWorkspaceLabel") if isinstance(desc.get("openInWorkspaceLabel"), str) else None,
                    "order": order if isinstance(order, int) and not isinstance(order, bool) else 100,
                })
        categories.sort(key=lambda c: (c["order"], c["module"], c["category"]))
        return categories

    def _category_for(self, module_id: str, category: str) -> dict[str, Any]:
        """Look up a validated category descriptor; enforces strict ``<moduleId>.`` action prefix ownership."""
        mod = self.host.catalog.modules.get(module_id)
        if mod is None:
            raise ContractError("not_found", t("Module {module} is not installed.", module=module_id))
        entries = mod.manifest.get("provides", {}).get("platform.community_content") or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            desc = entry.get("descriptor")
            if not isinstance(desc, dict) or desc.get("category") != category:
                continue
            import_action = desc.get("importAction")
            check_action = desc.get("checkConflictAction")
            prefix = f"{module_id}."
            if not isinstance(import_action, str) or not import_action.startswith(prefix):
                raise ContractError(
                    "permission_denied",
                    t("Module {module} declared an unauthorized community import action.", module=module_id),
                )
            if check_action is not None and (not isinstance(check_action, str) or not check_action.startswith(prefix)):
                raise ContractError(
                    "permission_denied",
                    t("Module {module} declared an unauthorized community conflict action.", module=module_id),
                )
            scope = desc.get("scope")
            if scope not in ("global", "workspace"):
                raise ContractError("invalid_input", t("Invalid community content scope."))
            return {
                "category": category,
                "module": module_id,
                "label": str(desc.get("label") or category),
                "scope": scope,
                "hasImage": bool(desc.get("hasImage", True)),
                "importAction": import_action,
                "checkConflictAction": check_action,
            }
        raise ContractError("not_found", t("Category {category} is not registered by module {module}.", category=category, module=module_id))

    # ── index cache & fetch ──────────────────────────────────────────────────

    def _load_cached_index_sync(self) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        if not self.index_path.is_file():
            return None, {}
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8"))
            parsed = _validate_index(raw)
        except (OSError, ValueError, ContractError) as exc:
            log.warning("Ignoring corrupt cached community index: %s", exc)
            return None, {}
        meta: dict[str, Any] = {}
        if self.index_meta_path.is_file():
            with contextlib.suppress(OSError, ValueError):
                loaded_meta = json.loads(self.index_meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded_meta, dict):
                    meta = loaded_meta
        return parsed, meta

    def _save_cached_index_sync(self, raw_bytes: bytes, meta: dict[str, Any]) -> None:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        write_atomic(self.index_path, raw_bytes)
        write_json_atomic(self.index_meta_path, meta)

    async def _ensure_index_loaded(self) -> dict[str, Any] | None:
        if self._index_cache is not None:
            return self._index_cache
        parsed, meta = await asyncio.to_thread(self._load_cached_index_sync)
        if parsed is not None:
            self._index_cache = parsed
            self._index_meta = meta
        return self._index_cache

    def _read_verified_blob_sync(self, sha: str, expected_size: int | None = None) -> bytes | None:
        path = self.blobs_dir / sha
        if not path.is_file():
            return None
        try:
            data = path.read_bytes()
        except OSError:
            return None
        if hashlib.sha256(data).hexdigest() != sha:
            return None
        if expected_size is not None and len(data) != expected_size:
            return None
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return data

    def _is_detail_cached_sync(self, index_item: dict[str, Any]) -> bool:
        detail_ref = index_item["detail"]
        detail_bytes = self._read_verified_blob_sync(detail_ref["sha256"], detail_ref["size"])
        if detail_bytes is None:
            return False
        try:
            doc = _validate_item_document(index_item, json.loads(detail_bytes.decode("utf-8")))
        except (ValueError, ContractError):
            return False
        for file_ref in doc["files"]:
            if self._read_verified_blob_sync(file_ref["sha256"], file_ref["size"]) is None:
                return False
        return True

    async def _get_text_blob(
        self,
        item_commit: str,
        blob_ref: dict[str, Any],
        *,
        allow_network: bool = True,
        force_refresh: bool = False,
    ) -> bytes | None:
        """Fetch or read a UTF-8 text blob verified by ``sha256`` and ``size``, using per-sha256 locking + atomic write."""
        sha = blob_ref["sha256"]
        expected_size = blob_ref["size"]
        if not force_refresh:
            cached = await asyncio.to_thread(self._read_verified_blob_sync, sha, expected_size)
            if cached is not None:
                return cached
        if not allow_network:
            return None
        lock = self._lock_for_sha(sha)
        async with lock:
            if not force_refresh:
                cached = await asyncio.to_thread(self._read_verified_blob_sync, sha, expected_size)
                if cached is not None:
                    return cached
            base, _ = self._feed()
            url = f"{base}/{item_commit}/{blob_ref['path']}"
            ans = await self._fetch_remote_bytes(url, max_bytes=MAX_ITEM_TEXT_BYTES)
            if ans.status != 200:
                raise ContractError(
                    "unavailable",
                    t("Community server returned HTTP {status}.", status=ans.status),
                )
            data = ans.body
            if len(data) != expected_size or len(data) > MAX_ITEM_TEXT_BYTES:
                raise ContractError("invalid_input", t("Downloaded community file size does not match catalog metadata."))
            if hashlib.sha256(data).hexdigest() != sha:
                raise ContractError("invalid_input", t("Downloaded community file checksum does not match catalog metadata."))
            try:
                data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ContractError("invalid_input", t("Community file must be valid UTF-8 text.")) from exc

            def _write() -> None:
                self.blobs_dir.mkdir(parents=True, exist_ok=True)
                write_atomic(self.blobs_dir / sha, data)

            await asyncio.to_thread(_write)
            return data

    # ── public platform actions ──────────────────────────────────────────────

    async def catalog(self, *, refresh: bool = False) -> dict[str, Any]:
        platform_ver = current_version()
        categories = self.discover_categories()
        base, _ = self._feed()

        status = "online"
        stale_reason: str | None = None

        async with self._index_lock:
            cached_index, cached_meta = await asyncio.to_thread(self._load_cached_index_sync)
            if cached_index is not None and self._index_cache is None:
                self._index_cache = cached_index
                self._index_meta = cached_meta

            # Fetch from network when requested, on cold start, on feed switch, or while recovering from offline.
            need_fetch = (
                refresh
                or self._index_cache is None
                or self._index_meta.get("feedBase") != base
                or self._last_status != "online"
            )
            if need_fetch:
                etag = self._index_meta.get("etag") if self._index_meta.get("feedBase") == base else None
                headers = {"If-None-Match": etag} if etag else {}
                try:
                    ans = await self._fetch_remote_bytes(
                        f"{base}/catalog/index.json",
                        headers=headers,
                        max_bytes=MAX_INDEX_BYTES,
                    )
                    if ans.status == 304 and self._index_cache is not None:
                        fetched_at = _now_iso()
                        new_meta = {**self._index_meta, "fetchedAt": fetched_at, "feedBase": base}
                        self._index_meta = new_meta
                        await asyncio.to_thread(write_json_atomic, self.index_meta_path, new_meta)
                        status = "online"
                    elif ans.status == 200:
                        try:
                            raw_obj = json.loads(ans.body.decode("utf-8"))
                            parsed = _validate_index(raw_obj)
                        except (UnicodeDecodeError, ValueError, ContractError) as exc:
                            stale_reason = str(exc)
                            if self._index_cache is not None and self._index_meta.get("feedBase") == base:
                                status = "cached"
                            else:
                                status = "offline_empty"
                        else:
                            fetched_at = _now_iso()
                            new_meta = {
                                "etag": ans.headers.get("etag"),
                                "fetchedAt": fetched_at,
                                "feedBase": base,
                            }
                            await asyncio.to_thread(self._save_cached_index_sync, ans.body, new_meta)
                            self._index_cache = parsed
                            self._index_meta = new_meta
                            status = "online"
                    else:
                        stale_reason = t("Community catalog returned HTTP {status}.", status=ans.status)
                        if self._index_cache is not None and self._index_meta.get("feedBase") == base:
                            status = "cached"
                        else:
                            status = "offline_empty"
                except ContractError as exc:
                    stale_reason = exc.message
                    if self._index_cache is not None and self._index_meta.get("feedBase") == base:
                        status = "cached"
                    else:
                        status = "offline_empty"
            else:
                status = self._last_status
                stale_reason = self._last_stale_reason
            self._last_status = status
            self._last_stale_reason = stale_reason

        active_index = self._index_cache if status != "offline_empty" else None
        if active_index is None:
            return {
                "status": "offline_empty",
                "platformVersion": platform_ver,
                "fetchedAt": None,
                "staleReason": stale_reason,
                "categories": categories,
                "items": [],
            }

        items_out: list[dict[str, Any]] = []
        for entry in active_index["items"]:
            detail_cached = await asyncio.to_thread(self._is_detail_cached_sync, entry)
            preview_ref = entry.get("preview")
            preview_light_ref = entry.get("previewLight")
            items_out.append({
                "id": entry["id"],
                "module": entry["module"],
                "category": entry["category"],
                "official": entry["official"],
                "featured": entry["featured"],
                "version": entry["version"],
                "license": entry["license"],
                "minPlatformVersion": entry["minPlatformVersion"],
                "author": entry["author"],
                "domains": entry["domains"],
                "tags": entry["tags"],
                "updatedAt": entry["updatedAt"],
                "defaultLocale": entry["defaultLocale"],
                "locales": entry["locales"],
                "itemCommit": entry["itemCommit"],
                "ruleSnippet": entry["ruleSnippet"],
                "compatible": platform_version_satisfies(entry["minPlatformVersion"], platform_ver),
                "previewUrl": f"/api/platform/community/preview/{entry['id']}/dark?v={preview_ref['sha256'][:12]}" if preview_ref else None,
                "previewLightUrl": f"/api/platform/community/preview/{entry['id']}/light?v={preview_light_ref['sha256'][:12]}" if preview_light_ref else None,
                "detailCached": detail_cached,
            })

        return {
            "status": status,
            "platformVersion": platform_ver,
            "fetchedAt": self._index_meta.get("fetchedAt"),
            "staleReason": stale_reason,
            "categories": categories,
            "items": items_out,
        }

    async def _find_index_item(self, item_id: str) -> dict[str, Any]:
        index = await self._ensure_index_loaded()
        if index is None:
            await self.catalog(refresh=False)
            index = self._index_cache
        if index is None:
            raise ContractError("not_found", t("Community item {id} was not found.", id=item_id))
        for entry in index["items"]:
            if entry["id"] == item_id:
                return entry
        raise ContractError("not_found", t("Community item {id} was not found.", id=item_id))

    async def _load_verified_item_bundle(
        self,
        index_item: dict[str, Any],
        *,
        locale: str | None = None,
        refresh: bool = False,
        include_readme: bool = True,
        allow_network: bool = True,
    ) -> tuple[dict[str, Any], str, list[dict[str, Any]]]:
        """Load and verify ``item.json``, optional ``README.md``, and all ``files[]`` under 512 KB total text."""
        commit = index_item["itemCommit"]
        force_refresh = refresh and allow_network
        readme_ref = (
            _pick_locale(index_item["readmes"], locale, index_item["defaultLocale"])
            if include_readme and allow_network
            else None
        )

        # Fetch item.json and README concurrently when online (cuts cold-load round trips).
        if readme_ref is not None:
            detail_res, readme_res = await asyncio.gather(
                self._get_text_blob(
                    commit,
                    index_item["detail"],
                    allow_network=allow_network,
                    force_refresh=force_refresh,
                ),
                self._get_text_blob(
                    commit,
                    readme_ref,
                    allow_network=True,
                    force_refresh=refresh,
                ),
                return_exceptions=True,
            )
            if isinstance(detail_res, BaseException):
                raise detail_res
            detail_bytes = detail_res
            if isinstance(readme_res, BaseException):
                raise readme_res
            prefetched_readme: bytes | None = readme_res
        else:
            detail_bytes = await self._get_text_blob(
                commit,
                index_item["detail"],
                allow_network=allow_network,
                force_refresh=force_refresh,
            )
            prefetched_readme = None

        if detail_bytes is None:
            raise ContractError("unavailable", t("Community item details are not cached locally."))
        try:
            detail_raw = json.loads(detail_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ContractError("invalid_input", t("Community item metadata is not valid JSON.")) from exc
        item_doc = _validate_item_document(index_item, detail_raw)

        total_bytes = len(detail_bytes)
        readme_text = ""
        if include_readme:
            if allow_network:
                if prefetched_readme is not None:
                    total_bytes += len(prefetched_readme)
                    if total_bytes > MAX_ITEM_TEXT_BYTES:
                        raise ContractError("invalid_input", t("Community item exceeds the 512 KB total text limit."))
                    readme_text = prefetched_readme.decode("utf-8")
            else:
                for loc_key in _ordered_locale_keys(index_item["readmes"], locale, index_item["defaultLocale"]):
                    loc_ref = index_item["readmes"][loc_key]
                    readme_bytes = await self._get_text_blob(
                        commit,
                        loc_ref,
                        allow_network=False,
                        force_refresh=False,
                    )
                    if readme_bytes is not None:
                        total_bytes += len(readme_bytes)
                        if total_bytes > MAX_ITEM_TEXT_BYTES:
                            raise ContractError("invalid_input", t("Community item exceeds the 512 KB total text limit."))
                        readme_text = readme_bytes.decode("utf-8")
                        break

        # Fetch all source files in parallel while preserving declared order and 512 KB cap.
        file_refs = item_doc["files"]
        raw_files: list[bytes | None] = (
            list(
                await asyncio.gather(
                    *(
                        self._get_text_blob(
                            commit,
                            file_ref,
                            allow_network=allow_network,
                            force_refresh=force_refresh,
                        )
                        for file_ref in file_refs
                    )
                )
            )
            if file_refs
            else []
        )
        files_out: list[dict[str, Any]] = []
        for file_ref, raw_bytes in zip(file_refs, raw_files, strict=True):
            if raw_bytes is None:
                raise ContractError("unavailable", t("Community item details are not cached locally."))
            total_bytes += len(raw_bytes)
            if total_bytes > MAX_ITEM_TEXT_BYTES:
                raise ContractError("invalid_input", t("Community item exceeds the 512 KB total text limit."))
            files_out.append({
                "path": file_ref["relPath"],
                "content": raw_bytes.decode("utf-8"),
                "size": len(raw_bytes),
            })

        return item_doc, readme_text, files_out

    async def detail(self, item_id: str, *, locale: str | None = None, refresh: bool = False) -> dict[str, Any]:
        index_item = await self._find_index_item(item_id)
        effective_locale = locale or self.host.language()
        try:
            item_doc, readme_text, files_out = await self._load_verified_item_bundle(
                index_item,
                locale=effective_locale,
                refresh=refresh,
                include_readme=True,
                allow_network=True,
            )
        except ContractError as exc:
            if exc.code == "unavailable":
                # Offline or refresh failure: fall back to cached-only blobs (allow_network=False)
                # whenever item.json and all files[] are verified locally, reading any cached README locale.
                if await asyncio.to_thread(self._is_detail_cached_sync, index_item):
                    try:
                        item_doc, readme_text, files_out = await self._load_verified_item_bundle(
                            index_item,
                            locale=effective_locale,
                            refresh=False,
                            include_readme=True,
                            allow_network=False,
                        )
                    except ContractError as fallback_exc:
                        if fallback_exc.code != "unavailable":
                            raise
                    else:
                        return self._format_detail(
                            index_item,
                            item_doc,
                            readme_text,
                            files_out,
                            locale=effective_locale,
                            stale_reason=exc.message,
                        )
                return {
                    "itemId": index_item["id"],
                    "itemCommit": index_item["itemCommit"],
                    "cached": False,
                    "staleReason": exc.message,
                    "dataRequirements": "",
                    "extraPackages": [],
                    "methodology": None,
                    "params": None,
                    "readmeMarkdown": "",
                    "files": [],
                }
            raise
        return self._format_detail(
            index_item,
            item_doc,
            readme_text,
            files_out,
            locale=effective_locale,
            stale_reason=None,
        )

    def _format_detail(
        self,
        index_item: dict[str, Any],
        item_doc: dict[str, Any],
        readme_text: str,
        files_out: list[dict[str, Any]],
        *,
        locale: str | None,
        stale_reason: str | None,
    ) -> dict[str, Any]:
        effective_locale = locale or self.host.language()
        default_loc = index_item["defaultLocale"]
        data_req = _pick_locale(item_doc["dataRequirements"], effective_locale, default_loc) or ""
        methodology = _pick_locale(item_doc.get("methodology"), effective_locale, default_loc)
        params = _pick_locale(item_doc.get("params"), effective_locale, default_loc)
        return {
            "itemId": index_item["id"],
            "itemCommit": index_item["itemCommit"],
            "cached": True,
            "staleReason": stale_reason,
            "dataRequirements": data_req,
            "extraPackages": item_doc["extraPackages"],
            "methodology": methodology,
            "params": params,
            "readmeMarkdown": readme_text,
            "files": files_out,
        }

    def _require_module_ready(self, module_id: str) -> None:
        mod = self.host.catalog.modules.get(module_id)
        if mod is None:
            raise ContractError("unavailable", t("Module {module} is not installed.", module=module_id))
        if not mod.enabled:
            raise ContractError("unavailable", t("Module {module} is disabled.", module=module_id))
        proc = self.host.supervisor.processes.get(module_id)
        if proc is None or proc.state != "ready":
            raise ContractError("unavailable", t("Module {module} is not running.", module=module_id))

    def _localized_title(self, index_item: dict[str, Any]) -> str:
        loc_entry = _pick_locale(index_item["locales"], self.host.language(), index_item["defaultLocale"])
        return str(loc_entry["title"]) if isinstance(loc_entry, dict) else index_item["id"]

    async def check_conflict(self, item_id: str, caller: dict[str, Any]) -> dict[str, Any]:
        index_item = await self._find_index_item(item_id)
        cat = self._category_for(index_item["module"], index_item["category"])
        check_action = cat.get("checkConflictAction")
        if not check_action:
            return {"hasConflict": False, "existingName": None, "hasUnsavedEdits": False, "message": None}
        self._require_module_ready(index_item["module"])
        item_doc, _readme, files_out = await self._load_verified_item_bundle(
            index_item,
            refresh=False,
            include_readme=False,
        )
        rpc_payload = {
            "itemId": index_item["id"],
            "category": index_item["category"],
            "title": self._localized_title(index_item),
            "payload": item_doc["payload"],
            "files": {f["path"]: f["content"] for f in files_out},
        }
        return await self.host.internal.call(caller, check_action, rpc_payload)

    async def import_item(
        self,
        item_id: str,
        caller: dict[str, Any],
        *,
        workspace_id: str | None = None,
        conflict_resolution: str = "ask",
        open_in_workspace: bool = False,
    ) -> dict[str, Any]:
        index_item = await self._find_index_item(item_id)
        platform_ver = current_version()
        if not platform_version_satisfies(index_item["minPlatformVersion"], platform_ver):
            raise ContractError(
                "unsupported",
                t(
                    "This item requires TALYX {required} or newer (current version is {current}).",
                    required=index_item["minPlatformVersion"],
                    current=platform_ver,
                ),
            )
        cat = self._category_for(index_item["module"], index_item["category"])
        self._require_module_ready(index_item["module"])

        target_ws = workspace_id
        if cat["scope"] == "workspace":
            if not target_ws:
                raise ContractError("invalid_input", t("Importing this item requires an open workspace."))
            if not self.host.workspaces.is_open(target_ws):
                raise ContractError("target_gone", t("Workspace {claimed} is not open", claimed=target_ws))

        item_doc, _readme, files_out = await self._load_verified_item_bundle(
            index_item,
            refresh=False,
            include_readme=False,
        )
        rpc_caller = {**caller, "workspaceId": target_ws} if cat["scope"] == "workspace" else {
            **caller,
            "workspaceId": target_ws if target_ws else caller.get("workspaceId"),
        }
        rpc_payload = {
            "itemId": index_item["id"],
            "category": index_item["category"],
            "title": self._localized_title(index_item),
            "payload": item_doc["payload"],
            "files": {f["path"]: f["content"] for f in files_out},
            "extraPackages": item_doc["extraPackages"],
            "conflictResolution": conflict_resolution,
            "openInWorkspace": open_in_workspace,
        }
        return await self.host.internal.call(rpc_caller, cat["importAction"], rpc_payload)

    # ── preview image proxy & 150 MiB LRU cache ──────────────────────────────

    def _find_cached_preview_sync(self, sha: str) -> tuple[Path, str] | None:
        for ext, media in ((".webp", "image/webp"), (".png", "image/png"), (".jpg", "image/jpeg")):
            candidate = self.previews_dir / f"{sha}{ext}"
            if candidate.is_file():
                try:
                    data = candidate.read_bytes()
                except OSError:
                    continue
                if hashlib.sha256(data).hexdigest() == sha and _detect_bitmap_format(data) is not None:
                    with contextlib.suppress(OSError):
                        os.utime(candidate, None)
                    return candidate, media
        return None

    def _evict_previews_lru_sync(self, *, protect: Path | None = None) -> None:
        if not self.previews_dir.is_dir():
            return
        entries: list[tuple[float, int, Path]] = []
        total = 0
        for item in self.previews_dir.iterdir():
            if not item.is_file() or item.name.startswith("."):
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            total += st.st_size
            entries.append((st.st_mtime, st.st_size, item))
        if total <= self._preview_cache_max_bytes:
            return
        entries.sort(key=lambda row: row[0])
        for _mtime, size, path in entries:
            if total <= self._preview_cache_max_bytes:
                break
            if protect is not None and path == protect:
                continue
            if self._active_previews.get(path, 0) > 0:
                continue
            try:
                path.unlink()
                total -= size
            except PermissionError:
                # Windows file lock while another reader finishes; skip and leave for next sweep.
                continue
            except OSError:
                continue

    def _retain_preview(self, path: Path) -> Callable[[], None]:
        self._active_previews[path] = self._active_previews.get(path, 0) + 1
        released = False

        def release() -> None:
            nonlocal released
            if released:
                return
            released = True
            count = self._active_previews.get(path, 0) - 1
            if count <= 0:
                self._active_previews.pop(path, None)
            else:
                self._active_previews[path] = count

        return release

    async def acquire_preview(
        self,
        item_id: str,
        variant: str,
    ) -> tuple[Path, str, str, Callable[[], None]]:
        """Return ``(cached_path, media_type, sha256, release_handle)`` for ``dark`` or ``light`` preview."""
        if variant not in ("dark", "light"):
            raise ContractError("not_found", t("Unknown preview variant {variant}.", variant=variant))
        index_item = await self._find_index_item(item_id)
        ref = index_item.get("preview") if variant == "dark" else index_item.get("previewLight")
        if ref is None:
            raise ContractError("not_found", t("Community item {id} has no {variant} preview.", id=item_id, variant=variant))

        sha = ref["sha256"]
        expected_size = ref["size"]
        found = await asyncio.to_thread(self._find_cached_preview_sync, sha)
        if found is not None:
            path, media = found
            return path, media, sha, self._retain_preview(path)

        lock = self._lock_for_sha(sha)
        async with lock:
            found = await asyncio.to_thread(self._find_cached_preview_sync, sha)
            if found is not None:
                path, media = found
                return path, media, sha, self._retain_preview(path)
            base, _ = self._feed()
            url = f"{base}/{index_item['itemCommit']}/{ref['path']}"
            ans = await self._fetch_remote_bytes(url, max_bytes=MAX_PREVIEW_BYTES)
            if ans.status != 200:
                raise ContractError(
                    "unavailable",
                    t("Community server returned HTTP {status}.", status=ans.status),
                )
            data = ans.body
            if len(data) != expected_size or len(data) > MAX_PREVIEW_BYTES:
                raise ContractError("invalid_input", t("Downloaded preview image size does not match catalog metadata."))
            if hashlib.sha256(data).hexdigest() != sha:
                raise ContractError("invalid_input", t("Downloaded preview image checksum does not match catalog metadata."))
            detected = _detect_bitmap_format(data)
            if detected is None:
                raise ContractError("invalid_input", t("Preview image must be a valid PNG, JPEG, or WebP bitmap."))
            ext, media = detected
            target = self.previews_dir / f"{sha}{ext}"
            release = self._retain_preview(target)
            try:
                def _write_and_evict() -> None:
                    self.previews_dir.mkdir(parents=True, exist_ok=True)
                    write_atomic(target, data)
                    self._evict_previews_lru_sync(protect=target)

                await asyncio.to_thread(_write_and_evict)
            except BaseException:
                release()
                raise
            return target, media, sha, release
