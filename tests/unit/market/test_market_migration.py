"""Unit tests for Market module declarative configuration migration."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from talyx_sdk import ContractError, upgrade
from talyx_sdk.migration import PostImportContext, copy_safe_tree

from modules.market.backend import bars, entry
from modules.market.backend import migration as market_migration
from modules.market.backend.app import Market
from modules.market.backend.common import DAY_NS, ns_of_date
from modules.market.backend.identity import IdentityStore
from modules.market.backend.source_settings import FILE as SOURCE_SETTINGS_FILE
from modules.market.backend.store import SeriesKey
from modules.market.backend.workspace_store import WorkspaceStore


def run(coro):
    return asyncio.run(coro)


class FakePlatform:
    def __init__(self, data_dir: Path, user_dir: Path, secrets: dict[str, str] | None = None):
        self.data_dir = Path(data_dir)
        self.user_dir = Path(user_dir)
        self.secrets: dict[str, str] = dict(secrets or {})

    async def storage(self) -> dict[str, str]:
        return {"dataDir": str(self.data_dir), "userDir": str(self.user_dir)}

    async def secret(self, key: str) -> str | None:
        return self.secrets.get(key)

    async def set_secret(self, key: str, value: str | None) -> None:
        if value is None:
            self.secrets.pop(key, None)
        else:
            self.secrets[key] = value

    async def secret_configured(self, key: str) -> bool:
        return bool(self.secrets.get(key))


def make_ctx(data_dir: Path, user_dir: Path, secrets: dict[str, str] | None = None):
    return SimpleNamespace(platform=FakePlatform(data_dir, user_dir, secrets))


def _ohlcv(times: list[int], close: float = 150.0) -> bars.Columns:
    t = np.asarray(times, dtype=np.int64)
    return {
        "time": t,
        "close_time": t + DAY_NS,
        "open": np.full(len(t), close - 1.0, dtype=np.float64),
        "high": np.full(len(t), close + 2.0, dtype=np.float64),
        "low": np.full(len(t), close - 2.0, dtype=np.float64),
        "close": np.full(len(t), close, dtype=np.float64),
        "volume": np.full(len(t), 1_000.0, dtype=np.float64),
    }


def _scan_files_for_tokens(root: Path, forbidden: list[str]) -> None:
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        raw = path.read_bytes()
        for token in forbidden:
            assert token.encode("utf-8") not in raw, f"Secret token {token!r} leaked into {path}"


def _simulate_host_swap(bundle_dir: Path, target_data: Path, target_user: Path) -> None:
    """Apply Market's declared replace_paths while preserving preserve_paths (matching Host swap semantics)."""
    for rel in market_migration.REPLACE_PATHS:
        bucket, _, sub = rel.partition("/")
        src = bundle_dir / bucket / sub
        dst = (target_data if bucket == "data" else target_user) / sub
        if src.is_dir():
            copy_safe_tree(src, dst)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())


# ── 1. Declaration & generated contract ──────────────────────────────────────


def test_market_migration_declaration_and_contract():
    spec = entry.module.migration
    assert spec is not None
    assert spec.inspect_export is market_migration.inspect_export
    assert spec.export_bundle is market_migration.export_bundle
    assert spec.inspect_import is market_migration.inspect_import
    assert spec.post_import is market_migration.post_import
    assert spec.replace_paths == (
        "data/workspace.sqlite",
        "data/source-settings.sqlite3",
        "data/exported-identities.json",
        "user/screens",
    )
    assert spec.preserve_paths == (
        "data/identity.sqlite",
        "data/series",
        "data/recordings",
        "data/research",
        "data/merged",
        "data/intel.sqlite",
        "data/mt5-cache",
        "data/imports",
        "data/actions",
        "data/jobs",
    )

    contract_path = Path(__file__).resolve().parents[3] / "modules" / "market" / "public" / "contract.json"
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract["migration"]["formatVersion"] == entry.module.format_version
    assert contract["migration"]["replacePaths"] == list(spec.replace_paths)
    assert contract["migration"]["preservePaths"] == list(spec.preserve_paths)


# ── 2. Export excludes secrets & caches; includes configs & active identities ─


