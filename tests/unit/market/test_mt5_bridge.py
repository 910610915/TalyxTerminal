"""Unit tests for the MT5 cross-platform MQL5 background service bridge (Wave 2A-3)."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import sqlite3
import struct
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pyarrow.parquet as pq
import pytest
from talyx_sdk.migration import PostImportContext

from modules.market.backend import entry
from modules.market.backend import migration as market_migration
from modules.market.backend import models as m
from modules.market.backend.app import Market
from modules.market.backend.common import NS, MarketError
from modules.market.backend.source_settings import FILE as SOURCE_SETTINGS_FILE
from modules.market.backend.source_settings import SourceSettings
from modules.market.backend.sources.base import Target
from modules.market.backend.sources.mt5 import Mt5Source, _is_valid_terminal_path
from modules.market.backend.sources.mt5_service_client import (
    BRIDGE_PROTOCOL_VERSION,
    BRIDGE_ROOT_NAME,
    BRIDGE_SERVICE_FILENAME,
    HEARTBEAT_STALE_MS,
    LIVE_SUB_TTL_MS,
    RATES_DTYPE,
    TICKS_QUOTE_DTYPE,
    TICKS_TRADE_DTYPE,
    TXB1_HEADER_SIZE,
    TXB1_HEADER_STRUCT,
    TXB1_KIND_RATES,
    TXB1_KIND_TICKS_QUOTE,
    TXB1_KIND_TICKS_TRADE,
    TXB1_MAGIC,
    _BridgeServiceClient,
    _parse_heartbeat,
    bundled_bridge_ex5_path,
    compute_terminal_hash,
    discover_macos_terminals,
    file_sha256,
    find_running_macos_terminal_pid,
    inspect_bridge_status,
    install_bridge_plugin,
    locate_bridge_dir,
    normalize_terminal_data_path,
    read_txb1_file,
    resolve_terminal_layout,
    write_txb1_file,
)


def _run(coro):
    return asyncio.run(coro)


def _write_json_short(path: Path, payload: dict) -> None:
    """Compact atomic JSON write matching MQL5's ``.tmp`` suffix (stays well below Windows MAX_PATH)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    os.replace(tmp, path)


