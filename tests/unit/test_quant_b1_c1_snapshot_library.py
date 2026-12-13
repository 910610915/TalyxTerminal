"""B1 C1 & 3-table immutable snapshot library + CSV/Parquet import security unit tests."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from talyx_sdk import ContractError

from modules.quant.backend.library import Library
from modules.quant.backend.public_results import LibraryFile, LibraryPage
from modules.quant.backend.snapshot_import import resolve_import_path, run_staging_dir
from modules.quant.backend.work_records import WorkRecords


class _FakePlatform:
    def __init__(self, folders: dict[str, Path]):
        self._folders = folders

    async def workspace_folder(self, workspace_id: str) -> str | None:
        p = self._folders.get(workspace_id)
        return str(p) if p is not None else None


class _FakeCtx:
    def __init__(self, root: Path, folders: dict[str, Path]):
        self.root = root
        self.handoff = root / "handoff"
        self.handoff.mkdir(parents=True, exist_ok=True)
        self.platform = _FakePlatform(folders)
        self.published: list[tuple[str, dict]] = []
        self.market_calls: list[tuple[str, dict]] = []
        self.instruments_by_date: dict[tuple[str, str], list[dict]] = {}
        self.sessions_by_calendar: dict[str, list[dict]] = {}

    def publish(self, event: str, payload: dict) -> None:
        self.published.append((event, payload))

    async def hand_over(self, path: Path, name: str, *, move: bool = False) -> dict:
        import hashlib

        data = path.read_bytes()
        target = self.handoff / name
        target.write_bytes(data)
        if move:
            path.unlink(missing_ok=True)
        return {"path": str(target), "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}

    async def call(self, name: str, payload: dict, *, workspace: str | None = None) -> dict:
        self.market_calls.append((name, payload))
        if name == "market.calendar.sessions":
            cal = payload["calendarId"]
            tz = {"XSHG": "Asia/Shanghai", "XSHE": "Asia/Shanghai", "XHKG": "Asia/Hong_Kong",
                  "XNYS": "America/New_York"}.get(cal, "UTC")
            raw_rows = self.sessions_by_calendar.get(cal, [])
            sessions = [
                {
                    "date": r["date"],
                    "open": r.get("open") or r["openAt"],
                    "close": r.get("close") or r["closeAt"],
                    "breaks": r.get("breaks", []),
                    "short": r.get("short", False),
                }
                for r in raw_rows
                if (not payload.get("startDate") or r["date"] >= payload["startDate"])
                and (not payload.get("endDate") or r["date"] <= payload["endDate"])
            ]
            return {"calendarId": cal, "timezone": tz, "mode": "exchange", "evidence": "verified",
                    "sessions": sessions, "nextCursor": None}
        if name == "market.instruments.get":
            at = payload.get("at") or ""
            items = []
            for sym in payload.get("symbols") or []:
                found = self.instruments_by_date.get((at, sym)) or self.instruments_by_date.get(("", sym))
                if found is None:
                    continue
                if len(found) == 1:
                    items.append({"query": sym, "instrument": found[0]})
                else:
                    items.append({"query": sym, "candidates": found})
            return {"items": items}
        raise AssertionError(f"Unexpected call: {name}")


def test_c1_a1_anti_lookahead_history_and_cross_section_and_strict_models(tmp_path):
    """C1 / A1: 8 A-share signals at 2024-06-14T07:00:00Z -> 0 rows at 06:59:59.999Z, 8 rows at 07:00:00Z."""
    asyncio.run(_test_c1_a1(tmp_path))


async def _test_c1_a1(tmp_path):
    ws_dir = tmp_path / "ws1"
    ws_dir.mkdir()
    ctx = _FakeCtx(tmp_path / "data", {"ws1": ws_dir})
    records = WorkRecords(tmp_path / "data")
    lib = Library(ctx, records, tmp_path / "data")
    try:
        # Exactly 3 tables in SQLite.
        assert lib.store.table_names() == ["items", "refs", "versions"]

        df = pd.DataFrame({
            "date": ["2024-06-14"] * 8,
            "instrument": [f"vi2_{i:032x}" for i in range(1, 9)],
            "symbol": [f"60000{i}.SH" for i in range(1, 9)],
            "field": ["value"] * 8,
            "value": [float(i) * 0.1 for i in range(1, 9)],
            "availableAt": ["2024-06-14T07:00:00Z"] * 8,
        })
        pub = lib.publish_from_frame(
            kind="signal",
            name="cn_mom",
            values=df,
            source_kind="run",
            workspace_id="ws1",
            calendar_id="XSHG",
        )
        vid = pub["versionId"]

        # History query: end=2024-06-14 MUST NOT override asOf=06:59:59.999Z -> 0 rows!
        hist_before = await lib.read_values({
            "versionId": vid,
            "start": "2024-06-14",
            "end": "2024-06-14",
            "asOf": "2024-06-14T06:59:59.999Z",
            "format": "rows",
        })
        validated_before = LibraryPage.model_validate(hist_before)
        assert validated_before.total == 0
        assert validated_before.rows == []
        assert "state" not in validated_before.meta.model_dump()

        # History query at exact 07:00:00Z -> all 8 rows!
        hist_at = await lib.read_values({
            "versionId": vid,
            "start": "2024-06-14",
            "end": "2024-06-14",
            "asOf": "2024-06-14T07:00:00Z",
            "format": "rows",
        })
        validated_at = LibraryPage.model_validate(hist_at)
        assert validated_at.total == 8
        assert len(validated_at.rows) == 8

        # Cross-section query shares the exact same anti-lookahead boundary!
        xs_before = await lib.read_values({
            "versionId": vid,
            "date": "2024-06-14",
            "asOf": "2024-06-14T06:59:59.999Z",
            "format": "rows",
        })
        assert LibraryPage.model_validate(xs_before).total == 0

        xs_at = await lib.read_values({
            "versionId": vid,
            "date": "2024-06-14",
            "asOf": "2024-06-14T07:00:00Z",
            "format": "file",
        })
        validated_file = LibraryFile.model_validate(xs_at)
        assert validated_file.total == 8
        assert Path(validated_file.file.path).is_file()
    finally:
        lib.close()
        records.close()


def test_c1_csv_import_timing_non_trading_day_pit_and_toctou(tmp_path):
    """C1: CSV without availableAt uses market closeAt (never UTC midnight), aligns non-trading day, PIT lookup, TOCTOU conflict."""
    asyncio.run(_test_c1_csv_import(tmp_path))


async def _test_c1_csv_import(tmp_path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    ctx = _FakeCtx(tmp_path / "data", {"ws1": ws1, "ws2": ws2})
    ctx.sessions_by_calendar["XSHG"] = [
        {"date": "2024-06-13", "open": "2024-06-13T01:30:00Z", "close": "2024-06-13T07:00:00Z"},
        {"date": "2024-06-14", "open": "2024-06-14T01:30:00Z", "close": "2024-06-14T07:00:00Z"},
    ]
    # Point-in-time symbol mapping: same code maps to different listing on different dates!
    ctx.instruments_by_date[("2024-06-14", "CN:600001.SH")] = [
        {"instrumentId": "vi2_" + "1" * 32, "displaySymbol": "600001.SH", "calendarId": "XSHG", "market": "CN"}
    ]
    ctx.instruments_by_date[("2024-06-15", "CN:600001.SH")] = [
        {"instrumentId": "vi2_" + "2" * 32, "displaySymbol": "600001.SH", "calendarId": "XSHG", "market": "CN"}
    ]

    csv_file = ws1 / "signals.csv"
    csv_file.write_text("date,symbol,score\n2024-06-14,600001.SH,1.25\n2024-06-15,600001.SH,0.75\n", encoding="utf-8")

    records = WorkRecords(tmp_path / "data")
    lib = Library(ctx, records, tmp_path / "data")
    try:
        # Non-trading day (2024-06-15 Saturday) with nonTradingDay='error' raises invalid_input.
        with pytest.raises(ContractError) as exc_err:
            await lib.preview_import(
                {
                    "filePath": str(csv_file),
                    "kind": "signal",
                    "columns": {"date": "date", "symbol": "symbol", "value": "score"},
                    "marketHint": "CN",
                    "timingRule": "closeAt",
                    "nonTradingDay": "error",
                },
                workspace_id="ws1",
            )
        assert exc_err.value.code == "invalid_input"

        # With nonTradingDay='previous_close', preview succeeds & calls PIT lookup with row dates.
        prev = await lib.preview_import(
            {
                "filePath": str(csv_file),
                "kind": "signal",
                "columns": {"date": "date", "symbol": "symbol", "value": "score"},
                "marketHint": "CN",
                "timingRule": "closeAt",
                "nonTradingDay": "previous_close",
            },
            workspace_id="ws1",
        )
        assert prev["counts"]["nonTradingAligned"] == 1
        pit_ats = {p["at"] for name, p in ctx.market_calls if name == "market.instruments.get"}
        assert {"2024-06-14", "2024-06-15"} <= pit_ats

        # Anti-TOCTOU #1: cross-workspace publish with previewId -> conflict!
        with pytest.raises(ContractError) as cross_ws:
            await lib.publish_from_import(
                {"source": "from_import", "previewId": prev["previewId"], "name": "steal"},
                workspace_id="ws2",
            )
        assert cross_ws.value.code == "conflict"

        # Anti-TOCTOU #2: file mutation after preview -> conflict!
        csv_file.write_text("date,symbol,score\n2024-06-14,600001.SH,9.99\n2024-06-15,600001.SH,0.75\n", encoding="utf-8")
        with pytest.raises(ContractError) as mutated:
            await lib.publish_from_import(
                {"source": "from_import", "previewId": prev["previewId"], "name": "mutated"},
                workspace_id="ws1",
            )
        assert mutated.value.code == "conflict"

        # Re-preview & publish -> verify availableAt is 07:00:00Z (NEVER 00:00:00Z UTC midnight!) & PIT IDs kept!
        prev2 = await lib.preview_import(
            {
                "filePath": str(csv_file),
                "kind": "signal",
                "columns": {"date": "date", "symbol": "symbol", "value": "score"},
                "marketHint": "CN",
                "timingRule": "closeAt",
                "nonTradingDay": "previous_close",
            },
            workspace_id="ws1",
        )
        pub = await lib.publish_from_import(
            {"source": "from_import", "previewId": prev2["previewId"], "name": "ext_cn_sig"},
            workspace_id="ws1",
        )
        frame = lib.store.read_values_frame(pub["versionId"])
        assert len(frame) == 2
        assert all(ts == pd.Timestamp("2024-06-14T07:00:00Z") for ts in frame["availableAt"])
        assert set(frame["instrument"]) == {"vi2_" + "1" * 32, "vi2_" + "2" * 32}

        # Strategy returns import requires currency, calendarId, netOfCost, and NO symbol column.
        ret_csv = ws1 / "strat_returns.csv"
        ret_csv.write_text("date,ret\n2024-06-13,0.01\n2024-06-14,-0.005\n", encoding="utf-8")
        with pytest.raises(ContractError) as missing_meta:
            await lib.preview_import(
                {"filePath": str(ret_csv), "kind": "strategy_returns", "columns": {"date": "date", "value": "ret"}},
                workspace_id="ws1",
            )
        assert missing_meta.value.code == "invalid_input"

        pub_ret = await lib.publish_from_import(
            {
                "source": "from_import",
                "filePath": str(ret_csv),
                "kind": "strategy_returns",
                "columns": {"date": "date", "value": "ret"},
                "currency": "CNY",
                "calendarId": "XSHG",
                "netOfCost": True,
                "timingRule": "openAt",
                "name": "ext_strat_ret",
            },
            workspace_id="ws1",
        )
        ver = lib.store.get_version(pub_ret["versionId"])
        assert ver["currency"] == "CNY" and ver["calendarId"] == "XSHG" and ver["netOfCost"] is True
        ret_frame = lib.store.read_values_frame(pub_ret["versionId"])
        assert list(ret_frame["availableAt"]) == [
            pd.Timestamp("2024-06-13T01:30:00Z"),
            pd.Timestamp("2024-06-14T01:30:00Z"),
        ]
    finally:
        lib.close()
        records.close()


def test_c11_import_workspace_boundary_symlink_escape_and_notebook_staging(tmp_path, monkeypatch):
    """C11: Workspace boundary rejects outside files, escaping symlinks, and TALYX_DATA_DIR; allows per-run Notebook staging."""
    ws = tmp_path / "workspace"
    outside = tmp_path / "outside"
    data_dir = tmp_path / "module-data"
    talyx_data = tmp_path / "talyx-data"
    for d in (ws, outside, data_dir, talyx_data):
        d.mkdir()
    monkeypatch.setenv("TALYX_DATA_DIR", str(talyx_data))

    inside_csv = ws / "ok.csv"
    inside_csv.write_text("date,value\n2024-01-02,1.0\n", encoding="utf-8")
    outside_csv = outside / "secret.csv"
    outside_csv.write_text("date,value\n2024-01-02,2.0\n", encoding="utf-8")
    talyx_csv = talyx_data / "private.csv"
    talyx_csv.write_text("date,value\n2024-01-02,3.0\n", encoding="utf-8")

    # Inside workspace -> allowed
    resolved, is_staging = resolve_import_path(str(inside_csv), workspace_root=ws, data_dir=data_dir)
    assert resolved == inside_csv.resolve() and not is_staging

    # Outside workspace -> permission_denied
    with pytest.raises(ContractError) as err_out:
        resolve_import_path(str(outside_csv), workspace_root=ws, data_dir=data_dir)
    assert err_out.value.code == "permission_denied"

    # Inside TALYX_DATA_DIR -> permission_denied
    with pytest.raises(ContractError) as err_talyx:
        resolve_import_path(str(talyx_csv), workspace_root=ws, data_dir=data_dir)
    assert err_talyx.value.code == "permission_denied"

    # Escaping symlink inside workspace -> permission_denied (skip cleanly if OS blocks symlink creation)
    link_path = ws / "escape.csv"
    try:
        os.symlink(outside_csv, link_path)
    except OSError:
        link_path = None
    if link_path is not None:
        with pytest.raises(ContractError) as err_sym:
            resolve_import_path(str(link_path), workspace_root=ws, data_dir=data_dir)
        assert err_sym.value.code == "permission_denied"

    # Notebook run_token per-run private staging directory -> allowed ONLY for that run_id!
    call = SimpleNamespace(caller=SimpleNamespace(run={"id": "nb-run-42"}))
    staging_dir = run_staging_dir(data_dir, call)
    assert staging_dir == data_dir / "run-staging" / "nb-run-42"
    staging_dir.mkdir(parents=True)
    staged_pq = staging_dir / "temp.parquet"
    pd.DataFrame({"date": ["2024-01-02"], "value": [1.0]}).to_parquet(staged_pq)

    resolved_s, is_s = resolve_import_path(
        str(staged_pq), workspace_root=ws, data_dir=data_dir, run_staging_root=staging_dir
    )
    assert resolved_s == staged_pq.resolve() and is_s is True

    # Another run's staging dir is denied!
    other_call = SimpleNamespace(caller=SimpleNamespace(run={"id": "nb-run-99"}))
    other_staging = run_staging_dir(data_dir, other_call)
    with pytest.raises(ContractError) as err_other:
        resolve_import_path(
            str(staged_pq), workspace_root=ws, data_dir=data_dir, run_staging_root=other_staging
        )
    assert err_other.value.code == "permission_denied"

    # Controlled desktop-session route allows outside-workspace file.
    resolved_desk, is_desk = resolve_import_path(
        str(outside_csv), workspace_root=ws, data_dir=data_dir, allow_outside_workspace=True
    )
    assert resolved_desk == outside_csv.resolve() and not is_desk