def test_export_excludes_secrets_and_caches_and_exports_all_active_identities(tmp_path):
    src_data = tmp_path / "src_data"
    src_user = tmp_path / "src_user"
    secrets = {
        "source:tushare:token": "TUSHARE_SUPER_SECRET_999",
        "source:alpaca:keyId": "ALPACA_KEY_ID_SECRET_111",
        "source:alpaca:secretKey": "ALPACA_SECRET_KEY_222",
        "source:binance:proxyPassword": "PROXY_PASSWORD_SECRET_333",
    }
    ctx = make_ctx(src_data, src_user, secrets)
    src_market = Market(ctx, src_data, sources=[], user_dir=src_user)

    try:
        aapl_id = src_market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity"}], source="test")[0]
        msft_id = src_market.identity.upsert_listings("US", [{"code": "MSFT", "name": "Microsoft", "assetClass": "equity"}], source="test")[0]
        aapl_rec = src_market.identity.record(aapl_id)

        # Watchlist holds AAPL only; MSFT is NOT in any Market watchlist (e.g. used in Chart/Quant).
        src_market.watchlists.create("ws-1", "Core", [{"id": "s1", "name": "US", "members": [{"instrument": aapl_rec}]}])
        saved_script = src_market.screens.save(
            "ws-1",
            None,
            None,
            {
                "name": "Momentum Script",
                "mode": "script",
                "scope": {"kind": "market", "market": "US"},
                "timeframe": "1d",
                "script": "SCREEN = {'lookback_days': 30, 'fields': ['close'], 'adjusted': True}\ndef screen(m): return []\n",
            },
        )
        # Non-secret source preferences + stale rejected digest + custom proxy username
        src_market.registry.preferences.write("tushare", "enabled", {"enabled"}, {"enabled": True})
        src_market.registry.preferences.write("tushare", "settings", {"requestsPerMinute"}, {"requestsPerMinute": 120})
        src_market.registry.preferences.write("tushare", "rejected", {"rejected"}, {"rejected": {"reason": "unauthorized", "digest": "deadbeef"}})
        src_market.registry.preferences.write(
            "binance",
            "network",
            {"mode", "protocol", "host", "port", "username"},
            {"mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": 7890, "username": "alice"},
        )

        # Populate local caches that MUST NOT be exported
        day = ns_of_date("2025-02-03")
        src_market.store.write(
            SeriesKey(aapl_id, "ohlcv", "last", "regular", "1d"),
            _ohlcv([day], 220.0),
            fetched=[(day, day + DAY_NS)],
            source="yfinance",
            revision=1,
        )
        for cache_dir in ("recordings", "research", "merged", "mt5-cache", "imports", "actions", "jobs"):
            p = src_data / cache_dir / "dummy.txt"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("cache-data", encoding="utf-8")

        inspect_res = run(market_migration.inspect_export(ctx))
        assert inspect_res.estimatedBytes > 0
        assert inspect_res.extras == []
        assert inspect_res.formatVersion == entry.module.format_version
        assert "1" in inspect_res.summary

        bundle_dir = tmp_path / "bundle"
        bundle_meta = run(market_migration.export_bundle(ctx, bundle_dir, []))
        assert bundle_meta.formatVersion == entry.module.format_version
        assert bundle_meta.includedExtras == []
        assert "tushare" in bundle_meta.metadata["configuredSecretSources"]
        assert "alpaca" in bundle_meta.metadata["configuredSecretSources"]
        assert "binance" in bundle_meta.metadata["configuredProxyPasswordSources"]

        # Expected exported files exist
        assert (bundle_dir / "data" / "workspace.sqlite").is_file()
        assert (bundle_dir / "data" / SOURCE_SETTINGS_FILE).is_file()
        assert (bundle_dir / "data" / "exported-identities.json").is_file()
        assert (bundle_dir / "user" / "screens" / f"{saved_script['id']}.py").is_file()

        # Caches and raw identity.sqlite MUST NOT be exported
        for excluded in ("identity.sqlite", "series", "recordings", "research", "merged", "intel.sqlite", "mt5-cache", "imports", "actions", "jobs"):
            assert not (bundle_dir / "data" / excluded).exists(), f"{excluded} must not be exported"

        # Zero secret values anywhere in the exported bundle
        _scan_files_for_tokens(bundle_dir, list(secrets.values()))

        # Exported identities contain BOTH watchlist AAPL and non-watchlist MSFT
        identities = json.loads((bundle_dir / "data" / "exported-identities.json").read_text(encoding="utf-8"))
        exported_ids = {rec["instrumentId"] for rec in identities["records"]}
        assert aapl_id in exported_ids
        assert msft_id in exported_ids

        # Exported source-settings.sqlite3 has stale rejected stripped
        with closing(sqlite3.connect(str(bundle_dir / "data" / SOURCE_SETTINGS_FILE))) as conn:
            row = conn.execute("SELECT settings FROM sources WHERE id = 'tushare'").fetchone()
            assert row is not None
            saved_ts = json.loads(row[0])
            assert "rejected" not in saved_ts
            assert saved_ts["settings"]["requestsPerMinute"] == 120
    finally:
        run(src_market.close())


