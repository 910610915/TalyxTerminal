"""Batch 3 Wave 1 tests: Community Discover host service, strict verification, concurrency/LRU cache, preview proxy, and security."""

from __future__ import annotations

import asyncio
import hashlib
import json
import struct
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from aiohttp import web
from talyx_sdk import ContractError

from host.app import Host, HostConfig
from host.community import (
    COMMUNITY_GITHUB_HOSTS,
    MAX_ITEM_TEXT_BYTES,
    CommunityService,
    _resolve_feed_base,
)
from host.module_packages import (
    ALLOWED_GITHUB_HOSTS,
    is_allowed_routable_ip,
    validate_allowed_url,
)
from host.server import create_app
from host.updates import current_version

ROOT = Path(__file__).resolve().parents[2]
COMMIT_A = "a" * 40
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 48
WEBP_BYTES = b"RIFF" + struct.pack("<I", 20) + b"WEBP" + b"VP8 " + b"\x00" * 12
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 48
SVG_BYTES = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _LoopbackFeed:
    """Real loopback HTTP community catalog server for deterministic end-to-end testing."""

    def __init__(self) -> None:
        self.routes: dict[str, tuple[int, bytes, dict[str, str]]] = {}
        self.hits: dict[str, int] = {}
        self.etag: str = '"v1-etag"'
        self.runner: web.AppRunner | None = None
        self.port: int = 0
        self.delay_paths: dict[str, float] = {}

    def put_bytes(self, path: str, data: bytes, *, status: int = 200, headers: dict[str, str] | None = None) -> dict[str, Any]:
        clean = path.lstrip("/")
        self.routes[clean] = (status, data, headers or {})
        return {"path": clean, "sha256": _sha(data), "size": len(data)}

    def put_item(
        self,
        *,
        item_id: str,
        module: str,
        category: str,
        min_platform: str = "0.1.0",
        commit: str = COMMIT_A,
        files: dict[str, bytes] | None = None,
        payload: dict[str, Any] | None = None,
        extra_packages: list[str] | None = None,
        readme_en: bytes = b"# Hello\n\nDemo item.\n",
        extra_readmes: dict[str, bytes] | None = None,
        preview_dark: bytes | None = WEBP_BYTES,
        preview_light: bytes | None = PNG_BYTES,
        tamper_file_sha: str | None = None,
        tamper_preview_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        files = files or {"main.py": b"x = 1\n"}
        file_refs = []
        for rel, content in files.items():
            full_path = f"items/{item_id}/files/{rel}"
            ref = self.put_bytes(f"{commit}/{full_path}", content)
            ref["path"] = full_path
            if tamper_file_sha and rel == tamper_file_sha:
                ref["sha256"] = "0" * 64
            file_refs.append(ref)

        item_doc = {
            "id": item_id,
            "module": module,
            "category": category,
            "version": "1.0.0",
            "dataRequirements": {"en": "Daily bars", "zh-CN": "日线数据"},
            "extraPackages": extra_packages or [],
            "payload": payload if payload is not None else {"slug": item_id.replace("-", "_")},
            "files": file_refs,
            "methodology": {
                "en": {"universe": "US", "period": "2020-2025", "timeframe": "1d", "costs": "5 bps", "source": "Yahoo"}
            },
            "params": {
                "en": [{"name": "period", "default": "14", "description": "Lookback length"}]
            },
        }
        detail_bytes = json.dumps(item_doc, ensure_ascii=False).encode("utf-8")
        detail_rel = f"items/{item_id}/item.json"
        detail_ref = self.put_bytes(f"{commit}/{detail_rel}", detail_bytes)
        detail_ref["path"] = detail_rel

        readme_rel = f"items/{item_id}/README.en.md"
        readme_ref = self.put_bytes(f"{commit}/{readme_rel}", readme_en)
        readme_ref["path"] = readme_rel
        readmes_map: dict[str, dict[str, Any]] = {"en": readme_ref}
        for loc_key, content in (extra_readmes or {}).items():
            loc_rel = f"items/{item_id}/README.{loc_key}.md"
            loc_ref = self.put_bytes(f"{commit}/{loc_rel}", content)
            loc_ref["path"] = loc_rel
            readmes_map[loc_key] = loc_ref

        preview_ref = None
        if preview_dark is not None:
            p_rel = f"items/{item_id}/preview.webp"
            served = tamper_preview_bytes if tamper_preview_bytes is not None else preview_dark
            self.put_bytes(f"{commit}/{p_rel}", served)
            preview_ref = {"path": p_rel, "sha256": _sha(preview_dark), "size": len(preview_dark)}

        preview_light_ref = None
        if preview_light is not None:
            pl_rel = f"items/{item_id}/preview-light.png"
            self.put_bytes(f"{commit}/{pl_rel}", preview_light)
            preview_light_ref = {"path": pl_rel, "sha256": _sha(preview_light), "size": len(preview_light)}

        return {
            "id": item_id,
            "module": module,
            "category": category,
            "official": True,
            "featured": 1,
            "version": "1.0.0",
            "license": "MIT",
            "minPlatformVersion": min_platform,
            "author": {"name": "TALYX", "github": "TalyxTerminal"},
            "domains": ["universal"],
            "tags": ["trend"],
            "updatedAt": "2026-04-01",
            "defaultLocale": "en",
            "locales": {"en": {"title": f"Item {item_id}", "summary": "Summary"}},
            "itemCommit": commit,
            "detail": detail_ref,
            "readmes": readmes_map,
            **({"preview": preview_ref} if preview_ref else {}),
            **({"previewLight": preview_light_ref} if preview_light_ref else {}),
        }

    def set_index(self, items: list[dict[str, Any]], *, schema_version: int = 1, etag: str = '"v1-etag"') -> None:
        self.etag = etag
        doc = {"schemaVersion": schema_version, "generatedAt": "2026-04-01T00:00:00Z", "items": items}
        self.routes["catalog/index.json"] = (200, json.dumps(doc).encode("utf-8"), {"ETag": etag})

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def _handle(self, request: web.Request) -> web.Response:
        rel = request.match_info["tail"]
        self.hits[rel] = self.hits.get(rel, 0) + 1
        delay = self.delay_paths.get(rel)
        if delay:
            await asyncio.sleep(delay)
        if rel not in self.routes:
            return web.Response(status=404, text="not found")
        status, body, headers = self.routes[rel]
        if rel == "catalog/index.json" and headers.get("ETag") and request.headers.get("If-None-Match") == headers["ETag"]:
            return web.Response(status=304, headers=headers)
        return web.Response(status=status, body=body, headers=headers)

    async def start(self) -> None:
        app = web.Application()
        app.router.add_get("/{tail:.*}", self._handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets
        self.port = sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None


@asynccontextmanager
async def _running_feed():
    feed = _LoopbackFeed()
    await feed.start()
    try:
        yield feed
    finally:
        await feed.stop()


def _make_host(tmp_path: Path) -> Host:
    data = tmp_path / "data"
    user = tmp_path / "user"
    data.mkdir(parents=True, exist_ok=True)
    user.mkdir(parents=True, exist_ok=True)
    host = Host(HostConfig(data_dir=data, user_dir=user, only=set(), signal_port=-1))
    host.catalog.discover()
    return host


def test_allowlist_isolation_and_feed_env_validation() -> None:
    # Global ALLOWED_GITHUB_HOSTS MUST NOT include raw.githubusercontent.com
    assert "raw.githubusercontent.com" not in ALLOWED_GITHUB_HOSTS
    assert COMMUNITY_GITHUB_HOSTS == frozenset({"raw.githubusercontent.com"})

    # Production default
    base, loopback = _resolve_feed_base("")
    assert base == "https://raw.githubusercontent.com/TalyxTerminal/tt-community"
    assert loopback is None

    # Allowed loopback dev overrides
    base, loopback = _resolve_feed_base("http://127.0.0.1:8787/")
    assert base == "http://127.0.0.1:8787"
    assert loopback == ("127.0.0.1", 8787)
    base, loopback = _resolve_feed_base("http://localhost:9000")
    assert base == "http://localhost:9000"
    assert loopback == ("localhost", 9000)

    # Disallowed TALYX_COMMUNITY_FEED URLs (including malformed / out-of-range ports)
    for bad in (
        "https://evil.example.com/feed",
        "http://example.com:8080",
        "http://192.168.1.5:8080",
        "http://127.0.0.1",
        "http://127.0.0.1:abc",
        "http://127.0.0.1:99999",
        "http://localhost:0",
        "http://[::1",
        "https://127.0.0.1:8080",
        "http://user:pass@127.0.0.1:8080",
        "http://127.0.0.1:8080?x=1",
    ):
        with pytest.raises(ContractError) as exc:
            _resolve_feed_base(bad)
        assert exc.value.code == "invalid_input", bad

    # URL validation enforces exact pinned loopback origin and rejects cross-port/cross-host
    assert validate_allowed_url(
        "http://127.0.0.1:8787/catalog/index.json",
        allowed_hosts=frozenset(),
        allowed_loopback_origin=("127.0.0.1", 8787),
    )
    with pytest.raises(ContractError):
        validate_allowed_url(
            "http://127.0.0.1:9999/catalog/index.json",
            allowed_hosts=frozenset(),
            allowed_loopback_origin=("127.0.0.1", 8787),
        )
    with pytest.raises(ContractError):
        validate_allowed_url(
            "https://github.com/TalyxTerminal/tt-community",
            allowed_hosts=COMMUNITY_GITHUB_HOSTS,
        )

    # TUN fake-IP allowed ONLY for allowlisted host; private/loopback/link-local remain blocked
    assert is_allowed_routable_ip("198.18.0.42", "raw.githubusercontent.com", allowed_hosts=COMMUNITY_GITHUB_HOSTS)
    assert not is_allowed_routable_ip("198.18.0.42", "evil.example.com", allowed_hosts=COMMUNITY_GITHUB_HOSTS)
    for blocked_ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1"):
        assert not is_allowed_routable_ip(blocked_ip, "raw.githubusercontent.com", allowed_hosts=COMMUNITY_GITHUB_HOSTS)


def test_community_actions_are_user_only_and_hidden_from_ai_catalog(tmp_path: Path) -> None:
    host = _make_host(tmp_path)
    try:
        # Check generated contracts for platform, chart, quant, market
        expected_user_only = [
            (ROOT / "host/public/contract.json", ["community.catalog", "community.detail", "community.check_conflict", "community.import"]),
            (ROOT / "modules/chart/public/contract.json", ["check_community_conflict", "import_community"]),
            (ROOT / "modules/quant/public/contract.json", ["import_community"]),
            (ROOT / "modules/market/public/contract.json", ["import_community"]),
        ]
        for contract_path, actions in expected_user_only:
            contract = json.loads(contract_path.read_text(encoding="utf-8"))
            for act in actions:
                assert contract["actions"][act]["callers"] == ["user"], (contract_path, act)

        # AI catalog must never expose any platform.community.* or *.import_community / *.check_community_conflict
        for owner in ("platform", "chart", "quant", "market"):
            tools_page = host.ai.catalog(owner, 0)
            names = {tool["name"] for tool in tools_page["tools"]}
            assert not any("community" in name for name in names), (owner, names)

        # Calling platform.community.* and module community actions as origin="ai" fails with permission_denied
        for cap in (
            "platform.community.catalog",
            "platform.community.detail",
            "platform.community.check_conflict",
            "platform.community.import",
            "chart.check_community_conflict",
            "chart.import_community",
            "quant.import_community",
            "market.import_community",
        ):
            with pytest.raises(ContractError) as exc:
                host.resolve(cap, {"origin": "ai", "module": "agent", "workspaceId": "ws1"}, "call")
            assert exc.value.code == "permission_denied", cap
    finally:
        asyncio.run(host.close())


def test_category_discovery_includes_disabled_modules_and_rejects_cross_module_spoofing(tmp_path: Path) -> None:
    host = _make_host(tmp_path)
    try:
        # Simulate a disabled official/installed module + a malicious module attempting cross-module importAction
        host.catalog.modules["market"].enabled = False
        fake_mod = SimpleNamespace(
            id="evilmod",
            enabled=True,
            manifest={
                "provides": {
                    "platform.community_content": [
                        {
                            "id": "spoof_import",
                            "descriptor": {
                                "category": "spoof",
                                "label": "Spoof",
                                "scope": "global",
                                "hasImage": False,
                                "importAction": "chart.import_community",
                            },
                        },
                        {
                            "id": "spoof_check",
                            "descriptor": {
                                "category": "spoof2",
                                "label": "Spoof2",
                                "scope": "global",
                                "hasImage": False,
                                "importAction": "evilmod.import_ok",
                                "checkConflictAction": "chart.check_community_conflict",
                            },
                        },
                    ]
                }
            },
        )
        host.catalog.modules["evilmod"] = fake_mod  # type: ignore[assignment]

        cats = host.community.discover_categories()
        cat_keys = {(c["module"], c["category"]) for c in cats}
        # Disabled market module's category MUST still appear
        assert ("market", "screener") in cat_keys
        assert ("chart", "indicator") in cat_keys
        assert ("quant", "strategy") in cat_keys
        assert ("quant", "signal") in cat_keys
        assert ("quant", "allocation") in cat_keys
        # Spoofed cross-module actions MUST be rejected
        assert ("evilmod", "spoof") not in cat_keys
        assert ("evilmod", "spoof2") not in cat_keys

        # Direct lookup via _category_for also refuses cross-module actions with permission_denied
        with pytest.raises(ContractError) as exc1:
            host.community._category_for("evilmod", "spoof")
        assert exc1.value.code == "permission_denied"
        with pytest.raises(ContractError) as exc2:
            host.community._category_for("evilmod", "spoof2")
        assert exc2.value.code == "permission_denied"
    finally:
        asyncio.run(host.close())


def test_catalog_etag_offline_cache_version_check_and_detail_offline(tmp_path: Path) -> None:
    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            async with _running_feed() as feed:
                ok_item = feed.put_item(item_id="demo-rsi", module="chart", category="indicator", min_platform="0.1.0")
                future_item = feed.put_item(item_id="future-strat", module="quant", category="strategy", min_platform="99.0.0")
                feed.set_index([ok_item, future_item])
                svc = CommunityService(host, feed_override=feed.base_url)
                host.community = svc

                # 1. Online fetch
                cat1 = await svc.catalog(refresh=False)
                assert cat1["status"] == "online"
                assert cat1["platformVersion"] == current_version()
                by_id = {it["id"]: it for it in cat1["items"]}
                assert by_id["demo-rsi"]["compatible"] is True
                assert by_id["future-strat"]["compatible"] is False
                assert by_id["demo-rsi"]["detailCached"] is False
                assert by_id["demo-rsi"]["previewUrl"].startswith("/api/platform/community/preview/demo-rsi/dark?v=")

                # 2. Refresh hits 304 Not Modified via ETag
                cat2 = await svc.catalog(refresh=True)
                assert cat2["status"] == "online"
                assert feed.hits["catalog/index.json"] == 2

                # 3. Fetch detail for demo-rsi (caches blobs), leave future-strat uncached
                det = await svc.detail("demo-rsi", locale="en")
                assert det["cached"] is True
                assert det["files"][0]["path"] == "main.py"
                assert det["files"][0]["content"] == "x = 1\n"

                # 4. High minPlatformVersion hard-rejected on import
                with pytest.raises(ContractError) as exc:
                    await svc.import_item("future-strat", {"origin": "user", "module": None, "workspaceId": None})
                assert exc.value.code == "unsupported"

            # Feed is now stopped (offline)!
            # 5. Offline catalog with cached index -> status="cached", detailCached=True for demo-rsi
            cat_off = await svc.catalog(refresh=True)
            assert cat_off["status"] == "cached"
            assert cat_off["staleReason"]
            off_by_id = {it["id"]: it for it in cat_off["items"]}
            assert off_by_id["demo-rsi"]["detailCached"] is True
            assert off_by_id["future-strat"]["detailCached"] is False

            # 6. Cached detail remains readable offline
            det_off = await svc.detail("demo-rsi", locale="en")
            assert det_off["cached"] is True
            assert det_off["files"][0]["content"] == "x = 1\n"

            # 7. Uncached detail returns cached=False offline
            det_miss = await svc.detail("future-strat", locale="en")
            assert det_miss["cached"] is False
            assert det_miss["staleReason"]

            # 8. Cold cache offline -> offline_empty while preserving registered categories
            cold_svc = CommunityService(host, cache_dir=tmp_path / "cold-cache", feed_override=feed.base_url)
            try:
                cat_empty = await cold_svc.catalog(refresh=True)
                assert cat_empty["status"] == "offline_empty"
                assert cat_empty["items"] == []
                assert len(cat_empty["categories"]) >= 5
            finally:
                await cold_svc.close()
        finally:
            await host.close()

    asyncio.run(scenario())


def test_security_rejections_leave_no_partial_cache_files(tmp_path: Path) -> None:
    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            async with _running_feed() as feed:
                bad_hash = feed.put_item(item_id="bad-hash", module="chart", category="indicator", tamper_file_sha="main.py")
                bad_utf8 = feed.put_item(item_id="bad-utf8", module="chart", category="indicator", files={"main.py": b"\xff\xfe\x00\x80"})
                huge_item = feed.put_item(
                    item_id="too-big",
                    module="chart",
                    category="indicator",
                    files={"a.py": b"a" * (MAX_ITEM_TEXT_BYTES // 2 + 100), "b.py": b"b" * (MAX_ITEM_TEXT_BYTES // 2 + 100)},
                )
                svg_preview = feed.put_item(
                    item_id="svg-fake",
                    module="chart",
                    category="indicator",
                    preview_dark=SVG_BYTES,
                )
                feed.set_index([bad_hash, bad_utf8, huge_item, svg_preview])
                svc = CommunityService(host, feed_override=feed.base_url)
                host.community = svc
                await svc.catalog()

                for item_id in ("bad-hash", "bad-utf8", "too-big"):
                    with pytest.raises(ContractError) as exc:
                        await svc.detail(item_id)
                    assert exc.value.code == "invalid_input", item_id

                # SVG preview must be rejected with zero file written into previews/
                with pytest.raises(ContractError) as exc:
                    await svc.acquire_preview("svg-fake", "dark")
                assert exc.value.code == "invalid_input"
                assert not list(svc.previews_dir.glob("*")) if svc.previews_dir.exists() else True

                # Bad schemaVersion / bad itemCommit / bad path in index rejected without poisoning cache
                feed.set_index([bad_hash], schema_version=99, etag='"bad-ver"')
                cat_bad = await svc.catalog(refresh=True)
                assert cat_bad["status"] == "cached"
                assert cat_bad["staleReason"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_concurrent_same_sha_download_preview_route_and_lru_eviction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            async with _running_feed() as feed:
                img1 = b"\x89PNG\r\n\x1a\n" + b"1" * 600
                img2 = b"\x89PNG\r\n\x1a\n" + b"2" * 600
                img3 = b"\x89PNG\r\n\x1a\n" + b"3" * 600
                item1 = feed.put_item(item_id="p-one", module="chart", category="indicator", preview_dark=img1, preview_light=None)
                item2 = feed.put_item(item_id="p-two", module="chart", category="indicator", preview_dark=img2, preview_light=None)
                item3 = feed.put_item(item_id="p-three", module="chart", category="indicator", preview_dark=img3, preview_light=None)
                feed.set_index([item1, item2, item3])
                # Add a small delay to expose any concurrent race without per-sha256 locking
                feed.delay_paths[f"{COMMIT_A}/items/p-one/preview.webp"] = 0.05

                host.community = CommunityService(host, feed_override=feed.base_url, preview_cache_max_bytes=1300)
                await host.community.catalog()

                # 12 concurrent fetches for same sha256 hit upstream only ONCE
                results = await asyncio.gather(*(host.community.acquire_preview("p-one", "dark") for _ in range(12)))
                assert feed.hits[f"{COMMIT_A}/items/p-one/preview.webp"] == 1
                first_path, first_media, first_sha, first_release = results[0]
                assert first_media == "image/png"
                assert first_sha == _sha(img1)
                assert first_path.read_bytes() == img1
                # Release 11 of 12 handles, keeping 1 active reader handle on p-one!
                for _p, _m, _s, rel in results[1:]:
                    rel()

                # Fetch p-two and p-three (> 1300 byte budget): p-one MUST be skipped because active handle > 0!
                p2_path, _, _, p2_rel = await host.community.acquire_preview("p-two", "dark")
                p2_rel()
                p3_path, _, _, p3_rel = await host.community.acquire_preview("p-three", "dark")
                p3_rel()
                assert first_path.is_file(), "Active preview read handle must not be evicted"
                assert p3_path.is_file()
                assert not p2_path.is_file(), "Oldest inactive preview should be evicted"
                first_release()

                # Windows PermissionError during unlink must be safely ignored without failing eviction
                orig_unlink = Path.unlink

                def _perm_fail(self: Path, *a: Any, **kw: Any) -> None:
                    if self.parent == host.community.previews_dir:
                        raise PermissionError("locked on Windows")
                    return orig_unlink(self, *a, **kw)

                monkeypatch.setattr(Path, "unlink", _perm_fail)
                host.community._evict_previews_lru_sync()
                monkeypatch.setattr(Path, "unlink", orig_unlink)

                # Test HTTP route GET /api/platform/community/preview/{item_id}/{variant}
                app = create_app(host)
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
                    # Matching ?v=<sha12> -> immutable + ETag
                    r_ok = await client.get(f"/api/platform/community/preview/p-one/dark?v={first_sha[:12]}")
                    assert r_ok.status_code == 200
                    assert r_ok.content == img1
                    assert r_ok.headers["etag"] == f'"{first_sha}"'
                    assert "immutable" in r_ok.headers["cache-control"]

                    # Non-matching ?v= -> no-cache
                    r_nocache = await client.get("/api/platform/community/preview/p-one/dark?v=000000000000")
                    assert r_nocache.status_code == 200
                    assert r_nocache.headers["cache-control"] == "no-cache"

                    # If-None-Match -> 304
                    r_304 = await client.get(
                        f"/api/platform/community/preview/p-one/dark?v={first_sha[:12]}",
                        headers={"If-None-Match": f'"{first_sha}"'},
                    )
                    assert r_304.status_code == 304

                    # LocalControlPlaneGuard blocks non-local Host header
                    r_denied = await client.get(
                        "/api/platform/community/preview/p-one/dark",
                        headers={"Host": "evil.example.com"},
                    )
                    assert r_denied.status_code == 403
        finally:
            await host.close()

    asyncio.run(scenario())


def test_community_cache_is_excluded_from_migration_export(tmp_path: Path) -> None:
    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            cache_dir = host.config.data_dir / "platform" / "community-cache" / "blobs"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / ("a" * 64)).write_text("cached community blob", encoding="utf-8")

            out_zip = tmp_path / "profile-export.zip"
            await host.migration._build_backup_or_export_zip(out_zip, {}, strict_modules=False, call=None)
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = zf.namelist()
            assert not any("community-cache" in name for name in names), names
        finally:
            await host.close()

    asyncio.run(scenario())


def test_offline_locale_switch_and_check_conflict_before_detail_keep_cached_true(tmp_path: Path) -> None:
    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            async with _running_feed() as feed:
                item_lang = feed.put_item(
                    item_id="bilingual-ind",
                    module="chart",
                    category="indicator",
                    readme_en=b"# English Guide\n\nCached in EN.\n",
                    extra_readmes={"zh-CN": "# 中文说明\n\n未缓存的中文版。\n".encode()},
                )
                item_conflict_first = feed.put_item(
                    item_id="conflict-first-ind",
                    module="chart",
                    category="indicator",
                    readme_en=b"# Never Cached Readme\n",
                )
                feed.set_index([item_lang, item_conflict_first])
                svc = CommunityService(host, feed_override=feed.base_url)
                host.community = svc
                await svc.catalog()

                # 1. Online: view bilingual item in English (caches item.json, README.en.md, files[])
                det_en = await svc.detail("bilingual-ind", locale="en")
                assert det_en["cached"] is True
                assert "English Guide" in det_en["readmeMarkdown"]

                # 2. Online: run check_conflict on second item (caches item.json + files[], NO README)
                host.supervisor.processes["chart"] = SimpleNamespace(state="ready", stop=lambda: asyncio.sleep(0))  # type: ignore[assignment]

                async def _fake_check(_caller: dict[str, Any], action: str, _payload: dict[str, Any]) -> dict[str, Any]:
                    assert action == "chart.check_community_conflict"
                    return {"hasConflict": False, "existingName": None, "hasUnsavedEdits": False, "message": None}

                host.internal.call = _fake_check  # type: ignore[method-assign]
                chk = await svc.check_conflict("conflict-first-ind", {"origin": "user", "module": None, "workspaceId": None})
                assert chk["hasConflict"] is False

            # Feed is now OFFLINE!
            cat_off = await svc.catalog(refresh=True)
            by_id = {it["id"]: it for it in cat_off["items"]}
            assert by_id["bilingual-ind"]["detailCached"] is True
            assert by_id["conflict-first-ind"]["detailCached"] is True

            # 3. Offline language switch en -> zh-CN MUST still return cached=True with fallback cached EN README & files
            det_zh_off = await svc.detail("bilingual-ind", locale="zh-CN", refresh=False)
            assert det_zh_off["cached"] is True
            assert "English Guide" in det_zh_off["readmeMarkdown"]
            assert det_zh_off["files"][0]["content"] == "x = 1\n"
            assert det_zh_off["staleReason"]

            # Offline refresh=True also falls back cleanly without failing
            det_zh_refresh = await svc.detail("bilingual-ind", locale="zh-CN", refresh=True)
            assert det_zh_refresh["cached"] is True
            assert "English Guide" in det_zh_refresh["readmeMarkdown"]
            assert det_zh_refresh["staleReason"]

            # 4. Offline detail after check_conflict (item.json + files[] cached, no README cached) -> cached=True, readmeMarkdown=""
            det_no_readme = await svc.detail("conflict-first-ind", locale="en", refresh=False)
            assert det_no_readme["cached"] is True
            assert det_no_readme["readmeMarkdown"] == ""
            assert det_no_readme["files"][0]["content"] == "x = 1\n"
            assert det_no_readme["staleReason"]
        finally:
            await host.close()

    asyncio.run(scenario())


def test_community_service_import_item_validates_against_real_module_contracts(tmp_path: Path) -> None:
    from modules.chart.backend.community_import import import_community as chart_import
    from modules.chart.backend.models import CommunityImportInput as ChartImportIn
    from modules.chart.backend.models import CommunityImportOutput as ChartImportOut
    from modules.chart.backend.pine.indicators import Catalog as ChartCatalog
    from modules.market.backend.community_import import import_community as market_import
    from modules.market.backend.public_inputs import CommunityImportInput as MarketImportIn
    from modules.market.backend.public_results import CommunityImportResult as MarketImportOut
    from modules.market.backend.screens import Screens
    from modules.market.backend.workspace_store import WorkspaceStore
    from modules.quant.backend.adapters.strategy import StrategyAdapter
    from modules.quant.backend.community_import import import_community as quant_import
    from modules.quant.backend.domain_registry import AdapterRegistry
    from modules.quant.backend.ml_extras import MlExtrasManager
    from modules.quant.backend.object_store import ObjectStore
    from modules.quant.backend.public_inputs import CommunityImportInput as QuantImportIn
    from modules.quant.backend.public_results import CommunityImportResult as QuantImportOut
    from modules.quant.backend.work_records import WorkRecords

    async def scenario() -> None:
        host = _make_host(tmp_path)
        ws_store = WorkspaceStore(tmp_path / "market-ws.sqlite")
        quant_records = WorkRecords(tmp_path / "quant-data")
        try:
            # Real Market screens store
            market_obj = SimpleNamespace(root=tmp_path / "market-root")
            market_obj.screens = Screens(market_obj, ws_store, user_dir=tmp_path / "market-user")

            # Real Chart catalog
            class _NoSmokeEngine:
                async def smoke(self, *_a: Any, **_kw: Any) -> Any:
                    raise AssertionError("smoke() must not run on community import")

            chart_ctx = SimpleNamespace(call=lambda *_a, **_kw: asyncio.sleep(0, result={"documents": [], "nextCursor": None}))
            chart_app = SimpleNamespace(
                engine=_NoSmokeEngine(),
                catalog=ChartCatalog(_NoSmokeEngine(), tmp_path / "chart-indicators"),  # type: ignore[arg-type]
                ctx=chart_ctx,
                notify_indicators_changed=lambda: None,
            )

            # Real Quant ObjectStore
            quant_ctx = SimpleNamespace(workspace=lambda: "ws-real", publish=lambda *_a: None)
            registry = AdapterRegistry()
            registry.register(StrategyAdapter())
            quant_store = ObjectStore(quant_ctx, quant_records, registry, library=None)
            quant_services = SimpleNamespace(
                store=quant_store,
                ml_extras=MlExtrasManager(quant_ctx, tmp_path / "quant-data", env_checker=lambda _n: False),
                packages=SimpleNamespace(status=lambda: {"installed": []}),
            )

            async def _dispatch_with_real_contracts(caller: dict[str, Any], action: str, payload: dict[str, Any]) -> dict[str, Any]:
                if action == "market.import_community":
                    validated_in = MarketImportIn.model_validate(payload).model_dump(mode="json")
                    raw_out = await market_import(market_obj, validated_in, caller.get("workspaceId"))
                    return MarketImportOut.model_validate(raw_out).model_dump(mode="json")
                if action == "chart.import_community":
                    validated_in = ChartImportIn.model_validate(payload).model_dump(mode="json")
                    raw_out = await chart_import(chart_app, validated_in)
                    return ChartImportOut.model_validate(raw_out).model_dump(mode="json")
                if action == "quant.import_community":
                    validated_in = QuantImportIn.model_validate(payload).model_dump(mode="json")
                    raw_out = await quant_import(quant_ctx, quant_services, validated_in)
                    return QuantImportOut.model_validate(raw_out).model_dump(mode="json")
                raise AssertionError(f"Unexpected action: {action}")

            host.internal.call = _dispatch_with_real_contracts  # type: ignore[method-assign]
            for mod_id in ("market", "chart", "quant"):
                host.supervisor.processes[mod_id] = SimpleNamespace(state="ready", stop=lambda: asyncio.sleep(0))  # type: ignore[assignment]
            host.workspaces.is_open = lambda ws_id: ws_id == "ws-real"  # type: ignore[method-assign]

            valid_pyne = b'"""@pyne"""\nfrom pynecore.lib import close, plot, script\n@script.indicator("RSI")\ndef main():\n    plot(close, "C")\n'
            valid_strat = b"class Demo:\n    def on_bar(self, ctx):\n        pass\n"

            async with _running_feed() as feed:
                m_item = feed.put_item(
                    item_id="us-value-screen",
                    module="market",
                    category="screener",
                    files={},
                    payload={
                        "mode": "conditions",
                        "scope": {"kind": "market", "market": "us"},
                        "conditions": [{"field": "pct", "op": ">", "rhs": 0}],
                        "groupBy": "industry",
                    },
                )
                c_item = feed.put_item(
                    item_id="demo-chart-ind",
                    module="chart",
                    category="indicator",
                    files={"demo_chart_ind.py": valid_pyne},
                    payload={"slug": "demo_chart_ind"},
                )
                q_item = feed.put_item(
                    item_id="demo-quant-strat",
                    module="quant",
                    category="strategy",
                    files={"main.py": valid_strat},
                    payload={"entry": "main.py", "data": {"symbols": ["US:SPY"]}},
                )
                feed.set_index([m_item, c_item, q_item])
                svc = CommunityService(host, feed_override=feed.base_url)
                host.community = svc
                await svc.catalog()

                user_caller = {"origin": "user", "module": None, "workspaceId": None}
                res_m = await svc.import_item("us-value-screen", user_caller, workspace_id="ws-real", open_in_workspace=True)
                assert res_m["status"] == "imported"
                assert res_m["openTarget"]["objectId"].startswith("screen:sc-")

                res_c = await svc.import_item("demo-chart-ind", user_caller)
                assert res_c["status"] == "imported"
                assert res_c["openTarget"]["objectId"] == "indicator:user:demo_chart_ind.py"

                res_q = await svc.import_item("demo-quant-strat", user_caller, workspace_id="ws-real", open_in_workspace=True)
                assert res_q["status"] == "imported"
                assert res_q["openTarget"]["objectId"].startswith("object:str_")
                obj = quant_store.get(res_q["openTarget"]["objectId"].removeprefix("object:"))
                assert obj["entry"] == "main.py"
                assert not (Path(obj["directory"]) / "strategy.py").exists()
        finally:
            ws_store.close()
            quant_records.close()
            await host.close()

    asyncio.run(scenario())


def test_pooled_session_reuse_invalidation_and_parallel_detail_fetch(tmp_path: Path) -> None:
    import time

    async def scenario() -> None:
        host = _make_host(tmp_path)
        try:
            async with _running_feed() as feed:
                item = feed.put_item(
                    item_id="multi-file-strat",
                    module="quant",
                    category="strategy",
                    files={
                        "main.py": b"import a, b\n",
                        "a.py": b"X = 1\n",
                        "b.py": b"Y = 2\n",
                    },
                    readme_en=b"# Multi-file\n\nFast parallel detail fetch.\n",
                )
                feed.set_index([item])
                # Delay all 5 endpoints by 0.15s: serial would take >= 0.75s, parallel takes ~0.30s.
                for rel in (
                    "items/multi-file-strat/item.json",
                    "items/multi-file-strat/README.en.md",
                    "items/multi-file-strat/files/main.py",
                    "items/multi-file-strat/files/a.py",
                    "items/multi-file-strat/files/b.py",
                ):
                    feed.delay_paths[f"{COMMIT_A}/{rel}"] = 0.15

                host.community = CommunityService(host, feed_override=feed.base_url)
                await host.community.catalog()
                first_session = host.community._pooled_session
                assert first_session is not None and not first_session.closed

                t0 = time.monotonic()
                det = await host.community.detail("multi-file-strat", locale="en")
                elapsed = time.monotonic() - t0

                assert host.community._pooled_session is first_session
                assert [f["path"] for f in det["files"]] == ["main.py", "a.py", "b.py"]
                assert "Fast parallel detail fetch." in det["readmeMarkdown"]
                assert elapsed < 0.65, f"Expected parallel fetch (<0.65s), took {elapsed:.3f}s"

                # Invalidating retires the old session and opens a fresh one on the next fetch.
                host.community.invalidate_session()
                await asyncio.sleep(0)
                assert first_session.closed
                await host.community.catalog(refresh=True)
                second_session = host.community._pooled_session
                assert second_session is not None and second_session is not first_session and not second_session.closed
        finally:
            await host.close()
            assert host.community._pooled_session is None

    asyncio.run(scenario())