def _make_macos_wine_env(
    tmp_path: Path,
    *,
    app_name: str = "MetaTrader 5.app",
    bundle_id: str = "net.metaquotes.wine.m",
    install_folders: tuple[str, ...] = ("MetaTrader 5",),
    create_origin: bool = True,
) -> dict[str, Path]:
    home = tmp_path / "h"
    apps = tmp_path / "A"
    support = tmp_path / "S"
    app_dir = apps / app_name
    (app_dir / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
    with (app_dir / "Contents" / "Info.plist").open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleName": app_dir.stem}, fh)

    wine = support / bundle_id
    user_term_root = wine / "drive_c" / "users" / "u" / "AppData" / "Roaming" / "MetaQuotes" / "Terminal"
    common_files = user_term_root / "Common" / "Files"
    common_files.mkdir(parents=True, exist_ok=True)

    exes: list[Path] = []
    data_dirs: list[Path] = []
    for idx, folder in enumerate(install_folders):
        inst = wine / "drive_c" / "Program Files" / folder
        inst.mkdir(parents=True, exist_ok=True)
        exe = inst / "terminal64.exe"
        exe.write_bytes(b"MZ")
        exes.append(exe)
        if create_origin:
            data_hash = f"T{idx + 1:015X}"
            ddir = user_term_root / data_hash
            (ddir / "MQL5" / "Services").mkdir(parents=True, exist_ok=True)
            # MetaQuotes writes origin.txt in UTF-16LE with BOM
            (ddir / "origin.txt").write_bytes((f"C:\\Program Files\\{folder}\r\n").encode("utf-16"))
            data_dirs.append(ddir)

    return {
        "home": home,
        "apps": apps,
        "support": support,
        "app": app_dir,
        "wine": wine,
        "common_files": common_files,
        "exe0": exes[0],
        "exes": exes,
        "data_dirs": data_dirs,
    }


def _write_heartbeat(
    bridge_dir: Path,
    *,
    terminal_hash: str,
    data_path: str,
    timestamp_ms: int,
    protocol_version: int = BRIDGE_PROTOCOL_VERSION,
    connected: bool = True,
    server: str = "MetaQuotes-Demo",
    login: int = 50123456,
    maxbars: int = 100000,
    instance_id: str = "",
    busy: bool = False,
    busy_op: str = "",
    busy_req_id: str = "",
) -> Path:
    bridge_dir.mkdir(parents=True, exist_ok=True)
    hb_path = bridge_dir / "heartbeat.json"
    payload = {
        "protocolVersion": protocol_version,
        "terminalHash": terminal_hash,
        "dataPath": data_path,
        "installPath": "C:\\Program Files\\MetaTrader 5",
        "company": "MetaQuotes Ltd.",
        "name": "MetaTrader 5",
        "build": 4620,
        "maxbars": maxbars,
        "server": server,
        "login": login,
        "currency": "USD",
        "leverage": 100,
        "accountCompany": "MetaQuotes Ltd.",
        "tradeMode": 0,
        "tradeAllowed": True,
        "connected": connected,
        "timestampMs": timestamp_ms,
        "serverTimeSec": timestamp_ms // 1000 + 7200,
        "utcOffsetSeconds": 7200,
    }
    if instance_id:
        payload["instanceId"] = instance_id
    if busy or busy_op or busy_req_id:
        payload["busy"] = busy
        payload["busyOp"] = busy_op
        payload["busyReqId"] = busy_req_id
    _write_json_short(hb_path, payload)
    return hb_path


# ── 1. Binary v1 (TXB1) parser, bounds checks, and Parquet schema equivalence ─


def test_txb1_binary_v1_roundtrip_and_strict_validation(tmp_path: Path):
    assert TXB1_HEADER_SIZE == 16
    assert RATES_DTYPE.itemsize == 64
    assert TICKS_QUOTE_DTYPE.itemsize == 32
    assert TICKS_TRADE_DTYPE.itemsize == 32

    # Kind 1: rates
    rates = np.zeros(2, dtype=RATES_DTYPE)
    rates[0] = (1704067200, 1.101, 1.105, 1.100, 1.104, 123.0, 456.5, 12, 0)
    rates[1] = (1704067260, 1.104, 1.108, 1.103, 1.107, 88.0, 0.0, 9, 0)
    rates_path = tmp_path / "rates.bin"
    write_txb1_file(rates_path, TXB1_KIND_RATES, rates)
    assert rates_path.stat().st_size == 16 + 2 * 64
    kind, parsed_rates = read_txb1_file(rates_path, expected_kind=TXB1_KIND_RATES)
    assert kind == TXB1_KIND_RATES
    assert np.array_equal(parsed_rates, rates)

    # Kind 2: ticks_quote
    q_ticks = np.zeros(3, dtype=TICKS_QUOTE_DTYPE)
    q_ticks[0] = (1704067200123, 1.1010, 1.1012, 6, 0)
    q_ticks[1] = (1704067200456, 1.1011, 1.1013, 6, 0)
    q_ticks[2] = (1704067200999, 1.1009, 1.1011, 2, 0)
    q_path = tmp_path / "q.bin"
    write_txb1_file(q_path, TXB1_KIND_TICKS_QUOTE, q_ticks)
    assert q_path.stat().st_size == 16 + 3 * 32
    kind, parsed_q = read_txb1_file(q_path, expected_kind=TXB1_KIND_TICKS_QUOTE)
    assert kind == TXB1_KIND_TICKS_QUOTE
    assert np.array_equal(parsed_q, q_ticks)

    # Kind 3: ticks_trade
    t_ticks = np.zeros(2, dtype=TICKS_TRADE_DTYPE)
    t_ticks[0] = (1704067201000, 2650.5, 3.25, 0x20, 0)
    t_ticks[1] = (1704067201250, 2650.25, 1.5, 0x40, 0)
    t_path = tmp_path / "t.bin"
    write_txb1_file(t_path, TXB1_KIND_TICKS_TRADE, t_ticks)
    assert t_path.stat().st_size == 16 + 2 * 32
    kind, parsed_t = read_txb1_file(t_path, expected_kind=TXB1_KIND_TICKS_TRADE)
    assert kind == TXB1_KIND_TICKS_TRADE
    assert np.array_equal(parsed_t, t_ticks)

    # Empty count == 0
    empty_path = tmp_path / "empty.bin"
    write_txb1_file(empty_path, TXB1_KIND_RATES, np.empty(0, dtype=RATES_DTYPE))
    assert empty_path.stat().st_size == 16
    kind, empty_arr = read_txb1_file(empty_path, expected_kind=TXB1_KIND_RATES)
    assert kind == TXB1_KIND_RATES and len(empty_arr) == 0

    # Corrupt magic rejected
    bad_magic = tmp_path / "bad_magic.bin"
    bad_magic.write_bytes(TXB1_HEADER_STRUCT.pack(b"NOPE", 1, 0, 0))
    with pytest.raises(MarketError) as exc:
        read_txb1_file(bad_magic)
    assert exc.value.code == "source_unavailable"

    # Non-zero flags rejected
    bad_flags = tmp_path / "bad_flags.bin"
    bad_flags.write_bytes(TXB1_HEADER_STRUCT.pack(TXB1_MAGIC, 1, 7, 0))
    with pytest.raises(MarketError):
        read_txb1_file(bad_flags)

    # Unknown kind rejected
    bad_kind = tmp_path / "bad_kind.bin"
    bad_kind.write_bytes(TXB1_HEADER_STRUCT.pack(TXB1_MAGIC, 99, 0, 0))
    with pytest.raises(MarketError):
        read_txb1_file(bad_kind)

    # Expected kind mismatch rejected
    with pytest.raises(MarketError):
        read_txb1_file(rates_path, expected_kind=TXB1_KIND_TICKS_QUOTE)

    # Truncated header rejected
    trunc_hdr = tmp_path / "trunc_hdr.bin"
    trunc_hdr.write_bytes(b"TXB1\x01\x00")
    with pytest.raises(MarketError):
        read_txb1_file(trunc_hdr)

    # Truncated body rejected
    trunc_body = tmp_path / "trunc_body.bin"
    trunc_body.write_bytes(rates_path.read_bytes()[:-4])
    with pytest.raises(MarketError):
        read_txb1_file(trunc_body)

    # Trailing garbage rejected
    extra_body = tmp_path / "extra_body.bin"
    extra_body.write_bytes(rates_path.read_bytes() + b"\x00")
    with pytest.raises(MarketError):
        read_txb1_file(extra_body)

    # Absurd row count rejected before allocating
    huge_cnt = tmp_path / "huge_cnt.bin"
    huge_cnt.write_bytes(struct.pack("<4sHHQ", TXB1_MAGIC, 2, 0, 999_999_999))
    with pytest.raises(MarketError):
        read_txb1_file(huge_cnt)


def test_bridge_binary_to_parquet_equivalence_and_bin_cleanup(tmp_path: Path):
    resp_dir = tmp_path / "resp"
    out_dir = tmp_path / "parquet_out"
    resp_dir.mkdir(parents=True, exist_ok=True)

    # Quote ticks -> Parquet matches mt5_worker.py schema (int64, float64, float64, int32) and unlinks .bin
    q_rows = np.zeros(2, dtype=TICKS_QUOTE_DTYPE)
    q_rows[0] = (1704067200100, 1.0950, 1.0952, 6, 0)
    q_rows[1] = (1704067200900, 1.0955, 1.0958, 2, 0)
    q_bin = resp_dir / "req_q.bin"
    write_txb1_file(q_bin, TXB1_KIND_TICKS_QUOTE, q_rows)

    res_q = _BridgeServiceClient._decode_binary_reply(
        resp_dir,
        "ticks_range",
        {"binFile": "req_q.bin", "kind": TXB1_KIND_TICKS_QUOTE, "count": 2},
        out_dir=str(out_dir),
    )
    assert not q_bin.exists(), ".bin file must be deleted immediately after Parquet conversion"
    assert res_q["rows"] == 2 and res_q["parquetPath"]
    pq_q = pq.read_table(res_q["parquetPath"])
    assert pq_q.column_names == ["time_msc", "bid", "ask", "flags"]
    assert str(pq_q.schema.field("time_msc").type) == "int64"
    assert str(pq_q.schema.field("bid").type) == "double"
    assert str(pq_q.schema.field("ask").type) == "double"
    assert str(pq_q.schema.field("flags").type) == "int32"
    assert pq_q.column("time_msc").to_pylist() == [1704067200100, 1704067200900]
    assert pq_q.column("bid").to_pylist() == pytest.approx([1.0950, 1.0955])

    # Trade ticks -> Parquet matches mt5_worker.py schema (int64, float64, float64, int32) and unlinks .bin
    t_rows = np.zeros(2, dtype=TICKS_TRADE_DTYPE)
    t_rows[0] = (1704067205100, 2600.25, 4.5, 0x20, 0)
    t_rows[1] = (1704067205400, 2600.00, 1.25, 0x40, 0)
    t_bin = resp_dir / "req_t.bin"
    write_txb1_file(t_bin, TXB1_KIND_TICKS_TRADE, t_rows)

    res_t = _BridgeServiceClient._decode_binary_reply(
        resp_dir,
        "trades_range",
        {"binFile": "req_t.bin", "kind": TXB1_KIND_TICKS_TRADE, "count": 2},
        out_dir=str(out_dir),
    )
    assert not t_bin.exists()
    assert res_t["rows"] == 2 and res_t["parquetPath"]
    pq_t = pq.read_table(res_t["parquetPath"])
    assert pq_t.column_names == ["time_msc", "last", "volume", "flags"]
    assert str(pq_t.schema.field("time_msc").type) == "int64"
    assert str(pq_t.schema.field("last").type) == "double"
    assert str(pq_t.schema.field("volume").type) == "double"
    assert str(pq_t.schema.field("flags").type) == "int32"
    assert pq_t.column("volume").to_pylist() == pytest.approx([4.5, 1.25])


# ── 2. Heartbeat 3s offline threshold, protocol mismatch, live_sub, isolation ─


def test_bridge_heartbeat_threshold_protocol_mismatch_and_multi_terminal_isolation(tmp_path: Path):
    env = _make_macos_wine_env(tmp_path, install_folders=("BrokerA", "BrokerB"))
    exe_a, exe_b = env["exes"]
    ddir_a, ddir_b = env["data_dirs"]

    # Deterministic hash matches Wine Windows-side TERMINAL_DATA_PATH identically!
    win_data_a = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir_a.name}"
    win_data_b = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir_b.name}"
    hash_a = compute_terminal_hash(ddir_a)
    hash_b = compute_terminal_hash(ddir_b)
    assert hash_a == compute_terminal_hash(win_data_a)
    assert hash_b == compute_terminal_hash(win_data_b)
    assert len(hash_a) == 16 and hash_a != hash_b
    assert normalize_terminal_data_path(ddir_a) == normalize_terminal_data_path(win_data_a)

    bridge_a = env["common_files"] / BRIDGE_ROOT_NAME / hash_a
    bridge_b = env["common_files"] / BRIDGE_ROOT_NAME / hash_b
    assert bridge_a != bridge_b
    now_ms = 1_750_000_000_000

    # Terminal A has fresh heartbeat; Terminal B has NO heartbeat -> strict isolation!
    _write_heartbeat(bridge_a, terminal_hash=hash_a, data_path=win_data_a, timestamp_ms=now_ms - 500, server="BrokerA-Live")
    st_a, hb_a = inspect_bridge_status(
        "service", str(exe_a), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"], now_ms=now_ms,
    )
    st_b, hb_b = inspect_bridge_status(
        "service", str(exe_b), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"], now_ms=now_ms,
    )
    assert st_a["running"] is True and hb_a is not None and hb_a.server == "BrokerA-Live"
    assert st_b["running"] is False and hb_b is None

    # Exact 3,000ms threshold: 3,000ms is fresh, 3,001ms is offline!
    _write_heartbeat(bridge_a, terminal_hash=hash_a, data_path=win_data_a, timestamp_ms=now_ms - HEARTBEAT_STALE_MS)
    st_at_limit, _ = inspect_bridge_status(
        "service", str(exe_a), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"], now_ms=now_ms,
    )
    assert st_at_limit["running"] is True

    _write_heartbeat(bridge_a, terminal_hash=hash_a, data_path=win_data_a, timestamp_ms=now_ms - HEARTBEAT_STALE_MS - 1)
    st_stale, _ = inspect_bridge_status(
        "service", str(exe_a), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"], now_ms=now_ms,
    )
    assert st_stale["running"] is False

    # Stale heartbeat raises local_program_off when MT5 not running, or source_unavailable when MT5 is running
    clock = [now_ms]
    pid_state = [None]
    client = _BridgeServiceClient(
        platform="darwin",
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
        now_ms_fn=lambda: clock[0],
        pid_finder=lambda _p: pid_state[0],
    )
    with pytest.raises(MarketError) as exc_off:
        _run(client.call("connect", path=str(exe_a)))
    assert exc_off.value.code == "local_program_off"

    pid_state[0] = 4242
    with pytest.raises(MarketError) as exc_uninstalled:
        _run(client.call("connect", path=str(exe_a)))
    assert exc_uninstalled.value.code == "source_unavailable"
    assert exc_uninstalled.value.details["reason"] == "bridge_not_installed"

    # Install plugin -> still stale heartbeat -> bridge_not_running
    install_bridge_plugin(
        str(exe_a), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    with pytest.raises(MarketError) as exc_stopped:
        _run(client.call("connect", path=str(exe_a)))
    assert exc_stopped.value.code == "source_unavailable"
    assert exc_stopped.value.details["reason"] == "bridge_not_running"

    # Protocol version mismatch -> source_unavailable + needsUpdate == True
    _write_heartbeat(
        bridge_a, terminal_hash=hash_a, data_path=win_data_a,
        timestamp_ms=now_ms - 100, protocol_version=BRIDGE_PROTOCOL_VERSION + 1,
    )
    st_mismatch, _ = inspect_bridge_status(
        "service", str(exe_a), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"], now_ms=now_ms,
    )
    assert st_mismatch["running"] is True
    assert st_mismatch["needsUpdate"] is True
    assert st_mismatch["protocolVersion"] == BRIDGE_PROTOCOL_VERSION + 1
    assert st_mismatch["expectedProtocolVersion"] == BRIDGE_PROTOCOL_VERSION

    with pytest.raises(MarketError) as exc_proto:
        _run(client.call("connect", path=str(exe_a)))
    assert exc_proto.value.code == "source_unavailable"
    assert exc_proto.value.details["reason"] == "bridge_protocol_mismatch"


def test_bridge_live_subscription_ttl_fast_path_and_broker_switch(tmp_path: Path):
    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    ddir = env["data_dirs"][0]
    thash = compute_terminal_hash(ddir)
    win_data = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir.name}"
    bridge_dir = env["common_files"] / BRIDGE_ROOT_NAME / thash

    clock = [1_750_000_000_000]
    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="Broker1-Demo",
        login=111,
        instance_id="inst-a",
    )

    client = _BridgeServiceClient(
        platform="darwin",
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
        now_ms_fn=lambda: clock[0],
        pid_finder=lambda _p: 9999,
    )

    # Write live_sub.json via _refresh_live_subscription and verify sessionId + 10s TTL
    seq1 = client._refresh_live_subscription(bridge_dir, ["EURUSD", "XAUUSD"])
    sub_doc = json.loads((bridge_dir / "live_sub.json").read_text(encoding="utf-8"))
    assert sub_doc["sessionId"] == client._session_id
    assert sub_doc["seq"] == seq1
    assert sub_doc["symbols"] == ["EURUSD", "XAUUSD"]
    assert sub_doc["expiresAtMs"] - sub_doc["updatedAtMs"] == LIVE_SUB_TTL_MS

    # Simulate MQL5 service writing live_ticks.bin + live_ticks.json for seq1 with sessionId/instanceId/server/login
    live_rows = np.zeros(2, dtype=TICKS_QUOTE_DTYPE)
    live_rows[0] = (1750000000500, 1.0850, 1.0852, 6, 0)
    live_rows[1] = (1750000000600, 2620.1, 2620.5, 6, 0)
    write_txb1_file(bridge_dir / "live_ticks.bin", TXB1_KIND_TICKS_QUOTE, live_rows)
    _write_json_short(
        bridge_dir / "live_ticks.json",
        {
            "protocolVersion": BRIDGE_PROTOCOL_VERSION,
            "instanceId": "inst-a",
            "sessionId": client._session_id,
            "server": "Broker1-Demo",
            "login": 111,
            "seq": seq1,
            "updatedAtMs": clock[0],
            "connected": True,
            "symbols": ["EURUSD", "XAUUSD"],
            "present": [True, True],
            "last": [0.0, 2620.3],
            "volume": [0.0, 2.0],
        },
    )

    # ticks_last hits fast-path without writing ANY request file to req/!
    res = _run(client.call("ticks_last", path=str(app), symbols=["EURUSD", "XAUUSD"]))
    assert res["connected"] is True
    assert res["ticks"]["EURUSD"]["bid"] == pytest.approx(1.0850)
    assert res["ticks"]["XAUUSD"]["last"] == pytest.approx(2620.3)
    assert not (bridge_dir / "req").exists() or not list((bridge_dir / "req").glob("*.json"))

    # A brand-new client session (restarted Market) rejects prior session's live_ticks.json even at seq == 1!
    restarted_client = _BridgeServiceClient(
        platform="darwin",
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
        now_ms_fn=lambda: clock[0],
        pid_finder=lambda _p: 9999,
    )
    assert restarted_client._session_id != client._session_id
    _, _, hb_cur, _ = restarted_client._require_online_bridge(str(app))
    assert restarted_client._try_read_live_ticks(bridge_dir, seq1, ["EURUSD", "XAUUSD"], hb_cur) is None

    # Quiet market (>10s / 60s with NO price change and unchanged live_ticks.json updatedAtMs):
    # as long as heartbeat stays fresh and live_sub.json is refreshed within TTL, fast path succeeds with ZERO RPCs!
    for _ in range(15):
        clock[0] += 4_000
        _write_heartbeat(
            bridge_dir,
            terminal_hash=thash,
            data_path=win_data,
            timestamp_ms=clock[0],
            server="Broker1-Demo",
            login=111,
            instance_id="inst-a",
        )
        quiet_res = _run(client.call("ticks_last", path=str(app), symbols=["EURUSD", "XAUUSD"]))
        assert quiet_res["connected"] is True
        assert quiet_res["ticks"]["EURUSD"]["time_msc"] == 1750000000500
    assert not (bridge_dir / "req").exists() or not list((bridge_dir / "req").glob("*.json"))
    sub_doc_quiet = json.loads((bridge_dir / "live_sub.json").read_text(encoding="utf-8"))
    assert sub_doc_quiet["seq"] == seq1
    assert sub_doc_quiet["expiresAtMs"] == clock[0] + LIVE_SUB_TTL_MS

    # Stale heartbeat, restarted bridge instanceId, wrong server, or wrong login are all rejected by _try_read_live_ticks
    _, _, hb_client, _ = client._require_online_bridge(str(app))
    stale_hb = _parse_heartbeat(bridge_dir, now_ms=clock[0] + HEARTBEAT_STALE_MS + 1)
    assert stale_hb is not None and stale_hb.fresh is False
    assert client._try_read_live_ticks(bridge_dir, seq1, ["EURUSD", "XAUUSD"], stale_hb) is None

    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="Broker1-Demo",
        login=111,
        instance_id="inst-restarted",
    )
    restarted_hb = _parse_heartbeat(bridge_dir, now_ms=clock[0])
    assert restarted_hb is not None
    assert client._try_read_live_ticks(bridge_dir, seq1, ["EURUSD", "XAUUSD"], restarted_hb) is None

    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="OtherBroker",
        login=111,
        instance_id="inst-a",
    )
    wrong_srv_hb = _parse_heartbeat(bridge_dir, now_ms=clock[0])
    assert wrong_srv_hb is not None
    assert client._try_read_live_ticks(bridge_dir, seq1, ["EURUSD", "XAUUSD"], wrong_srv_hb) is None

    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="Broker1-Demo",
        login=999,
        instance_id="inst-a",
    )
    wrong_login_hb = _parse_heartbeat(bridge_dir, now_ms=clock[0])
    assert wrong_login_hb is not None
    assert client._try_read_live_ticks(bridge_dir, seq1, ["EURUSD", "XAUUSD"], wrong_login_hb) is None

    # Restore original heartbeat
    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="Broker1-Demo",
        login=111,
        instance_id="inst-a",
    )

    # Polling pause >= LIVE_SUB_TTL_MS bumps seq so pre-gap live_ticks.json cannot be reused before bridge refreshes
    clock[0] += LIVE_SUB_TTL_MS + 100
    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=clock[0],
        server="Broker1-Demo",
        login=111,
        instance_id="inst-a",
    )
    _, _, hb_after_gap, _ = client._require_online_bridge(str(app))
    seq_after_gap = client._refresh_live_subscription(bridge_dir, ["EURUSD", "XAUUSD"], hb=hb_after_gap)
    assert seq_after_gap == seq1 + 1
    assert client._try_read_live_ticks(bridge_dir, seq_after_gap, ["EURUSD", "XAUUSD"], hb_after_gap) is None

    # Shrinking subscription in the SAME second increments seq and updates live_sub.json cleanly
    seq2 = client._refresh_live_subscription(bridge_dir, ["EURUSD"], hb=hb_after_gap)
    assert seq2 == seq_after_gap + 1
    sub_doc3 = json.loads((bridge_dir / "live_sub.json").read_text(encoding="utf-8"))
    assert sub_doc3["seq"] == seq2
    assert sub_doc3["symbols"] == ["EURUSD"]
    # Old 2-symbol live_ticks.json (seq1) is rejected for shrunk 1-symbol seq2
    assert client._try_read_live_ticks(bridge_dir, seq2, ["EURUSD"], hb_after_gap) is None

    # Broker switch (new server + login) resets live subscription cache and unlinks live_sub.json, live_ticks.json & .bin!
    clock[0] += 500
    _write_heartbeat(bridge_dir, terminal_hash=thash, data_path=win_data, timestamp_ms=clock[0], server="Broker2-Live", login=222)
    assert client.peek_active_account(str(app)) == ("Broker2-Live", 222)
    client._require_online_bridge(str(app))
    assert bridge_dir not in client._sub_state
    assert not (bridge_dir / "live_sub.json").exists()
    assert not (bridge_dir / "live_ticks.json").exists()
    assert not (bridge_dir / "live_ticks.bin").exists()

    # Disconnected broker immediately returns connected=False without waiting for RPC
    _write_heartbeat(bridge_dir, terminal_hash=thash, data_path=win_data, timestamp_ms=clock[0], server="Broker2-Live", login=222, connected=False)
    res_disc = _run(client.call("ticks_last", path=str(app), symbols=["EURUSD"]))
    assert res_disc == {"ticks": {}, "connected": False}

    _run(client.close())
    assert not (bridge_dir / "live_sub.json").exists()