# ── 3. Cross-machine vi2_old -> vi2_local alias, series preservation & remap ─


def test_cross_machine_vi2_alignment_preserves_series_and_remaps_workspace(tmp_path):
    # Machine A (source)
    src_data = tmp_path / "machine_a_data"
    src_user = tmp_path / "machine_a_user"
    src_ctx = make_ctx(src_data, src_user)
    src_market = Market(src_ctx, src_data, sources=[], user_dir=src_user)

    try:
        src_market.identity.seed_builtin_benchmarks()
        vi2_aapl_old = src_market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity"}], source="test")[0]
        vi2_msft_old = src_market.identity.upsert_listings("US", [{"code": "MSFT", "name": "Microsoft Corp.", "assetClass": "equity"}], source="test")[0]
        vi2_nvda_old = src_market.identity.upsert_listings("US", [{"code": "NVDA", "name": "NVIDIA Corp.", "assetClass": "equity"}], source="test")[0]
        vi2_meta_old = src_market.identity.upsert_listings("US", [{"code": "META", "name": "Meta Platforms", "assetClass": "equity"}], source="test")[0]
        vi2_fb_legacy = src_market.identity.upsert_listings("US", [{"code": "FB", "name": "Facebook", "assetClass": "equity"}], source="test")[0]
        src_market.identity.merge(vi2_meta_old, vi2_fb_legacy)

        aapl_old_rec = src_market.identity.record(vi2_aapl_old)
        nvda_old_rec = src_market.identity.record(vi2_nvda_old)

        # Watchlist has AAPL & NVDA
        wl = src_market.watchlists.create(
            "ws-main",
            "Tech",
            [{"id": "s1", "name": "US", "members": [{"instrument": aapl_old_rec}, {"instrument": nvda_old_rec}]}],
        )
        # Saved screen with instruments scope referencing AAPL
        sc = src_market.screens.save(
            "ws-main",
            None,
            None,
            {
                "name": "AAPL Screen",
                "mode": "formula",
                "scope": {"kind": "instruments", "instruments": [aapl_old_rec]},
                "timeframe": "1d",
                "formula": "close > 100",
            },
        )
        # Script screen on disk
        sc_py = src_market.screens.save(
            "ws-main",
            None,
            None,
            {
                "name": "My Py Screen",
                "mode": "script",
                "scope": {"kind": "market", "market": "US"},
                "timeframe": "1d",
                "script": "SCREEN = {'lookback_days': 20, 'fields': ['close'], 'adjusted': True}\ndef screen(m): return []\n",
            },
        )
        # Board preference in workspace.sqlite meta referencing vi2_aapl_old
        src_market.workspace_store.set_meta(
            "board_pref:ws-main:bench:us",
            json.dumps([{"symbol": "US:AAPL", "instrumentId": vi2_aapl_old, "name": "Apple"}]),
        )

        bundle_dir = tmp_path / "bundle"
        bundle_meta = run(market_migration.export_bundle(src_ctx, bundle_dir, []))
    finally:
        run(src_market.close())

    # Machine B (target) ALREADY has identity.sqlite (with benchmarks/metals + AAPL + MSFT + META)
    # and local Parquet series cached under series/<vi2_aapl_local>/
    dst_data = tmp_path / "machine_b_data"
    dst_user = tmp_path / "machine_b_user"
    dst_ctx = make_ctx(dst_data, dst_user)

    pre_market = Market(dst_ctx, dst_data, sources=[], user_dir=dst_user)
    try:
        pre_market.identity.seed_builtin_benchmarks()
        vi2_aapl_local = pre_market.identity.upsert_listings("US", [{"code": "AAPL", "name": "Apple Inc.", "assetClass": "equity"}], source="test")[0]
        vi2_msft_local = pre_market.identity.upsert_listings("US", [{"code": "MSFT", "name": "Microsoft Corp.", "assetClass": "equity"}], source="test")[0]
        vi2_meta_local = pre_market.identity.upsert_listings("US", [{"code": "META", "name": "Meta Platforms", "assetClass": "equity"}], source="test")[0]
        assert vi2_aapl_local != vi2_aapl_old
        assert vi2_msft_local != vi2_msft_old

        day = ns_of_date("2025-03-10")
        aapl_key = SeriesKey(vi2_aapl_local, "ohlcv", "last", "regular", "1d")
        pre_market.store.write(aapl_key, _ohlcv([day], 245.5), fetched=[(day, day + DAY_NS)], source="yfinance", revision=1)
        assert (dst_data / "series" / vi2_aapl_local).is_dir()
    finally:
        run(pre_market.close())

    # Atomic swap replaces only Market's replace_paths; identity.sqlite & series/ stay untouched
    _simulate_host_swap(bundle_dir, dst_data, dst_user)
    assert (dst_data / "exported-identities.json").is_file()
    assert (dst_data / "series" / vi2_aapl_local).is_dir()

    # Target Market starts up after Host restart, then post_import runs
    dst_market = Market(dst_ctx, dst_data, sources=[], user_dir=dst_user)
    prev_market = entry.market
    entry.market = dst_market
    try:
        report = run(
            market_migration.post_import(
                dst_ctx,
                PostImportContext(moduleMetadata=bundle_meta.metadata),
            )
        )
        assert report.warnings == []
        # Temporary exported-identities.json removed after alignment
        assert not (dst_data / "exported-identities.json").exists()

        # 1. Alias vi2_aapl_old -> vi2_aapl_local written via merged_into
        assert dst_market.identity.survivor(vi2_aapl_old) == vi2_aapl_local
        get_res = run(dst_market.public.get({"symbols": [vi2_aapl_old]}))
        assert len(get_res["items"]) == 1
        assert get_res["items"][0]["status"] == "redirect"
        assert get_res["items"][0]["previousId"] == vi2_aapl_old
        assert get_res["items"][0]["instrument"]["instrumentId"] == vi2_aapl_local

        # 2. Non-watchlist MSFT also resolves via redirect (critical for Chart/Quant!)
        msft_res = run(dst_market.public.get({"symbols": [vi2_msft_old]}))
        assert msft_res["items"][0]["status"] == "redirect"
        assert msft_res["items"][0]["instrument"]["instrumentId"] == vi2_msft_local

        # 3. Source machine's historical alias (FB -> META) resolves to target's META
        fb_res = run(dst_market.public.get({"symbols": [vi2_fb_legacy]}))
        assert fb_res["items"][0]["status"] == "redirect"
        assert fb_res["items"][0]["instrument"]["instrumentId"] == vi2_meta_local

        # 4. Unseen stock NVDA was adopted with original ID
        nvda_res = run(dst_market.public.get({"symbols": [vi2_nvda_old]}))
        assert nvda_res["items"][0]["status"] == "found"
        assert nvda_res["items"][0]["instrument"]["instrumentId"] == vi2_nvda_old

        # 5. Local series/vi2_aapl_local/ cache is intact and readable!
        cols = dst_market.store.read(aapl_key, day, day + DAY_NS)
        assert len(cols["close"]) == 1
        assert float(cols["close"][0]) == pytest.approx(245.5)

        # 6. Watchlist remapped AAPL -> vi2_aapl_local while keeping NVDA
        loaded_wl = dst_market.watchlists.get("ws-main", wl["id"])
        wl_ids = [m["instrument"]["instrumentId"] for m in loaded_wl["sections"][0]["members"]]
        assert wl_ids == [vi2_aapl_local, vi2_nvda_old]

        # 7. Saved screen instruments scope remapped AAPL -> vi2_aapl_local
        loaded_sc = dst_market.screens.get("ws-main", sc["id"])
        assert loaded_sc["scope"]["instruments"][0]["instrumentId"] == vi2_aapl_local

        # 8. Script screen file survived and hydrates
        loaded_py = dst_market.screens.get("ws-main", sc_py["id"])
        assert "def screen(m):" in loaded_py["script"]

        # 9. Board preference in workspace.sqlite meta remapped vi2_aapl_old -> vi2_aapl_local
        pref_raw = dst_market.workspace_store.get_meta("board_pref:ws-main:bench:us")
        assert pref_raw is not None
        pref_items = json.loads(pref_raw)
        assert pref_items[0]["instrumentId"] == vi2_aapl_local
    finally:
        entry.market = prev_market
        run(dst_market.close())


