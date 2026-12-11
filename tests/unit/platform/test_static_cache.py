"""HTTP cache header policy and missing static asset 404 handling for Host static/file routes."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from host.app import Host, HostConfig
from host.files import PLATFORM_LOCALES
from host.secrets import MemorySecrets
from host.server import create_app


def _build_static_app(tmp_path):
    web_dist = tmp_path / "web_dist"
    (web_dist / "assets").mkdir(parents=True)
    (web_dist / "shared").mkdir(parents=True)
    (web_dist / "entries").mkdir(parents=True)
    (web_dist / "fonts").mkdir(parents=True)

    (web_dist / "index.html").write_text("<!doctype html><div id='root'>DIST-OK</div>", encoding="utf-8")
    (web_dist / "assets" / "index-D3xK9p1q.js").write_text("console.log('app');\n", encoding="utf-8")
    (web_dist / "assets" / "style-Ab12_cD3.css").write_text("body{color:#fff}\n", encoding="utf-8")
    (web_dist / "shared" / "0-a1b2c3d4.js").write_text("export default {};\n", encoding="utf-8")
    (web_dist / "shared" / "0.js").write_text("export default {};\n", encoding="utf-8")
    (web_dist / "shared" / "versions.json").write_text('{"react":"18.3.1"}', encoding="utf-8")
    (web_dist / "entries" / "market-Ck8_x9Q2.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "agent-DZJ9s-v3.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "demo.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "entries" / "my-mod.js").write_text("export function activate() {}\n", encoding="utf-8")
    (web_dist / "fonts" / "inter-latin-400-normal.woff2").write_bytes(b"wOF2")

    mod_dir = tmp_path / "modules" / "demo"
    (mod_dir / "frontend").mkdir(parents=True)
    (mod_dir / "public").mkdir(parents=True)
    (mod_dir / "frontend" / "app.js").write_text("export function activate() {}\n", encoding="utf-8")
    (mod_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "demo",
                "name": "Demo",
                "version": "1.0.0",
                "entries": {"frontend": "frontend/app.js"},
            }
        ),
        encoding="utf-8",
    )
    (mod_dir / "public" / "contract.json").write_text(
        json.dumps(
            {
                "contractVersion": "1",
                "module": "demo",
                "actions": {},
                "streams": {},
                "events": {},
                "extensionPoints": {},
                "settings": {},
                "$defs": {},
            }
        ),
        encoding="utf-8",
    )

    host = Host(
        HostConfig(
            data_dir=tmp_path / "data",
            user_dir=tmp_path / "user",
            official_root=tmp_path / "modules",
            port=8019,
            ui_url="http://127.0.0.1:8019/",
            secrets_store=MemorySecrets(),
            web_dist=web_dist,
            only=set(),
        )
    )
    return create_app(host)


def test_static_cache_headers_and_missing_asset_404(tmp_path):
    app = _build_static_app(tmp_path)
    locale_path = next(iter(PLATFORM_LOCALES.values()))

    with TestClient(app, base_url="http://127.0.0.1:8019") as client:
        # index.html and SPA fallback routes: no-store
        for spa_url in ("/", "/index.html", "/design-system", "/workspace/ws-1"):
            resp = client.get(spa_url)
            assert resp.status_code == 200, spa_url
            assert "DIST-OK" in resp.text, spa_url
            assert resp.headers["cache-control"] == "no-store", spa_url

        # Content-hashed bundles: immutable 1-year cache
        for hashed_url in (
            "/assets/index-D3xK9p1q.js",
            "/assets/style-Ab12_cD3.css",
            "/shared/0-a1b2c3d4.js",
            "/entries/market-Ck8_x9Q2.js",
            "/entries/agent-DZJ9s-v3.js",
        ):
            resp = client.get(hashed_url)
            assert resp.status_code == 200, hashed_url
            assert resp.headers["cache-control"] == "public, max-age=31536000, immutable", hashed_url

        # Unhashed static, font, platform, and module files: no-cache
        for unhashed_url in (
            "/fonts/inter-latin-400-normal.woff2",
            "/shared/0.js",
            "/shared/versions.json",
            "/entries/demo.js",
            "/entries/my-mod.js",
            f"/api/platform/files/{locale_path}",
            "/api/modules/demo/files/v1/frontend/app.js",
        ):
            resp = client.get(unhashed_url)
            assert resp.status_code == 200, unhashed_url
            assert resp.headers["cache-control"] == "no-cache", unhashed_url

        # Missing static assets under asset prefixes or with file extensions: 404 + no-store (never HTML fallback)
        for missing_url in (
            "/assets/missing-12345678.js",
            "/assets/no-extension",
            "/entries/stale-12345678.js",
            "/shared/0-stale123.js",
            "/fonts/missing.woff2",
            "/favicon.ico",
            "/nested/missing.css",
        ):
            resp = client.get(missing_url)
            assert resp.status_code == 404, missing_url
            assert resp.headers["cache-control"] == "no-store", missing_url
            assert "text/html" not in resp.headers.get("content-type", ""), missing_url
            assert "DIST-OK" not in resp.text, missing_url

        head_missing = client.head("/assets/missing-12345678.js")
        assert head_missing.status_code == 404
        assert head_missing.headers["cache-control"] == "no-store"