def test_bridge_end_to_end_rpc_all_ops_with_mt5_source(tmp_path: Path):
    """Run all 8 RPC operations end-to-end through _BridgeServiceClient + Mt5Source."""
    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    ddir = env["data_dirs"][0]
    thash = compute_terminal_hash(ddir)
    win_data = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir.name}"
    bridge_dir = env["common_files"] / BRIDGE_ROOT_NAME / thash
    req_dir = bridge_dir / "req"
    resp_dir = bridge_dir / "resp"
    req_dir.mkdir(parents=True, exist_ok=True)
    resp_dir.mkdir(parents=True, exist_ok=True)

    now_ms = 1_750_000_000_000
    _write_heartbeat(bridge_dir, terminal_hash=thash, data_path=win_data, timestamp_ms=now_ms, server="BridgeDemo", login=777)

    async def scenario():
        stop_evt = asyncio.Event()
        seen_ops: list[str] = []

        async def mock_mql5_service():
            while not stop_evt.is_set():
                for rf in sorted(req_dir.glob("*.json")):
                    req = json.loads(rf.read_text(encoding="utf-8"))
                    rf.unlink(missing_ok=True)
                    rid = req["id"]
                    op = req["op"]
                    seen_ops.append(op)
                    if op == "connect":
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid,
                                "ok": True,
                                "result": {
                                    "terminal": {"name": "MetaTrader 5", "maxbars": 100000, "connected": True, "tradeAllowed": True},
                                    "account": {"server": "BridgeDemo", "login": 777, "currency": "USD", "leverage": 100},
                                },
                            },
                        )
                    elif op == "symbols":
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid,
                                "ok": True,
                                "result": {
                                    "terminal": {"name": "MetaTrader 5", "maxbars": 100000, "connected": True},
                                    "account": {"server": "BridgeDemo", "login": 777, "currency": "USD", "leverage": 100},
                                    "symbols": [
                                        {
                                            "name": "EURUSD", "path": "Forex\\EURUSD", "description": "Euro vs US Dollar",
                                            "digits": 5, "point": 0.00001, "contractSize": 100000.0, "chartMode": 0,
                                        },
                                        {
                                            "name": "FUTEX", "path": "Futures\\FUTEX", "description": "Exchange Future",
                                            "digits": 2, "point": 0.01, "contractSize": 10.0, "chartMode": 1,
                                        },
                                    ],
                                },
                            },
                        )
                    elif op in ("rates_range", "rates_last"):
                        arr = np.zeros(1, dtype=RATES_DTYPE)
                        arr[0] = (1749999900, 1.100, 1.102, 1.099, 1.101, 42.0, 0.0, 8, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_RATES, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 1, "count": 1, "point": 0.00001, "connected": True},
                        )
                    elif op == "ticks_range":
                        arr = np.zeros(2, dtype=TICKS_QUOTE_DTYPE)
                        arr[0] = (1749999900100, 1.1001, 1.1003, 6, 0)
                        arr[1] = (1749999900500, 1.1002, 1.1004, 6, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_QUOTE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 2, "count": 2},
                        )
                    elif op in ("trades_range", "ticks_from"):
                        arr = np.zeros(1, dtype=TICKS_TRADE_DTYPE)
                        arr[0] = (1749999900200, 5000.5, 2.0, 0x20, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_TRADE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 3, "count": 1, "connected": True},
                        )
                    elif op == "ticks_last":
                        arr = np.zeros(1, dtype=TICKS_QUOTE_DTYPE)
                        arr[0] = (1749999900900, 1.1005, 1.1007, 6, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_QUOTE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 2, "count": 1,
                                "symbols": req["symbols"], "present": [True], "last": [0.0], "volume": [0.0], "connected": True,
                            },
                        )
                await asyncio.sleep(0.003)

        svc_task = asyncio.create_task(mock_mql5_service())
        client = _BridgeServiceClient(
            default_timeout=5.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: now_ms,
            pid_finder=lambda _p: 31337,
        )
        try:
            r_conn = await client.call("connect", path=str(app))
            assert r_conn["account"]["server"] == "BridgeDemo"
            assert r_conn["pid"] == 31337

            r_sym = await client.call("symbols", path=str(app))
            assert [s["name"] for s in r_sym["symbols"]] == ["EURUSD", "FUTEX"]

            r_rr = await client.call("rates_range", path=str(app), symbol="EURUSD", timeframe="1m", start=1749999000, end=1750000000)
            assert len(r_rr["rows"]) == 1 and r_rr["rows"][0][4] == pytest.approx(1.101)

            r_rl = await client.call("rates_last", path=str(app), symbol="EURUSD", timeframe="1m", count=2)
            assert r_rl["connected"] is True and len(r_rl["rows"]) == 1

            r_tr = await client.call("ticks_range", path=str(app), symbol="EURUSD", start=1749999800, end=1750000000, out_dir=str(tmp_path / "ipc"))
            assert r_tr["rows"] == 2 and Path(r_tr["parquetPath"]).is_file()
            Path(r_tr["parquetPath"]).unlink(missing_ok=True)

            r_td = await client.call("trades_range", path=str(app), symbol="FUTEX", start=1749999800, end=1750000000, out_dir=str(tmp_path / "ipc"))
            assert r_td["rows"] == 1 and Path(r_td["parquetPath"]).is_file()
            Path(r_td["parquetPath"]).unlink(missing_ok=True)

            r_tf = await client.call("ticks_from", path=str(app), symbol="FUTEX", from_msc=1749999800000, count=100)
            assert r_tf["last"] == pytest.approx([5000.5]) and r_tf["volume"] == pytest.approx([2.0])

            r_tl = await client.call("ticks_last", path=str(app), symbols=["EURUSD"])
            assert r_tl["ticks"]["EURUSD"]["bid"] == pytest.approx(1.1005)

            assert set(seen_ops) == {
                "connect", "symbols", "rates_range", "rates_last",
                "ticks_range", "trades_range", "ticks_from", "ticks_last",
            }
            # All temporary .bin files under resp/ must be cleaned up immediately after reading!
            assert list(resp_dir.glob("*.bin")) == []
        finally:
            stop_evt.set()
            await svc_task
            await client.close()

    _run(scenario())