# ── 4. accept_record returning "missing" does not crash & records warning ────


def test_post_import_handles_accept_record_missing_without_crashing(tmp_path):
    dst_data = tmp_path / "dst_data"
    dst_user = tmp_path / "dst_user"
    dst_ctx = make_ctx(dst_data, dst_user)

    # Create target identity.sqlite with an existing US:AMBG listing that has a conflicting listedFrom
    dst_identity = IdentityStore(dst_data / "identity.sqlite")
    try:
        local_id = dst_identity.upsert_listings(
            "US",
            [{"code": "AMBG", "name": "Ambiguous Co", "assetClass": "equity", "listedFrom": str(ns_of_date("2020-01-01"))}],
            source="test",
        )[0]
    finally:
        dst_identity.close()

    # Exported identity has the same (US, AMBG) but a DIFFERENT listedFrom -> accept_record returns "missing"
    old_id = "vi2_" + "a" * 32
    exported_rec = {
        "instrumentId": old_id,
        "identityVersion": 2,
        "venueId": "US",
        "symbol": "AMBG",
        "displaySymbol": "AMBG",
        "marketType": "spot",
        "assetClass": "equity",
        "contractOrientation": "none",
        "calendarId": "XNYS",
        "adjustmentEligible": True,
        "name": "Ambiguous Co Old",
        "listedFrom": str(ns_of_date("2010-01-01")),
        "active": True,
    }
    (dst_data / "exported-identities.json").write_text(
        json.dumps({"version": 1, "records": [exported_rec], "aliases": {}}),
        encoding="utf-8",
    )

    ws_store = WorkspaceStore(dst_data / "workspace.sqlite")
    try:
        ws_store.put_watchlist(
            "ws-1",
            {
                "id": "wl-ambg",
                "name": "Check",
                "revision": 1,
                "sections": [{"id": "s1", "name": "US", "members": [{"instrument": exported_rec}]}],
            },
        )
    finally:
        ws_store.close()

    report = run(market_migration.post_import(dst_ctx, PostImportContext()))
    assert not (dst_data / "exported-identities.json").exists()
    assert len(report.warnings) == 1
    assert "AMBG" in report.warnings[0]
    assert "US" in report.warnings[0]

    # Original ID kept in watchlist, local identity left clean
    ws_check = WorkspaceStore(dst_data / "workspace.sqlite")
    try:
        wl = ws_check.get_watchlist("ws-1", "wl-ambg")
        assert wl is not None
        assert wl["sections"][0]["members"][0]["instrument"]["instrumentId"] == old_id
    finally:
        ws_check.close()

    id_check = IdentityStore(dst_data / "identity.sqlite")
    try:
        assert id_check.survivor(local_id) == local_id
        assert id_check.survivor(old_id) is None
    finally:
        id_check.close()


# ── 5. Missing secret reporting for enabled sources ──────────────────────────


def test_post_import_reports_only_enabled_sources_missing_secrets(tmp_path):
    dst_data = tmp_path / "dst_data"
    dst_user = tmp_path / "dst_user"
    dst_data.mkdir(parents=True, exist_ok=True)

    # Target already has Sharadar's key and one of Alpaca's two keys, but lacks Tushare token,
    # Alpaca secretKey, and Binance custom proxy password.
    dst_ctx = make_ctx(
        dst_data,
        dst_user,
        secrets={
            "source:sharadar:apiKey": "ALREADY_PRESENT",
            "source:alpaca:keyId": "PARTIAL_KEY_ONLY",
        },
    )

    from modules.market.backend.source_settings import SourceSettings

    prefs = SourceSettings(dst_data)
    prefs.write("tushare", "enabled", {"enabled"}, {"enabled": True})
    prefs.write("sharadar", "enabled", {"enabled"}, {"enabled": True})
    prefs.write("databento", "enabled", {"enabled"}, {"enabled": False})
    prefs.write(
        "binance",
        "network",
        {"mode", "protocol", "host", "port", "username"},
        {"mode": "custom", "protocol": "http", "host": "127.0.0.1", "port": 7890, "username": "bob"},
    )
    # Alpaca had NO row in source-settings.sqlite3 (only API keys configured on source machine) -> passed via moduleMetadata
    report = run(
        market_migration.post_import(
            dst_ctx,
            PostImportContext(
                moduleMetadata={
                    "configuredSecretSources": ["alpaca", "tushare", "sharadar"],
                    "configuredProxyPasswordSources": ["binance"],
                }
            ),
        )
    )

    by_title = {item.title: item for item in report.missingSecrets}
    assert "Tushare Pro" in by_title
    assert "Alpaca" in by_title
    assert "Sharadar (Nasdaq Data Link)" not in by_title  # key already configured
    assert "Databento" not in by_title  # explicitly disabled
    assert "Fugle" not in by_title  # never configured or touched
    assert "Binance proxy" in by_title  # per-exchange name, not shared "Crypto exchanges proxy"

    for item in report.missingSecrets:
        assert item.owner == "market"
        assert item.settingsTarget == "market.sources"
        assert item.detail