# ── 3. macOS discovery, validation, process detection, launch_plan, install ──


def test_terminal_path_validation_and_macos_discovery_and_pid(tmp_path: Path):
    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    exe = env["exe0"]
    bad_app = tmp_path / "Broken.app"
    bad_app.mkdir()
    other_file = tmp_path / "notes.txt"
    other_file.write_text("hi", encoding="utf-8")

    # Windows validation
    assert _is_valid_terminal_path(exe, platform="win32") is True
    assert _is_valid_terminal_path(app, platform="win32") is False
    assert _is_valid_terminal_path(other_file, platform="win32") is False

    # macOS validation
    assert _is_valid_terminal_path(app, platform="darwin") is True
    assert _is_valid_terminal_path(exe, platform="darwin") is True
    assert _is_valid_terminal_path(bad_app, platform="darwin") is False
    assert _is_valid_terminal_path(other_file, platform="darwin") is False

    # macOS process detection via psutil-shaped process_iter
    fake_procs = [
        SimpleNamespace(info={"pid": 100, "name": "python3", "cmdline": ["python3", "app.py"]}),
        SimpleNamespace(
            info={"pid": 200, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\MetaTrader 5\\terminal64.exe"]},
            environ=lambda: {"WINEPREFIX": str(env["wine"])},
        ),
        SimpleNamespace(
            info={"pid": 300, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\Other\\terminal64.exe"]},
            environ=lambda: {"WINEPREFIX": str(tmp_path / "other_wine")},
        ),
    ]
    pid = find_running_macos_terminal_pid(
        str(app),
        process_iter=lambda _attrs: fake_procs,
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
    )
    assert pid == 200

    # Malformed process entries and psutil process errors are skipped without catching logic errors.
    import psutil

    class _VanishedProc:
        @property
        def info(self):
            raise psutil.NoSuchProcess(999)

    def _denied_env():
        raise psutil.AccessDenied(400)

    noisy_procs = [
        _VanishedProc(),
        SimpleNamespace(info=None),
        SimpleNamespace(info={"pid": None, "name": "terminal64.exe", "cmdline": None}),
        SimpleNamespace(info={"pid": True, "name": "terminal64.exe", "cmdline": ["terminal64.exe"]}),
        SimpleNamespace(
            info={"pid": 400, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\MetaTrader 5\\terminal64.exe"]},
            environ=_denied_env,
        ),
        *fake_procs,
    ]
    assert (
        find_running_macos_terminal_pid(
            str(app),
            process_iter=lambda _attrs: noisy_procs,
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
        )
        == 200
    )

    # Discovery finds .app mapped to Wine container, commonFilesDir, and servicesDir
    discovered = discover_macos_terminals(
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
        process_iter=lambda _attrs: fake_procs,
    )
    assert len(discovered) == 1
    item = discovered[0]
    assert item["path"] == str(app)
    assert item["running"] is True
    assert item["dataHash"] == env["data_dirs"][0].name
    assert Path(item["commonFilesDir"]) == env["common_files"]
    assert Path(item["servicesDir"]) == env["data_dirs"][0] / "MQL5" / "Services"

    # Layout resolution works identically for both .app and terminal64.exe
    lay_app = resolve_terminal_layout(
        app, platform="darwin", home=env["home"], applications_dirs=[env["apps"]], wine_support_dir=env["support"]
    )
    lay_exe = resolve_terminal_layout(
        exe, platform="darwin", home=env["home"], applications_dirs=[env["apps"]], wine_support_dir=env["support"]
    )
    assert lay_app is not None and lay_exe is not None
    assert lay_app.terminal_hash == lay_exe.terminal_hash
    assert locate_bridge_dir(lay_app) == locate_bridge_dir(lay_exe)


def test_macos_launch_plan_uses_open_a(tmp_path: Path, monkeypatch):
    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    exe = env["exe0"]

    monkeypatch.setattr("modules.market.backend.sources.mt5.sys.platform", "darwin")
    monkeypatch.setattr("modules.market.backend.sources.mt5.find_running_terminal_pid", lambda _p: None)
    monkeypatch.setattr(
        "modules.market.backend.sources.mt5._is_valid_terminal_path",
        lambda p: _is_valid_terminal_path(p, platform="darwin"),
    )
    monkeypatch.setattr(
        "modules.market.backend.sources.mt5.resolve_terminal_layout",
        lambda p: resolve_terminal_layout(
            p, platform="darwin", home=env["home"], applications_dirs=[env["apps"]], wine_support_dir=env["support"]
        ),
    )

    class _FakeMarket:
        root = tmp_path / "mkt"
        egress = None

    _FakeMarket.root.mkdir(parents=True, exist_ok=True)
    src = Mt5Source(_FakeMarket(), transport_mode="service")

    plan_app = _run(src.launch_plan("mt5", terminal_path=str(app)))
    assert plan_app["alreadyRunning"] is False
    assert plan_app["argv"] == ["/usr/bin/open", "-a", str(app)]

    plan_exe = _run(src.launch_plan("mt5", terminal_path=str(exe)))
    assert plan_exe["alreadyRunning"] is False
    assert plan_exe["argv"] == ["/usr/bin/open", "-a", str(app)]

    # Folder containing terminal64.exe normalizes before resolving layout & launch argv
    plan_folder = _run(src.launch_plan("mt5", terminal_path=str(exe.parent)))
    assert plan_folder["alreadyRunning"] is False
    assert plan_folder["argv"] == ["/usr/bin/open", "-a", str(app)]


def test_install_mt5_bridge_install_idempotent_update_and_contract(tmp_path: Path):
    # Bundled precompiled TALYXBridge.ex5 must exist and be non-empty
    bundled = bundled_bridge_ex5_path()
    assert bundled.is_file() and bundled.stat().st_size > 1024

    env = _make_macos_wine_env(tmp_path)
    app = env["app"]

    # 1. Fresh install
    r1 = install_bridge_plugin(
        str(app), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    installed_path = Path(r1["installedPath"])
    assert installed_path.is_file()
    assert installed_path.name == BRIDGE_SERVICE_FILENAME
    assert r1["protocolVersion"] == BRIDGE_PROTOCOL_VERSION
    assert r1["alreadyUpToDate"] is False
    assert file_sha256(installed_path) == file_sha256(bundled)

    # 2. Repeat install -> alreadyUpToDate == True
    r2 = install_bridge_plugin(
        str(app), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    assert r2["alreadyUpToDate"] is True
    assert r2["installedPath"] == str(installed_path)

    # 3. Outdated/modified plugin -> needsUpdate == True, then update replaces cleanly
    installed_path.write_bytes(b"OLD_EX5_BINARY")
    st_old, _ = inspect_bridge_status(
        "service", str(app), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    assert st_old["installed"] is True and st_old["needsUpdate"] is True

    r3 = install_bridge_plugin(
        str(app), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    assert r3["alreadyUpToDate"] is False
    assert file_sha256(installed_path) == file_sha256(bundled)

    st_fresh, _ = inspect_bridge_status(
        "service", str(app), platform="darwin", home=env["home"],
        applications_dirs=[env["apps"]], wine_support_dir=env["support"],
    )
    assert st_fresh["installed"] is True and st_fresh["needsUpdate"] is False

    # 4. Missing terminal -> not_found
    with pytest.raises(MarketError) as exc_nf:
        install_bridge_plugin(str(tmp_path / "DoesNotExist.app"), platform="darwin")
    assert exc_nf.value.code == "not_found"

    # 5. Fresh .app with no initialized Wine container yet -> unavailable
    uninit = _make_macos_wine_env(tmp_path / "fresh", create_origin=False)
    with pytest.raises(MarketError) as exc_uninit:
        install_bridge_plugin(
            str(uninit["app"]), platform="darwin", home=uninit["home"],
            applications_dirs=[uninit["apps"]], wine_support_dir=uninit["support"],
        )
    assert exc_uninit.value.code == "unavailable"

    # 6. Action declaration, parity.json, and generated contract.json verify callers=["user"]
    spec = entry.module.actions["install_mt5_bridge"]
    assert spec.callers == ("user",)
    assert spec.effects == ("write",)
    assert set(spec.errors) >= {"not_found", "unsupported", "unavailable"}

    market_root = Path(__file__).resolve().parents[3] / "modules" / "market"
    parity = json.loads((market_root / "parity.json").read_text(encoding="utf-8"))
    assert "userOnly" in parity["market.install_mt5_bridge"]
    contract = json.loads((market_root / "public" / "contract.json").read_text(encoding="utf-8"))
    action_schema = contract["actions"]["install_mt5_bridge"]
    assert action_schema["callers"] == ["user"]
    assert action_schema["effects"] == ["write"]


# ── 4. Single-source-of-truth bridge detail in status_detail & read_source ───


@pytest.mark.parametrize("mode", ["native", "service"])
def test_status_detail_and_read_source_return_identical_bridge_object(tmp_path: Path, mode: str):
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"MZ")

    async def scenario():
        mkt = Market(None, tmp_path / f"mkt_{mode}")
        try:
            mt5_src: Mt5Source = mkt.registry.entry("mt5").source
            mt5_src._transport_mode = mode  # type: ignore[assignment]
            mt5_src.settings["terminalPath"] = str(exe)

            direct_detail = mt5_src.status_detail("mt5")
            public_res = await mkt.admin.read({"view": "details", "source": "mt5"})
            validated = m.ReadSourceOutput.model_validate(public_res)

            assert direct_detail is not None
            assert validated.details is not None
            assert validated.details.mt5 is not None
            public_mt5 = public_res["details"]["mt5"]
            assert public_mt5["bridge"] == direct_detail["bridge"]
            assert public_mt5["bridge"]["mode"] == mode
            assert set(public_mt5["bridge"].keys()) == {
                "mode",
                "installed",
                "running",
                "protocolVersion",
                "expectedProtocolVersion",
                "needsUpdate",
                "servicePath",
            }
            assert public_mt5["bridge"]["expectedProtocolVersion"] == BRIDGE_PROTOCOL_VERSION

            panel_res = await mkt.panel.call({"op": "sources"})
            panel_mt5 = next(row["mt5"] for row in panel_res["sources"] if row["source"]["sourceId"] == "mt5")
            assert panel_mt5["bridge"] == public_mt5["bridge"]
        finally:
            await mkt.close()

    _run(scenario())


# ── 5. Cross-platform migration clears incompatible mt5.terminalPath ─────────


def test_migration_post_import_clears_cross_platform_mt5_terminal_path(tmp_path: Path):
    data_dir = tmp_path / "data"
    user_dir = tmp_path / "user"
    data_dir.mkdir(parents=True, exist_ok=True)
    user_dir.mkdir(parents=True, exist_ok=True)

    prefs = SourceSettings(data_dir)
    old_path = "/Applications/MetaTrader 5.app" if sys.platform == "win32" else r"C:\Program Files\MetaTrader 5\terminal64.exe"
    prefs.write(
        "mt5",
        "settings",
        {"terminalPath", "timezoneRule", "autoLaunchOnStartup"},
        {"terminalPath": old_path, "timezoneRule": "ny17", "autoLaunchOnStartup": True},
    )

    class _Platform:
        async def storage(self):
            return {"dataDir": str(data_dir), "userDir": str(user_dir)}

        async def secret_configured(self, _key: str) -> bool:
            return False

    ctx = SimpleNamespace(platform=_Platform())
    other_platform = "darwin" if sys.platform == "win32" else "win32"

    # Same-platform import leaves mt5.terminalPath intact
    same_ctx = SimpleNamespace(moduleMetadata={}, sourcePlatform=sys.platform)
    same_report = _run(market_migration.post_import(ctx, same_ctx))
    assert same_report.unboundPaths == []
    with closing(sqlite3.connect(str(data_dir / SOURCE_SETTINGS_FILE))) as conn:
        saved_same = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
    assert saved_same["settings"]["terminalPath"] == old_path

    # Cross-platform import clears mt5.terminalPath, preserves timezoneRule & autoLaunchOnStartup, emits warning + unboundPath
    cross_ctx = SimpleNamespace(moduleMetadata={}, sourcePlatform=other_platform)
    cross_report = _run(market_migration.post_import(ctx, cross_ctx))
    with closing(sqlite3.connect(str(data_dir / SOURCE_SETTINGS_FILE))) as conn:
        saved_cross = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
    assert "terminalPath" not in saved_cross["settings"]
    assert saved_cross["settings"]["timezoneRule"] == "ny17"
    assert saved_cross["settings"]["autoLaunchOnStartup"] is True
    assert len(cross_report.unboundPaths) == 1
    assert cross_report.unboundPaths[0].owner == "market"
    assert cross_report.unboundPaths[0].oldPath == old_path
    assert any(old_path in w for w in cross_report.warnings)

    # Also verify real PostImportContext on a freshly seeded DB with OS-aware assertions
    fresh_data = tmp_path / "fresh_data"
    fresh_user = tmp_path / "fresh_user"
    fresh_data.mkdir(parents=True, exist_ok=True)
    fresh_user.mkdir(parents=True, exist_ok=True)
    fresh_prefs = SourceSettings(fresh_data)
    win_sample_path = r"C:\Program Files\MetaTrader 5\terminal64.exe"
    fresh_prefs.write(
        "mt5",
        "settings",
        {"terminalPath", "timezoneRule"},
        {"terminalPath": win_sample_path, "timezoneRule": "ny17"},
    )

    class _FreshPlatform:
        async def storage(self):
            return {"dataDir": str(fresh_data), "userDir": str(fresh_user)}

        async def secret_configured(self, _key: str) -> bool:
            return False

    fresh_ctx = SimpleNamespace(platform=_FreshPlatform())
    # Default PostImportContext has sourcePlatform='win32'
    default_report = _run(market_migration.post_import(fresh_ctx, PostImportContext()))
    with closing(sqlite3.connect(str(fresh_data / SOURCE_SETTINGS_FILE))) as conn:
        saved_default = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
    if sys.platform == "win32":
        assert default_report.unboundPaths == []
        assert saved_default["settings"]["terminalPath"] == win_sample_path
    else:
        assert len(default_report.unboundPaths) == 1
        assert default_report.unboundPaths[0].oldPath == win_sample_path
        assert "terminalPath" not in saved_default["settings"]

    # Explicit cross-platform PostImportContext always clears incompatible terminalPath on a fresh DB
    fresh_prefs.write("mt5", "settings", {"terminalPath"}, {"terminalPath": old_path})
    explicit_cross = _run(market_migration.post_import(fresh_ctx, PostImportContext(sourcePlatform=other_platform)))
    assert len(explicit_cross.unboundPaths) == 1
    assert explicit_cross.unboundPaths[0].oldPath == old_path
    with closing(sqlite3.connect(str(fresh_data / SOURCE_SETTINGS_FILE))) as conn:
        saved_explicit = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
    assert "terminalPath" not in saved_explicit["settings"]


# ── 6. Regressions: broker-branded .app, AccessDenied PID, single snapshot, corrupt resp, binFile, Mt5Source E2E ─


def test_macos_broker_branded_app_access_denied_fallback_and_single_snapshot(tmp_path: Path):
    import psutil

    # 1. Broker-branded .app whose name does NOT contain "MetaTrader 5" is discovered via net.metaquotes.wine.* bundle id
    env = _make_macos_wine_env(
        tmp_path / "branded",
        app_name="ICMarkets.app",
        bundle_id="net.metaquotes.wine.icmarkets",
        install_folders=("ICMarkets MT5",),
    )

    def _denied_env():
        raise psutil.AccessDenied(700)

    denied_procs = [
        SimpleNamespace(
            info={"pid": 700, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\ICMarkets MT5\\terminal64.exe"]},
            environ=_denied_env,
        )
    ]

    # Single-pass process snapshot verification with 3 terminals in one container
    multi_env = _make_macos_wine_env(
        tmp_path / "multi",
        app_name="MetaTrader 5.app",
        bundle_id="net.metaquotes.wine.multi",
        install_folders=("TermA", "TermB", "TermC"),
    )
    iter_calls = 0

    def _counting_iter(_attrs):
        nonlocal iter_calls
        iter_calls += 1
        return [
            SimpleNamespace(
                info={"pid": 801, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\TermB\\terminal64.exe"]},
                environ=_denied_env,
            )
        ]

    discovered_branded = discover_macos_terminals(
        home=env["home"],
        applications_dirs=[env["apps"]],
        wine_support_dir=env["support"],
        process_iter=lambda _attrs: denied_procs,
    )
    assert len(discovered_branded) == 1
    assert discovered_branded[0]["path"] == str(env["app"])
    assert discovered_branded[0]["running"] is True  # AccessDenied fallback matched unambiguous folder!

    discovered_multi = discover_macos_terminals(
        home=multi_env["home"],
        applications_dirs=[multi_env["apps"]],
        wine_support_dir=multi_env["support"],
        process_iter=_counting_iter,
    )
    assert iter_calls == 1, f"discover_macos_terminals must snapshot processes ONCE, got {iter_calls}"
    assert len(discovered_multi) == 3
    running_labels = [row["label"] for row in discovered_multi if row["running"]]
    assert running_labels == ["TermB"]

    # 2. Ambiguous folder across TWO separate Wine containers must NOT false-match under AccessDenied!
    ambig_root = tmp_path / "ambig"
    apps_dir = ambig_root / "A"
    support_dir = ambig_root / "S"
    home_dir = ambig_root / "h"
    for suffix in ("broker1", "broker2"):
        bid = f"net.metaquotes.wine.{suffix}"
        app_dir = apps_dir / f"{suffix.title()}.app"
        (app_dir / "Contents" / "MacOS").mkdir(parents=True, exist_ok=True)
        with (app_dir / "Contents" / "Info.plist").open("wb") as fh:
            plistlib.dump({"CFBundleIdentifier": bid}, fh)
        wine = support_dir / bid
        inst = wine / "drive_c" / "Program Files" / "MetaTrader 5"
        inst.mkdir(parents=True, exist_ok=True)
        (inst / "terminal64.exe").write_bytes(b"MZ")
        ddir = wine / "drive_c" / "users" / "u" / "AppData" / "Roaming" / "MetaQuotes" / "Terminal" / f"H{suffix.upper()}"
        (ddir / "MQL5" / "Services").mkdir(parents=True, exist_ok=True)
        (ddir / "origin.txt").write_bytes("C:\\Program Files\\MetaTrader 5\r\n".encode("utf-16"))

    ambig_procs = [
        SimpleNamespace(
            info={"pid": 900, "name": "wine64-preloader", "cmdline": ["C:\\Program Files\\MetaTrader 5\\terminal64.exe"]},
            environ=_denied_env,
        )
    ]
    assert (
        find_running_macos_terminal_pid(
            str(apps_dir / "Broker1.app"),
            process_iter=lambda _attrs: ambig_procs,
            home=home_dir,
            applications_dirs=[apps_dir],
            wine_support_dir=support_dir,
        )
        is None
    )


def test_bridge_corrupt_response_fails_fast_and_binfile_rejects_traversal(tmp_path: Path):
    import time

    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    ddir = env["data_dirs"][0]
    thash = compute_terminal_hash(ddir)
    win_data = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir.name}"
    bridge_dir = env["common_files"] / BRIDGE_ROOT_NAME / thash
    req_dir = bridge_dir / "req"
    resp_dir = bridge_dir / "resp"
    req_dir.mkdir(parents=True, exist_ok=True)
    resp_dir.mkdir(parents=True, exist_ok=True)

    now_ms = 1_750_000_000_000
    _write_heartbeat(bridge_dir, terminal_hash=thash, data_path=win_data, timestamp_ms=now_ms)

    # 1. Corrupt response file fails fast (~0.5s, NOT 60s timeout) and removes corrupt resp file
    async def scenario():
        stop_evt = asyncio.Event()

        async def corrupt_responder():
            while not stop_evt.is_set():
                for rf in sorted(req_dir.glob("*.json")):
                    req = json.loads(rf.read_text(encoding="utf-8"))
                    rf.unlink(missing_ok=True)
                    (resp_dir / f"{req['id']}.json").write_text("{corrupt-json", encoding="utf-8")
                await asyncio.sleep(0.005)

        task = asyncio.create_task(corrupt_responder())
        client = _BridgeServiceClient(
            default_timeout=30.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: now_ms,
            pid_finder=lambda _p: 1234,
        )
        t0 = time.monotonic()
        try:
            with pytest.raises(MarketError) as exc:
                await client.call("connect", path=str(app))
            elapsed = time.monotonic() - t0
            assert exc.value.code == "source_unavailable"
            assert exc.value.details["reason"] == "bridge_corrupt_response"
            assert elapsed < 5.0, f"Corrupt response should fail fast, took {elapsed:.2f}s"
            assert list(resp_dir.glob("*.json")) == []
        finally:
            stop_evt.set()
            await task
            await client.close()

    _run(scenario())

    # 2. Path traversal in binFile is strictly rejected before reading
    for bad_bin in ("../secret.bin", "sub/file.bin", r"sub\file.bin", ""):
        with pytest.raises(MarketError) as exc_bad:
            _BridgeServiceClient._decode_binary_reply(
                resp_dir,
                "rates_range",
                {"binFile": bad_bin, "kind": TXB1_KIND_RATES, "count": 0},
            )
        assert exc_bad.value.code == "source_unavailable"
        assert exc_bad.value.details["reason"] == "bridge_invalid_bin_file"


def test_real_mt5_source_service_mode_integration_and_midstream_broker_switch(tmp_path: Path, monkeypatch):
    """Real Mt5Source(transport_mode='service') integration: probe, catalog, history (Parquet), quotes, live & broker switch."""
    env = _make_macos_wine_env(tmp_path)
    app = env["app"]
    ddir = env["data_dirs"][0]
    thash = compute_terminal_hash(ddir)
    win_data = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir.name}"
    bridge_dir = env["common_files"] / BRIDGE_ROOT_NAME / thash
    req_dir = bridge_dir / "req"
    resp_dir = bridge_dir / "resp"
    req_dir.mkdir(parents=True, exist_ok=True)
    resp_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        "modules.market.backend.sources.mt5._is_valid_terminal_path",
        lambda p: _is_valid_terminal_path(p, platform="darwin"),
    )

    state = {
        "now_ms": 1_750_000_000_000,
        "server": "BrokerA-Live",
        "login": 10001,
        "tick_seq": 0,
        "bar_close": 1.1050,
    }
    _write_heartbeat(
        bridge_dir,
        terminal_hash=thash,
        data_path=win_data,
        timestamp_ms=state["now_ms"],
        server=state["server"],
        login=state["login"],
    )

    async def scenario():
        stop_evt = asyncio.Event()
        base_sec = 1_749_999_600  # 2025-06-15T15:00:00Z (Sunday/Monday boundary, UTC fixed:0 rule for deterministic test)

        async def mock_mql5_service():
            last_sub_sig: tuple[str, int, tuple[str, ...]] | None = None
            while not stop_evt.is_set():
                # Process RPC requests
                for rf in sorted(req_dir.glob("*.json")):
                    req = json.loads(rf.read_text(encoding="utf-8"))
                    rf.unlink(missing_ok=True)
                    rid = req["id"]
                    op = req["op"]
                    srv = state["server"]
                    login = state["login"]
                    if op == "connect":
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid,
                                "ok": True,
                                "result": {
                                    "terminal": {"name": "MetaTrader 5", "maxbars": 100000, "connected": True, "tradeAllowed": True},
                                    "account": {"server": srv, "login": login, "currency": "USD", "leverage": 100},
                                },
                            },
                        )
                    elif op == "symbols":
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid,
                                "ok": True,
                                "result": {
                                    "terminal": {"name": "MetaTrader 5", "maxbars": 100000, "connected": True},
                                    "account": {"server": srv, "login": login, "currency": "USD", "leverage": 100},
                                    "symbols": [
                                        {
                                            "name": "EURUSD", "path": "Forex\\EURUSD", "description": "Euro vs US Dollar",
                                            "digits": 5, "point": 0.00001, "contractSize": 100000.0, "chartMode": 0,
                                        },
                                        {
                                            "name": "FUTEX", "path": "Futures\\FUTEX", "description": "Exchange Future",
                                            "digits": 2, "point": 0.01, "contractSize": 10.0, "chartMode": 1,
                                        },
                                    ],
                                },
                            },
                        )
                    elif op == "rates_range":
                        arr = np.zeros(2, dtype=RATES_DTYPE)
                        arr[0] = (base_sec, 1.1000, 1.1020, 1.0990, 1.1010, 42.0, 0.0, 10, 0)
                        arr[1] = (base_sec + 60, 1.1010, 1.1040, 1.1005, 1.1030, 55.0, 0.0, 8, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_RATES, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 1, "count": 2, "point": 0.00001},
                        )
                    elif op == "rates_last":
                        px = state["bar_close"] if srv == "BrokerA-Live" else 9.9999
                        arr = np.zeros(2, dtype=RATES_DTYPE)
                        arr[0] = (base_sec, 1.1000, 1.1020, 1.0990, 1.1010, 42.0, 0.0, 10, 0)
                        arr[1] = (base_sec + 60, 1.1010, px, 1.1005, px, 60.0, 0.0, 8, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_RATES, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 1, "count": 2, "point": 0.00001, "connected": True},
                        )
                    elif op == "ticks_range":
                        arr = np.zeros(2, dtype=TICKS_QUOTE_DTYPE)
                        arr[0] = (base_sec * 1000 + 100, 1.1001, 1.1003, 6, 0)
                        arr[1] = (base_sec * 1000 + 500, 1.1004, 1.1006, 6, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_QUOTE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 2, "count": 2},
                        )
                    elif op == "trades_range":
                        arr = np.zeros(2, dtype=TICKS_TRADE_DTYPE)
                        arr[0] = (base_sec * 1000 + 200, 5000.5, 2.0, 0x20, 0)
                        arr[1] = (base_sec * 1000 + 800, 5001.0, 3.5, 0x40, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_TRADE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {"id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 3, "count": 2},
                        )
                    elif op == "ticks_last":
                        syms = list(req.get("symbols") or ())
                        state["tick_seq"] += 1
                        bid = 1.1050 if srv == "BrokerA-Live" else 9.9900
                        arr = np.zeros(len(syms), dtype=TICKS_QUOTE_DTYPE)
                        for idx in range(len(syms)):
                            arr[idx] = (base_sec * 1000 + 1000 + state["tick_seq"] * 10, bid, bid + 0.0002, 6, 0)
                        write_txb1_file(resp_dir / f"{rid}.bin", TXB1_KIND_TICKS_QUOTE, arr)
                        _write_json_short(
                            resp_dir / f"{rid}.json",
                            {
                                "id": rid, "ok": True, "binFile": f"{rid}.bin", "kind": 2, "count": len(syms),
                                "symbols": syms, "present": [True] * len(syms),
                                "last": [0.0] * len(syms), "volume": [0.0] * len(syms), "connected": True,
                            },
                        )

                # Mirror live_sub.json -> live_ticks.bin + live_ticks.json (including shrinking & same-second updates)
                sub_path = bridge_dir / "live_sub.json"
                if sub_path.is_file():
                    try:
                        sub = json.loads(sub_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        sub = None
                    if isinstance(sub, dict):
                        sig = (str(sub.get("sessionId") or ""), int(sub.get("seq") or 0), tuple(sub.get("symbols") or ()))
                        if sig != last_sub_sig and sig[2]:
                            last_sub_sig = sig
                            syms = list(sig[2])
                            state["tick_seq"] += 1
                            bid = 1.1055 if state["server"] == "BrokerA-Live" else 9.9950
                            arr = np.zeros(len(syms), dtype=TICKS_QUOTE_DTYPE)
                            for idx in range(len(syms)):
                                arr[idx] = (base_sec * 1000 + 2000 + state["tick_seq"] * 10, bid, bid + 0.0002, 6, 0)
                            write_txb1_file(bridge_dir / "live_ticks.bin", TXB1_KIND_TICKS_QUOTE, arr)
                            _write_json_short(
                                bridge_dir / "live_ticks.json",
                                {
                                    "protocolVersion": BRIDGE_PROTOCOL_VERSION,
                                    "sessionId": sig[0],
                                    "server": state["server"],
                                    "login": state["login"],
                                    "seq": sig[1],
                                    "updatedAtMs": state["now_ms"],
                                    "connected": True,
                                    "symbols": syms,
                                    "present": [True] * len(syms),
                                    "last": [0.0] * len(syms),
                                    "volume": [0.0] * len(syms),
                                },
                            )
                await asyncio.sleep(0.003)

        svc_task = asyncio.create_task(mock_mql5_service())
        mkt = Market(None, tmp_path / "market_service_e2e")
        client = _BridgeServiceClient(
            default_timeout=5.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: state["now_ms"],
            pid_finder=lambda _p: 42420,
        )
        mt5_src = Mt5Source(mkt, worker=client, transport_mode="service")
        mt5_src.poll_seconds = 0.01
        mkt.registry.entry("mt5").source = mt5_src
        try:
            await mt5_src.configure("mt5", {"terminalPath": str(app), "timezoneRule": "fixed:0"})

            # 1. probe & catalog
            probe_info = await mt5_src.probe("mt5")
            assert probe_info["account"]["server"] == "BrokerA-Live"
            candidates, cursor = await mt5_src.catalog("mt5", {"markets": ["mt5:*"]}, "production", None)
            assert cursor is None
            assert {c["code"] for c in candidates} == {"EURUSD", "FUTEX"}
            mkt.instruments.ingest(candidates, "mt5")

            eur_id = mkt.identity.find_code("mt5:BrokerA-Live", "EURUSD")
            fut_id = mkt.identity.find_code("mt5:BrokerA-Live", "FUTEX")
            assert eur_id and fut_id
            eur_target = Target(mkt.identity.record(eur_id), [], None)
            fut_target = Target(mkt.identity.record(fut_id), [], None)

            # 2. history: bars, quotes (Parquet readback), trades (Parquet readback)
            h_bars = await mt5_src.history("mt5", eur_target, "bars", "1m", "last", base_sec * NS, (base_sec + 180) * NS)
            assert len(h_bars.columns["close"]) == 2
            assert h_bars.columns["close"][1] == pytest.approx(1.1030)

            h_quotes = await mt5_src.history("mt5", eur_target, "quotes", None, "last", base_sec * NS, (base_sec + 60) * NS)
            assert len(h_quotes.columns["bid"]) == 2
            assert h_quotes.columns["bid"][0] == pytest.approx(1.1001)

            h_trades = await mt5_src.history("mt5", fut_target, "trades", None, "last", base_sec * NS, (base_sec + 60) * NS)
            assert len(h_trades.columns["price"]) == 2
            assert h_trades.columns["price"][0] == pytest.approx(5000.5)

            # 3. quotes snapshot
            q_snap = await mt5_src.quotes("mt5", [eur_target], "last")
            assert float(q_snap[eur_id]["quote"]["bid"]) == pytest.approx(1.1050, abs=0.01)

            # 4. live quotes + mid-stream broker switch -> emits gap, NEVER leaks BrokerB tick (9.99)
            q_stream = mt5_src.live("mt5", eur_target, "quotes", None)
            ev1 = await asyncio.wait_for(anext(q_stream), timeout=2.0)
            ev2 = await asyncio.wait_for(anext(q_stream), timeout=2.0)
            assert ev1["type"] == "subscribed"
            assert ev2["type"] == "ticker"
            assert float(ev2["quote"]["bid"]) < 2.0

            # Switch active broker to BrokerB-Live mid-stream!
            state["server"] = "BrokerB-Live"
            state["login"] = 20002
            _write_heartbeat(
                bridge_dir,
                terminal_hash=thash,
                data_path=win_data,
                timestamp_ms=state["now_ms"],
                server="BrokerB-Live",
                login=20002,
            )
            gap_ev = None
            for _ in range(10):
                ev = await asyncio.wait_for(anext(q_stream), timeout=2.0)
                if ev["type"] == "ticker":
                    assert float(ev["quote"]["bid"]) < 2.0, "BrokerB tick leaked into BrokerA live quote stream!"
                if ev["type"] == "gap":
                    gap_ev = ev
                    break
            assert gap_ev is not None
            assert gap_ev["problem"]["code"] == "source_unavailable"
            assert "BrokerB-Live" in gap_ev["problem"]["message"]
            assert "BrokerA-Live" in gap_ev["problem"]["message"]
            await q_stream.aclose()

            # 5. history on BrokerA target while connected to BrokerB raises source_unavailable (mt5_server_mismatch)
            with pytest.raises(MarketError) as exc_hist:
                await mt5_src.history("mt5", eur_target, "bars", "1m", "last", base_sec * NS, (base_sec + 180) * NS)
            assert exc_hist.value.code == "source_unavailable"
            assert exc_hist.value.details["reason"] == "mt5_server_mismatch"

            # 6. Switch back to BrokerA-Live -> live bars starts cleanly, then mid-stream switch to BrokerB emits gap & blocks 9.9999 bar
            state["server"] = "BrokerA-Live"
            state["login"] = 10001
            _write_heartbeat(
                bridge_dir,
                terminal_hash=thash,
                data_path=win_data,
                timestamp_ms=state["now_ms"],
                server="BrokerA-Live",
                login=10001,
            )
            b_stream = mt5_src.live("mt5", eur_target, "bars", "1m")
            b_sub = await asyncio.wait_for(anext(b_stream), timeout=2.0)
            b_closed = await asyncio.wait_for(anext(b_stream), timeout=2.0)
            b_live = await asyncio.wait_for(anext(b_stream), timeout=2.0)
            assert b_sub["type"] == "subscribed"
            assert b_closed["type"] == "bar" and b_closed["closed"] is True
            assert b_live["type"] == "bar" and b_live["row"]["close"] == pytest.approx(1.1050)

            state["server"] = "BrokerB-Live"
            state["login"] = 20002
            _write_heartbeat(
                bridge_dir,
                terminal_hash=thash,
                data_path=win_data,
                timestamp_ms=state["now_ms"],
                server="BrokerB-Live",
                login=20002,
            )
            bar_gap = None
            for _ in range(10):
                ev = await asyncio.wait_for(anext(b_stream), timeout=2.0)
                if ev["type"] == "bar":
                    assert ev["row"]["close"] < 2.0, "BrokerB bar leaked into BrokerA live bar stream!"
                if ev["type"] == "gap":
                    bar_gap = ev
                    break
            assert bar_gap is not None
            assert bar_gap["problem"]["code"] == "source_unavailable"
            assert "BrokerB-Live" in bar_gap["problem"]["message"]
            assert "BrokerA-Live" in bar_gap["problem"]["message"]
            await b_stream.aclose()
        finally:
            stop_evt.set()
            await svc_task
            await mkt.close()

    _run(scenario())


def test_mt5_configure_validates_terminal_path_and_preserves_state(tmp_path: Path, monkeypatch):
    """Invalid manual terminalPath raises MarketError(invalid_input) without mutating settings, state, or SQLite."""
    valid_dir = tmp_path / "CustomMT5"
    valid_dir.mkdir(parents=True, exist_ok=True)
    valid_exe = valid_dir / "terminal64.exe"
    valid_exe.write_bytes(b"MZ")

    empty_dir = tmp_path / "EmptyDir"
    empty_dir.mkdir(parents=True, exist_ok=True)
    non_existent = tmp_path / "DoesNotExist" / "MetaTrader 5"

    async def scenario():
        mkt = Market(None, tmp_path / "mkt_cfg")
        try:
            mt5_src: Mt5Source = mkt.registry.entry("mt5").source
            monkeypatch.setattr("modules.market.backend.sources.mt5.discover_terminals", lambda: [])

            # 1. Valid directory containing terminal64.exe normalizes and persists the normalized path to SQLite
            await mkt.admin.configure("mt5", {"terminalPath": str(valid_dir)}, allow_secrets=False)
            assert mt5_src.settings["terminalPath"] == str(valid_exe)
            assert mt5_src._state["terminalPath"] == str(valid_exe)
            assert mt5_src.cached_status()["selectedPath"] == str(valid_exe)
            with closing(sqlite3.connect(str(mkt.root / SOURCE_SETTINGS_FILE))) as conn:
                saved_initial = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
            assert saved_initial["settings"]["terminalPath"] == str(valid_exe)

            # 2. Invalid non-existent path raises invalid_input BEFORE mutating settings, _state, or sibling keys
            mt5_src._connected_path = str(valid_exe)
            prev_settings = dict(mt5_src.settings)
            prev_state = dict(mt5_src._state)
            with pytest.raises(MarketError) as exc_missing:
                await mt5_src.configure("mt5", {"terminalPath": str(non_existent), "timezoneRule": "eu"})
            assert exc_missing.value.code == "invalid_input"
            assert exc_missing.value.source_id == "mt5"
            assert str(non_existent) in exc_missing.value.message
            assert mt5_src.settings == prev_settings
            assert mt5_src._state == prev_state
            assert mt5_src._connected_path == str(valid_exe)

            # 3. Invalid directory via admin.configure does NOT pollute SQLite source-settings.sqlite3
            with pytest.raises(MarketError) as exc_dir:
                await mkt.admin.configure("mt5", {"terminalPath": str(empty_dir)}, allow_secrets=False)
            assert exc_dir.value.code == "invalid_input"
            with closing(sqlite3.connect(str(mkt.root / SOURCE_SETTINGS_FILE))) as conn:
                saved = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
            assert saved["settings"]["terminalPath"] == str(valid_exe)
            assert mt5_src.settings["terminalPath"] == str(valid_exe)
            assert mt5_src._state["terminalPath"] == str(valid_exe)

            # 4. Clearing via admin.configure (None / whitespace) removes terminalPath from SQLite, settings & _state
            await mkt.admin.configure("mt5", {"terminalPath": "   "}, allow_secrets=False)
            assert "terminalPath" not in mt5_src.settings
            assert "terminalPath" not in mt5_src._state
            assert mt5_src.cached_status()["selectedPath"] is None
            with closing(sqlite3.connect(str(mkt.root / SOURCE_SETTINGS_FILE))) as conn:
                saved_cleared = json.loads(conn.execute("SELECT settings FROM sources WHERE id = 'mt5'").fetchone()[0])
            assert "terminalPath" not in saved_cleared["settings"]

            await mt5_src.configure("mt5", {"terminalPath": str(valid_dir)})
            assert mt5_src.cached_status()["selectedPath"] == str(valid_exe)
            await mt5_src.configure("mt5", {"terminalPath": None})
            assert "terminalPath" not in mt5_src.settings
            assert "terminalPath" not in mt5_src._state

            # 5. Folder path normalization in launch_plan, install_bridge, and bridge_status
            monkeypatch.setattr("modules.market.backend.sources.mt5.find_running_terminal_pid", lambda _p: None)
            if sys.platform == "win32":
                win_plan = await mt5_src.launch_plan("mt5", terminal_path=str(valid_dir))
                assert win_plan["alreadyRunning"] is False
                assert win_plan["argv"] == [str(valid_exe)]

            env = _make_macos_wine_env(tmp_path / "mac")
            broken_app = tmp_path / "mac" / "Broken.app"
            broken_app.mkdir(parents=True, exist_ok=True)
            monkeypatch.setattr(
                "modules.market.backend.sources.mt5._is_valid_terminal_path",
                lambda p: _is_valid_terminal_path(p, platform="darwin"),
            )
            monkeypatch.setattr(
                "modules.market.backend.sources.mt5.install_bridge_plugin",
                lambda p: install_bridge_plugin(
                    p,
                    platform="darwin",
                    home=env["home"],
                    applications_dirs=[env["apps"]],
                    wine_support_dir=env["support"],
                ),
            )
            monkeypatch.setattr(
                "modules.market.backend.sources.mt5.inspect_bridge_status",
                lambda mode, p: inspect_bridge_status(
                    mode,
                    p,
                    platform="darwin",
                    home=env["home"],
                    applications_dirs=[env["apps"]],
                    wine_support_dir=env["support"],
                ),
            )
            mt5_src._transport_mode = "service"
            inst_res = await mt5_src.install_bridge(terminal_path=str(env["exe0"].parent))
            assert Path(inst_res["installedPath"]).is_file()
            assert mt5_src.bridge_status(str(env["exe0"].parent))["installed"] is True

            # 6. macOS .app bundle validation: valid .app succeeds, missing/broken .app fails without mutation
            await mt5_src.configure("mt5", {"terminalPath": str(env["app"])})
            assert mt5_src.settings["terminalPath"] == str(env["app"])
            assert mt5_src.cached_status()["selectedPath"] == str(env["app"])

            with pytest.raises(MarketError) as exc_broken_app:
                await mt5_src.configure("mt5", {"terminalPath": str(broken_app)})
            assert exc_broken_app.value.code == "invalid_input"
            assert mt5_src.settings["terminalPath"] == str(env["app"])
            assert mt5_src._state["terminalPath"] == str(env["app"])
        finally:
            await mkt.close()

    _run(scenario())


def test_bridge_slow_rpc_liveness_vs_genuine_offline_and_restart(tmp_path: Path):
    """Slow blocking RPCs (>3s stale heartbeat) succeed when MT5 is alive & busy; crashes/stops/restarts fail fast."""
    import time

    def _make_env(name: str):
        env = _make_macos_wine_env(tmp_path / name)
        ddir = env["data_dirs"][0]
        thash = compute_terminal_hash(ddir)
        win_data = f"C:\\users\\u\\AppData\\Roaming\\MetaQuotes\\Terminal\\{ddir.name}"
        bridge_dir = env["common_files"] / BRIDGE_ROOT_NAME / thash
        (bridge_dir / "req").mkdir(parents=True, exist_ok=True)
        (bridge_dir / "resp").mkdir(parents=True, exist_ok=True)
        return env, thash, win_data, bridge_dir

    async def case_slow_in_flight_succeeds():
        env, thash, win_data, bridge_dir = _make_env("slow_ok")
        clock = [1_750_000_000_000]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-1",
        )
        client = _BridgeServiceClient(
            default_timeout=15.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: 5001,
        )

        async def slow_worker():
            # Wait for req file, consume it, announce busy=True, simulate 6s blocking MQL5 call (>3s stale!)
            while True:
                reqs = list((bridge_dir / "req").glob("*.json"))
                if reqs:
                    rf = reqs[0]
                    req = json.loads(rf.read_text(encoding="utf-8"))
                    rf.unlink(missing_ok=True)
                    _write_heartbeat(
                        bridge_dir, terminal_hash=thash, data_path=win_data,
                        timestamp_ms=clock[0], instance_id="inst-1",
                        busy=True, busy_op=req["op"], busy_req_id=req["id"],
                    )
                    # Advance logical clock > HEARTBEAT_STALE_MS while sleeping past the 1s heartbeat check!
                    clock[0] += HEARTBEAT_STALE_MS + 3_000
                    await asyncio.sleep(1.3)
                    arr = np.zeros(1, dtype=TICKS_QUOTE_DTYPE)
                    arr[0] = (1750000000100, 1.1001, 1.1003, 6, 0)
                    write_txb1_file(bridge_dir / "resp" / f"{req['id']}.bin", TXB1_KIND_TICKS_QUOTE, arr)
                    _write_json_short(
                        bridge_dir / "resp" / f"{req['id']}.json",
                        {"id": req["id"], "ok": True, "binFile": f"{req['id']}.bin", "kind": 2, "count": 1},
                    )
                    _write_heartbeat(
                        bridge_dir, terminal_hash=thash, data_path=win_data,
                        timestamp_ms=clock[0], instance_id="inst-1", busy=False,
                    )
                    return
                await asyncio.sleep(0.01)

        worker_task = asyncio.create_task(slow_worker())
        try:
            res = await client.call("ticks_range", path=str(env["app"]), symbol="EURUSD", start=1749999000, end=1750000000)
            assert res["bid"] == pytest.approx([1.1001])
        finally:
            await worker_task
            await client.close()

    async def case_queued_behind_busy_succeeds():
        env, thash, win_data, bridge_dir = _make_env("queued_busy")
        clock = [1_750_000_000_000]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-q",
            busy=True, busy_op="ticks_range", busy_req_id="other_req",
        )
        client = _BridgeServiceClient(
            default_timeout=15.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: 5002,
        )

        async def delayed_picker():
            # Leave req_path in req/ while heartbeat goes stale (>3s) with busy=True, then answer after 1.3s
            while not list((bridge_dir / "req").glob("*.json")):
                await asyncio.sleep(0.01)
            clock[0] += HEARTBEAT_STALE_MS + 4_000
            await asyncio.sleep(1.3)
            rf = next((bridge_dir / "req").glob("*.json"))
            req = json.loads(rf.read_text(encoding="utf-8"))
            rf.unlink(missing_ok=True)
            _write_json_short(
                bridge_dir / "resp" / f"{req['id']}.json",
                {
                    "id": req["id"], "ok": True,
                    "result": {
                        "terminal": {"name": "MetaTrader 5", "maxbars": 100000, "connected": True},
                        "account": {"server": "Demo", "login": 1, "currency": "USD", "leverage": 100},
                    },
                },
            )

        task = asyncio.create_task(delayed_picker())
        try:
            res = await client.call("connect", path=str(env["app"]))
            assert res["account"]["server"] == "Demo"
        finally:
            await task
            await client.close()

    async def case_terminal_exit_fails_fast():
        env, thash, win_data, bridge_dir = _make_env("pid_gone")
        clock = [1_750_000_000_000]
        pid_state: list[int | None] = [5003]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-3",
        )
        client = _BridgeServiceClient(
            default_timeout=30.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: pid_state[0],
        )

        async def crash_terminal():
            while not list((bridge_dir / "req").glob("*.json")):
                await asyncio.sleep(0.01)
            next((bridge_dir / "req").glob("*.json")).unlink(missing_ok=True)
            pid_state[0] = None
            clock[0] += HEARTBEAT_STALE_MS + 500

        task = asyncio.create_task(crash_terminal())
        t0 = time.monotonic()
        try:
            with pytest.raises(MarketError) as exc:
                await client.call("ticks_range", path=str(env["app"]), symbol="EURUSD", start=0, end=10)
            assert exc.value.code == "source_unavailable"
            assert exc.value.details["reason"] == "bridge_offline"
            assert time.monotonic() - t0 < 5.0
        finally:
            await task
            await client.close()

    async def case_clean_stop_removes_heartbeat_fails_fast():
        env, thash, win_data, bridge_dir = _make_env("clean_stop")
        clock = [1_750_000_000_000]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-4",
        )
        client = _BridgeServiceClient(
            default_timeout=30.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: 5004,
        )

        async def stop_service():
            while not list((bridge_dir / "req").glob("*.json")):
                await asyncio.sleep(0.01)
            next((bridge_dir / "req").glob("*.json")).unlink(missing_ok=True)
            (bridge_dir / "heartbeat.json").unlink(missing_ok=True)

        task = asyncio.create_task(stop_service())
        t0 = time.monotonic()
        try:
            with pytest.raises(MarketError) as exc:
                await client.call("ticks_range", path=str(env["app"]), symbol="EURUSD", start=0, end=10)
            assert exc.value.code == "source_unavailable"
            assert exc.value.details["reason"] == "bridge_offline"
            assert time.monotonic() - t0 < 5.0
        finally:
            await task
            await client.close()

    async def case_bridge_restart_changes_instance_id_fails_fast():
        env, thash, win_data, bridge_dir = _make_env("restarted")
        clock = [1_750_000_000_000]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-old",
        )
        client = _BridgeServiceClient(
            default_timeout=30.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: 5005,
        )

        async def restart_service():
            while not list((bridge_dir / "req").glob("*.json")):
                await asyncio.sleep(0.01)
            next((bridge_dir / "req").glob("*.json")).unlink(missing_ok=True)
            _write_heartbeat(
                bridge_dir, terminal_hash=thash, data_path=win_data,
                timestamp_ms=clock[0], instance_id="inst-new",
            )

        task = asyncio.create_task(restart_service())
        t0 = time.monotonic()
        try:
            with pytest.raises(MarketError) as exc:
                await client.call("ticks_range", path=str(env["app"]), symbol="EURUSD", start=0, end=10)
            assert exc.value.code == "source_unavailable"
            assert exc.value.details["reason"] == "bridge_offline"
            assert time.monotonic() - t0 < 5.0
        finally:
            await task
            await client.close()

    async def case_idle_unresponsive_bridge_fails_fast():
        env, thash, win_data, bridge_dir = _make_env("idle_hung")
        clock = [1_750_000_000_000]
        _write_heartbeat(
            bridge_dir, terminal_hash=thash, data_path=win_data,
            timestamp_ms=clock[0], instance_id="inst-6", busy=False,
        )
        client = _BridgeServiceClient(
            default_timeout=30.0,
            platform="darwin",
            home=env["home"],
            applications_dirs=[env["apps"]],
            wine_support_dir=env["support"],
            now_ms_fn=lambda: clock[0],
            pid_finder=lambda _p: 5006,
        )

        async def stall_idle():
            while not list((bridge_dir / "req").glob("*.json")):
                await asyncio.sleep(0.01)
            # Never pick up req file and stop heartbeats while busy=False
            clock[0] += HEARTBEAT_STALE_MS + 500

        task = asyncio.create_task(stall_idle())
        t0 = time.monotonic()
        try:
            with pytest.raises(MarketError) as exc:
                await client.call("ticks_range", path=str(env["app"]), symbol="EURUSD", start=0, end=10)
            assert exc.value.code == "source_unavailable"
            assert exc.value.details["reason"] == "bridge_offline"
            assert time.monotonic() - t0 < 5.0
            assert list((bridge_dir / "req").glob("*.json")) == []
        finally:
            await task
            await client.close()

    async def run_all():
        await asyncio.gather(
            case_slow_in_flight_succeeds(),
            case_queued_behind_busy_succeeds(),
            case_terminal_exit_fails_fast(),
            case_clean_stop_removes_heartbeat_fails_fast(),
            case_bridge_restart_changes_instance_id_fails_fast(),
            case_idle_unresponsive_bridge_fails_fast(),
        )

    _run(run_all())