# ── 6. Format version checks (older upgrade & data_too_new rejection) ────────


def test_inspect_import_enforces_format_version_and_supports_older_upgrade(tmp_path):
    staged = tmp_path / "staged"
    (staged / "data").mkdir(parents=True, exist_ok=True)
    ctx = make_ctx(tmp_path / "data", tmp_path / "user")

    # Older format (v5 < v6) -> compatible + willUpgrade=True
    older = run(market_migration.inspect_import(ctx, staged, {"formatVersion": 5, "summary": "Legacy market"}))
    assert older.compatible is True
    assert older.willUpgrade is True
    assert older.formatVersion == 5
    assert older.currentFormatVersion == entry.module.format_version

    # Current format (v6 == v6) -> compatible + willUpgrade=False
    current = run(market_migration.inspect_import(ctx, staged, {"formatVersion": entry.module.format_version}))
    assert current.compatible is True
    assert current.willUpgrade is False

    # Newer format (v7 > v6) -> ContractError("data_too_new")
    with pytest.raises(ContractError) as exc_info:
        run(market_migration.inspect_import(ctx, staged, {"formatVersion": entry.module.format_version + 1}))
    assert exc_info.value.code == "data_too_new"


def test_older_format_v2_archive_upgrades_via_sdk_then_runs_post_import(tmp_path):
    target_data = tmp_path / "target_data"
    target_user = tmp_path / "target_user"
    target_data.mkdir(parents=True, exist_ok=True)
    ctx = make_ctx(target_data, target_user)

    # Simulate a swapped format v2 archive containing retired Databento dataset DBEQ.BASIC
    (target_data / upgrade.FILE).write_text(json.dumps({"version": 2}), encoding="utf-8")
    from modules.market.backend.source_settings import SourceSettings

    prefs = SourceSettings(target_data)
    prefs.write("databento", "enabled", {"enabled"}, {"enabled": True})
    prefs.write("databento", "settings", {"dataset"}, {"dataset": "DBEQ.BASIC"})

    steps = {ver: (lambda fn=fn: fn(ctx)) for ver, fn in entry.module.format_steps.items()}
    ran_versions = run(upgrade.bring_up_to_date(target_data, entry.module.format_version, steps))
    assert ran_versions == list(range(3, entry.module.format_version + 1))

    upgraded = SourceSettings(target_data).saved["databento"]
    assert upgraded["settings"]["dataset"] == "EQUS.MINI"

    report = run(
        market_migration.post_import(
            ctx,
            PostImportContext(archiveFormatVersion=2, currentFormatVersion=entry.module.format_version),
        )
    )
    assert any(item.title == "Databento" and item.settingsTarget == "market.sources" for item in report.missingSecrets)


# ── 7. Regression tests: vi1 exclusion, delisted vi2, bulk alignment speed ───


def test_export_excludes_unreferenced_vi1_contracts_and_includes_delisted_vi2_listings(tmp_path):
    src_data = tmp_path / "src_data"
    src_user = tmp_path / "src_user"
    src_ctx = make_ctx(src_data, src_user)
    src_market = Market(src_ctx, src_data, sources=[], user_dir=src_user)
    try:
        # 50 unreferenced deterministic vi1_* crypto contracts
        contracts = [
            {
                "identityVersion": 1,
                "venueId": "binance",
                "symbol": f"COIN{i}/USDT",
                "displaySymbol": f"COIN{i}/USDT",
                "marketType": "spot",
                "assetClass": "crypto",
                "base": f"COIN{i}",
                "quote": "USDT",
                "contractOrientation": "none",
                "calendarId": "24_7",
                "adjustmentEligible": False,
            }
            for i in range(50)
        ]
        vi1_ids = src_market.identity.upsert_contracts("binance", contracts)
        # Put only contract #0 in a watchlist; #1..#49 are unreferenced
        wl_rec = src_market.identity.record(vi1_ids[0])
        src_market.watchlists.create("ws-1", "Crypto", [{"id": "s1", "name": "C", "members": [{"instrument": wl_rec}]}])

        # Delisted (inactive) vi2_* stock NOT in Market watchlists (e.g. referenced by Quant backtest)
        delisted_id = src_market.identity.upsert_listings(
            "US",
            [{"code": "ENRN", "name": "Enron Corp", "assetClass": "equity", "delistedAt": str(ns_of_date("2001-12-02"))}],
            source="test",
        )[0]

        bundle_dir = tmp_path / "bundle"
        run(market_migration.export_bundle(src_ctx, bundle_dir, []))
        exported = json.loads((bundle_dir / "data" / "exported-identities.json").read_text(encoding="utf-8"))
        exported_ids = {rec["instrumentId"] for rec in exported["records"]}

        assert delisted_id in exported_ids
        assert vi1_ids[0] in exported_ids
        assert all(cid not in exported_ids for cid in vi1_ids[1:])
    finally:
        run(src_market.close())


def test_bulk_identity_alignment_aligns_many_listings_without_fts_bloat(tmp_path):
    src_data, src_user = tmp_path / "src_data", tmp_path / "src_user"
    dst_data, dst_user = tmp_path / "dst_data", tmp_path / "dst_user"
    src_ctx = make_ctx(src_data, src_user)
    dst_ctx = make_ctx(dst_data, dst_user)

    count = 600
    rows = [{"code": f"SYM{i:04d}", "name": f"Company {i}", "assetClass": "equity"} for i in range(count)]

    src_market = Market(src_ctx, src_data, sources=[], user_dir=src_user)
    try:
        old_ids = src_market.identity.upsert_listings("US", rows, source="test")
        bundle_dir = tmp_path / "bundle"
        run(market_migration.export_bundle(src_ctx, bundle_dir, []))
    finally:
        run(src_market.close())

    dst_market = Market(dst_ctx, dst_data, sources=[], user_dir=dst_user)
    try:
        local_ids = dst_market.identity.upsert_listings("US", rows, source="test")
        fts_before = dst_market.identity.db().execute("SELECT COUNT(*) FROM names_prefix").fetchone()[0]
    finally:
        run(dst_market.close())

    _simulate_host_swap(bundle_dir, dst_data, dst_user)
    dst_market2 = Market(dst_ctx, dst_data, sources=[], user_dir=dst_user)
    prev_market = entry.market
    entry.market = dst_market2
    try:
        report = run(market_migration.post_import(dst_ctx, PostImportContext()))
        assert report.warnings == []
        for old_id, local_id in zip(old_ids[:10], local_ids[:10], strict=True):
            assert dst_market2.identity.survivor(old_id) == local_id
        # Alias rows must not pollute FTS5 name tables with duplicate entries
        fts_after = dst_market2.identity.db().execute("SELECT COUNT(*) FROM names_prefix").fetchone()[0]
        assert fts_after == fts_before
    finally:
        entry.market = prev_market
        run(dst_market2.close())
