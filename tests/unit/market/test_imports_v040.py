"""Comprehensive v0.4.0 tests for Market local data import vertical rebuild (U-03).

Covers:
- Comma, tab, semicolon, and whitespace-delimited CSV/TSV/TXT files
- MT5 angle-bracket bar exports (split <DATE>+<TIME>, dot dates, <TICKVOL> fallback, <SPREAD>)
- MT5 tick exports (<DATE>+<TIME>+<BID>+<ASK>+<LAST>+<VOLUME>+<FLAGS>) -> quotes series
- Generic space-delimited and headerless OHLCV, quotes, and trades files (preset & 0-based index mapping)
- Sub-minute 1s / 5s bar imports (filename and gap auto-detection)
- Single-file AND folder import via scan_folder / import_folder (plus Parquet streaming)
- Real ~100 MB large-file sampled preview (< 0.5s) and streaming chunked import (bounded RAM, exact row count)
"""

from __future__ import annotations

import asyncio
import time
import tracemalloc
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from modules.market.backend.app import Market
from modules.market.backend.common import NS, iso_of_ns
from modules.market.backend.import_parser import FastTimeParser


def run(coro):
    return asyncio.run(coro)


def test_delimiters_csv_tsv_semicolon_whitespace(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        folder = tmp_path / "mixed"
        folder.mkdir()

        # 1. Comma CSV
        (folder / "AAA_1d.csv").write_text(
            "date,open,high,low,close,volume\n2024-01-02,10,12,9,11,100\n2024-01-03,11,13,10,12,200\n",
            encoding="utf-8",
        )
        # 2. Tab TSV
        (folder / "BBB_1d.tsv").write_text(
            "date\topen\thigh\tlow\tclose\tvolume\n2024-01-02\t20\t22\t19\t21\t300\n2024-01-03\t21\t23\t20\t22\t400\n",
            encoding="utf-8",
        )
        # 3. Semicolon CSV
        (folder / "CCC_1d.csv").write_text(
            "date;open;high;low;close;volume\n2024-01-02;30;32;29;31;500\n2024-01-03;31;33;30;32;600\n",
            encoding="utf-8",
        )
        # 4. Multi-space delimited TXT
        (folder / "DDD_1d.txt").write_text(
            "date   open   high   low   close   volume\n"
            "2024-01-02   40.0   42.0   39.0   41.0   700\n"
            "2024-01-03   41.0   43.0   40.0   42.0   800\n",
            encoding="utf-8",
        )

        scan = await market.write_data.scan_folder(folder, {"market": "US"})
        by_file = {item["file"]: item for item in scan["files"]}
        assert by_file["AAA_1d.csv"]["delimiter"] == "comma"
        assert by_file["BBB_1d.tsv"]["delimiter"] == "tab"
        assert by_file["CCC_1d.csv"]["delimiter"] == "semicolon"
        assert by_file["DDD_1d.txt"]["delimiter"] == "whitespace"
        assert all(item["rows"] == 2 and item["estimated"] is False for item in by_file.values())

        result = await market.write_data.import_folder(folder, {"market": "US"})
        assert result["rows"] == 8
        assert result["instruments"] == 4
        assert result["rejectedCount"] == 0

    run(scenario())


def test_mt5_bars_angle_brackets_split_date_time_tickvol_fallback(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        mt5_file = tmp_path / "EURUSD_M1.tsv"
        mt5_file.write_text(
            "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
            "2024.01.02\t00:01:00\t1.10450\t1.10480\t1.10420\t1.10460\t125\t0\t12\n"
            "2024.01.02\t00:02:00\t1.10460\t1.10500\t1.10450\t1.10490\t98\t500\t10\n"
            "2024.01.02\t00:03:00\t1.10490\t1.10510\t1.10470\t1.10480\t64\t0\t11\n",
            encoding="utf-8",
        )

        # Single-file scan_folder & import_folder!
        scan = await market.write_data.scan_folder(mt5_file, {"market": "FX"})
        assert len(scan["files"]) == 1
        info = scan["files"][0]
        assert info["file"] == "EURUSD_M1.tsv"
        assert info["delimiter"] == "tab"
        assert info["preset"] == "mt5_bars"
        assert info["kind"] == "bars"
        assert info["timeframe"] == "1m"
        assert info["code"] == "EURUSD"
        assert info["rows"] == 3
        assert info["hasHeader"] is True
        assert len(info["sampleRows"]) == 3

        res = await market.write_data.import_folder(mt5_file, {"market": "FX"})
        assert res["rows"] == 3
        assert res["instruments"] == 1
        assert res["rejectedCount"] == 0

        key, = market.store.keys()
        assert key.capability == "ohlcv"
        assert key.timeframe == "1m"
        assert key.import_id == res["importId"]
        rows = market.store.read(key)
        assert [iso_of_ns(int(t)) for t in rows["time"]] == [
            "2024-01-02T00:01:00Z",
            "2024-01-02T00:02:00Z",
            "2024-01-02T00:03:00Z",
        ]
        # Row 0 & 2: <VOL>=0 -> falls back to <TICKVOL> (125, 64); Row 1: <VOL>=500 -> keeps 500
        assert rows["volume"].tolist() == [125.0, 500.0, 64.0]
        assert rows["spread"].tolist() == [12.0, 10.0, 11.0]

    run(scenario())


def test_mt5_ticks_export_to_quotes_series(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        tick_file = tmp_path / "XAUUSD_ticks.csv"
        tick_file.write_text(
            "<DATE>\t<TIME>\t<BID>\t<ASK>\t<LAST>\t<VOLUME>\t<FLAGS>\n"
            "2024.01.02\t00:00:01.123\t2063.10\t2063.40\t\t\t6\n"
            "2024.01.02\t00:00:01.123\t2063.15\t2063.45\t\t\t6\n"
            "2024.01.02\t00:00:02.500\t2063.20\t2063.50\t2063.35\t10\t6\n",
            encoding="utf-8",
        )

        scan = await market.write_data.scan_folder(tick_file, {"market": "FX"})
        assert len(scan["files"]) == 1
        info = scan["files"][0]
        assert info["kind"] == "quotes"
        assert info["preset"] == "mt5_ticks"
        assert info["timeframe"] is None
        assert info["rows"] == 3

        res = await market.write_data.import_folder(tick_file, {"market": "FX"})
        assert res["rows"] == 3
        assert res["instruments"] == 1

        key, = market.store.keys()
        assert key.capability == "quotes"
        assert key.price_basis == "last"
        assert key.session_scope == "continuous"
        assert key.timeframe is None
        assert key.import_id == res["importId"]

        rows = market.store.read(key)
        assert rows["time"].dtype == np.int64
        assert rows["bid"].dtype == np.float64
        assert rows["ask"].dtype == np.float64
        assert rows["flags"].dtype == np.int32
        assert len(rows["time"]) == 3
        assert rows["bid"].tolist() == [2063.10, 2063.15, 2063.20]
        assert rows["ask"].tolist() == [2063.40, 2063.45, 2063.50]
        assert rows["flags"].tolist() == [6, 6, 6]
        # Distinct quotes at identical millisecond timestamp must both be preserved
        assert int(rows["time"][0]) == int(rows["time"][1])
        assert int(rows["time"][0]) % NS == 123_000_000

        # Library must see 0 gaps for the imported quotes series
        from modules.market.backend.library import series_rows

        lib = series_rows(market, {})
        assert len(lib) == 1
        assert lib[0]["gaps"] == 0
        assert lib[0]["rows"] == 3

    run(scenario())


def test_headerless_space_ohlcv_quotes_trades_and_index_mapping(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])

        # 1. Headerless space-delimited OHLCV (Tickstory-like split date+time)
        hl_bars = tmp_path / "EURUSD_1m.txt"
        hl_bars.write_text(
            "2024.01.02 00:01:00 1.1000 1.1010 1.0990 1.1005 150\n"
            "2024.01.02 00:02:00 1.1005 1.1020 1.1000 1.1015 210\n"
            "2024.01.02 00:03:00 1.1015 1.1025 1.1010 1.1020 180\n",
            encoding="utf-8",
        )
        scan_b = await market.write_data.scan_folder(hl_bars, {"market": "FX"})
        assert scan_b["files"][0]["hasHeader"] is False
        assert scan_b["files"][0]["delimiter"] == "whitespace"
        assert scan_b["files"][0]["kind"] == "bars"
        assert scan_b["files"][0]["rows"] == 3
        assert len(scan_b["files"][0]["sampleRows"]) == 3
        res_b = await market.write_data.import_folder(hl_bars, {"market": "FX"})
        assert res_b["rows"] == 3

        # 2. Headerless quotes with explicit preset + 0-based index column mapping
        hl_quotes = tmp_path / "GBPUSD_q.txt"
        hl_quotes.write_text(
            "2024/01/02,09:00:00.250,1.2710,1.2712,4\n"
            "2024/01/02,09:00:00.500,1.2711,1.2713,6\n",
            encoding="utf-8",
        )
        q_spec = {
            "market": "FX",
            "kind": "quotes",
            "preset": "generic_quotes",
            "columns": {"date": "0", "timeOfDay": "1", "bid": "2", "ask": "3", "flags": "4"},
        }
        res_q = await market.write_data.import_folder(hl_quotes, q_spec)
        assert res_q["rows"] == 2
        q_key = next(k for k in market.store.keys() if k.import_id == res_q["importId"])
        assert q_key.capability == "quotes"
        q_rows = market.store.read(q_key)
        assert q_rows["bid"].tolist() == [1.2710, 1.2711]
        assert q_rows["flags"].tolist() == [4, 6]

        # 3. Headerless trade ticks with explicit index mapping
        hl_trades = tmp_path / "AAPL_trades.txt"
        hl_trades.write_text(
            "1704186000100 185.50 100 buy\n"
            "1704186000250 185.45 250 sell\n"
            "1704186000500 185.55 50 neutral\n",
            encoding="utf-8",
        )
        t_spec = {
            "market": "US",
            "kind": "trades",
            "preset": "generic_trades",
            "columns": {"time": "0", "price": "1", "size": "2", "side": "3"},
        }
        res_t = await market.write_data.import_folder(hl_trades, t_spec)
        assert res_t["rows"] == 3
        t_key = next(k for k in market.store.keys() if k.import_id == res_t["importId"])
        assert t_key.capability == "trades"
        assert t_key.session_scope == "continuous"
        assert t_key.timeframe is None
        t_rows = market.store.read(t_key)
        assert t_rows["price"].tolist() == [185.50, 185.45, 185.55]
        assert t_rows["size"].tolist() == [100.0, 250.0, 50.0]
        assert t_rows["side"].dtype == np.int8
        assert t_rows["side"].tolist() == [1, -1, 0]

        # 4. Unmapped custom header file returns problem + sampleRows so UI can map columns
        weird = tmp_path / "CUSTOM.csv"
        weird.write_text("col_a,col_b,col_c,col_d,col_e\n2024-01-02,10,12,9,11\n", encoding="utf-8")
        scan_bad = await market.write_data.scan_folder(weird, {"market": "US"})
        assert scan_bad["files"][0]["problem"]
        assert scan_bad["files"][0]["columns"] == ["col_a", "col_b", "col_c", "col_d", "col_e"]
        assert scan_bad["files"][0]["sampleRows"] == [["2024-01-02", "10", "12", "9", "11"]]

        # Now map via 0-based indices and succeed!
        fixed_spec = {
            "market": "US",
            "timeframe": "1d",
            "columns": {"time": "0", "open": "1", "high": "2", "low": "3", "close": "4"},
        }
        res_fixed = await market.write_data.import_folder(weird, fixed_spec)
        assert res_fixed["rows"] == 1

    run(scenario())


def test_sub_minute_1s_and_5s_bars_filename_and_gap_detection(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])

        # 1s bars: no timeframe in filename -> auto-detect 1s from timestamp gaps!
        f1s = tmp_path / "EURUSD.csv"
        f1s.write_text(
            "time,open,high,low,close,volume\n"
            "2024-01-02 10:00:00,1.1000,1.1002,1.0999,1.1001,10\n"
            "2024-01-02 10:00:01,1.1001,1.1003,1.1000,1.1002,12\n"
            "2024-01-02 10:00:02,1.1002,1.1004,1.1001,1.1003,15\n",
            encoding="utf-8",
        )
        scan_1s = await market.write_data.scan_folder(f1s, {"market": "FX"})
        assert scan_1s["files"][0]["timeframe"] == "1s"
        res_1s = await market.write_data.import_folder(f1s, {"market": "FX"})
        k1s = next(k for k in market.store.keys() if k.import_id == res_1s["importId"])
        assert k1s.timeframe == "1s"
        r1s = market.store.read(k1s)
        assert (r1s["close_time"] - r1s["time"]).tolist() == [NS, NS, NS]

        # 5s bars: MT5 S5 token in filename
        f5s = tmp_path / "XAUUSD_S5.txt"
        f5s.write_text(
            "2024.01.02 10:00:00 2060.0 2060.5 2059.8 2060.2 25\n"
            "2024.01.02 10:00:05 2060.2 2060.6 2060.1 2060.4 30\n",
            encoding="utf-8",
        )
        res_5s = await market.write_data.import_folder(f5s, {"market": "FX"})
        k5s = next(k for k in market.store.keys() if k.import_id == res_5s["importId"])
        assert k5s.timeframe == "5s"
        r5s = market.store.read(k5s)
        assert (r5s["close_time"] - r5s["time"]).tolist() == [5 * NS, 5 * NS]

    run(scenario())


def test_parquet_metadata_preview_and_streaming_import(tmp_path):
    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        pq_path = tmp_path / "MSFT_1m.parquet"
        n = 1000
        start_ns = 1_704_153_600 * NS  # 2024-01-02T00:00:00Z
        times = pa.array(np.arange(start_ns, start_ns + n * 60 * NS, 60 * NS, dtype=np.int64), type=pa.timestamp("ns", tz="UTC"))
        table = pa.table(
            {
                "time": times,
                "open": np.full(n, 370.0, dtype=np.float64),
                "high": np.full(n, 371.0, dtype=np.float64),
                "low": np.full(n, 369.5, dtype=np.float64),
                "close": np.full(n, 370.5, dtype=np.float64),
                "volume": np.full(n, 1000.0, dtype=np.float64),
            }
        )
        pq.write_table(table, pq_path)

        scan = await market.write_data.scan_folder(pq_path, {"market": "US"})
        assert scan["files"][0]["rows"] == n
        assert scan["files"][0]["timeframe"] == "1m"

        res = await market.write_data.import_folder(pq_path, {"market": "US"})
        assert res["rows"] == n
        key, = market.store.keys()
        stored = market.store.read(key)
        assert len(stored["time"]) == n
        assert float(stored["close"][0]) == 370.5

    run(scenario())


def test_fast_time_parser_formats_and_dst_safety():
    ny = ZoneInfo("America/New_York")
    parser = FastTimeParser(ny, ny)

    # Normal winter day (EST = UTC-5)
    ns_winter, d_only = parser.parse_split("2024.01.02", "09:30:00")
    assert not d_only and iso_of_ns(ns_winter) == "2024-01-02T14:30:00Z"

    # DST spring-forward day in US: 2024-03-10 (01:30 EST = 06:30Z, 03:30 EDT = 07:30Z)
    ns_before, _ = parser.parse_split("2024-03-10", "01:30:00")
    ns_after, _ = parser.parse_split("2024-03-10", "03:30:00")
    assert iso_of_ns(ns_before) == "2024-03-10T06:30:00Z"
    assert iso_of_ns(ns_after) == "2024-03-10T07:30:00Z"

    # Compact, slash, epoch s/ms/us/ns, fractional seconds, invalid calendar date
    ns_compact, _ = parser.parse_single("20240102 093000.125")
    assert ns_compact == ns_winter + 125_000_000
    ns_slash, is_d = parser.parse_single("2024/01/02")
    assert is_d and iso_of_ns(ns_slash) == "2024-01-02T05:00:00Z"
    assert parser.parse_single("2024-02-30") == (None, False)
    assert parser.parse_single("1704153600")[0] == 1_704_153_600 * NS
    assert parser.parse_single("1704153600123")[0] == 1_704_153_600_123 * 10**6
    assert parser.parse_single("1704153600123456")[0] == 1_704_153_600_123_456 * 1000


def test_large_file_arrow_fast_path_falls_back_cleanly_on_bad_rows(tmp_path):
    """Files >= 256 KB enter the PyArrow fast path; a batch containing bad rows must fall back
    cleanly to per-row rejection with exact line numbers while keeping all valid rows."""

    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        big_bad = tmp_path / "EURUSD_M1.tsv"
        n_rows = 6_000  # > 300 KB -> triggers Arrow streaming fast path
        lines = ["<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"]
        for i in range(n_rows):
            day = 1 + (i // 1440)
            rem = i % 1440
            hh, mm = rem // 60, rem % 60
            if i == 1234:
                lines.append(f"2024.02.30\t{hh:02d}:{mm:02d}:00\t1.10\t1.11\t1.09\t1.105\t10\t0\t5\n")
            elif i == 4321:
                lines.append(f"2024.01.{day:02d}\t{hh:02d}:{mm:02d}:00\t1.10\t1.11\t1.09\tn/a\t10\t0\t5\n")
            else:
                lines.append(f"2024.01.{day:02d}\t{hh:02d}:{mm:02d}:00\t1.10\t1.11\t1.09\t1.105\t10\t0\t5\n")
        big_bad.write_text("".join(lines), encoding="utf-8")
        assert big_bad.stat().st_size > 256 * 1024

        res = await market.write_data.import_folder(big_bad, {"market": "FX"})
        assert res["rows"] == n_rows - 2
        assert res["rejectedCount"] == 2
        assert [r["line"] for r in res["rejectedRows"]] == [1234 + 2, 4321 + 2]
        assert "2024.02.30" in res["rejectedRows"][0]["reason"]
        assert "close is not a number" in res["rejectedRows"][1]["reason"]

    run(scenario())


def test_large_100mb_space_delimited_file_fast_preview_and_bounded_streaming_import(tmp_path):
    """Real >100 MB (~1.85M rows) space-delimited file benchmark:
    - scan_folder must finish in < 0.5 seconds (sampled preview, never loads whole file)
    - import_folder must stream with bounded RAM (< 150 MB peak traced Python memory) and exact row count
    """

    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        large_file = tmp_path / "EURUSD_S1.txt"
        target_rows = 1_850_000  # ~100.5 MB (each row ~57 bytes)

        try:
            # Generate ~104 MB MT5/Tickstory-style space-delimited 1s bar file quickly (~21 days)
            header = "<DATE> <TIME> <OPEN> <HIGH> <LOW> <CLOSE> <TICKVOL> <VOL> <SPREAD>\n"
            with large_file.open("w", encoding="utf-8", buffering=4 * 1024 * 1024) as fh:
                fh.write(header)
                rows_written = 0
                day = 1
                while rows_written < target_rows:
                    date_str = f"2024.01.{day:02d}"
                    day_lines: list[str] = []
                    limit = min(86_400, target_rows - rows_written)
                    for sec in range(limit):
                        hh = sec // 3600
                        rem = sec % 3600
                        mm = rem // 60
                        ss = rem % 60
                        day_lines.append(
                            f"{date_str} {hh:02d}:{mm:02d}:{ss:02d} 1.1045 1.1049 1.1041 1.1047 12 0 10\n"
                        )
                    fh.writelines(day_lines)
                    rows_written += limit
                    day += 1

            file_size_mb = large_file.stat().st_size / (1024 * 1024)
            assert file_size_mb >= 100.0, f"Expected >= 100 MB test file, got {file_size_mb:.1f} MB"

            # 1. Fast sampled preview MUST finish in < 0.5 seconds
            t0 = time.perf_counter()
            scan = await market.write_data.scan_folder(large_file, {"market": "FX"})
            scan_elapsed = time.perf_counter() - t0
            assert scan_elapsed < 0.5, f"scan_folder took {scan_elapsed:.3f}s (must be < 0.5s)"
            assert len(scan["files"]) == 1
            info = scan["files"][0]
            assert info["delimiter"] == "whitespace"
            assert info["preset"] == "mt5_bars"
            assert info["timeframe"] == "1s"
            assert info["estimated"] is True
            assert len(info["sampleRows"]) == 3
            assert abs(info["rows"] - target_rows) / target_rows < 0.05

            # 2. Streaming chunked import with bounded memory (measure both real process RSS delta and traced Python heap)
            import ctypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", ctypes.c_ulong),
                    ("PageFaultCount", ctypes.c_ulong),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            def _rss_mb() -> float:
                if not hasattr(ctypes, "windll"):
                    return 0.0
                counters = _ProcessMemoryCounters()
                counters.cb = ctypes.sizeof(counters)
                kernel32 = ctypes.windll.kernel32
                psapi = ctypes.windll.psapi
                if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                    return counters.WorkingSetSize / (1024 * 1024)
                return 0.0

            rss_before = _rss_mb()
            tracemalloc.start()
            t1 = time.perf_counter()
            try:
                res = await market.write_data.import_folder(large_file, {"market": "FX"})
                import_elapsed = time.perf_counter() - t1
                _current, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            rss_after = _rss_mb()

            peak_mb = peak_bytes / (1024 * 1024)
            rss_delta_mb = max(0.0, rss_after - rss_before)
            assert res["rows"] == target_rows
            assert res["instruments"] == 1
            assert res["rejectedCount"] == 0
            assert peak_mb < 150.0, f"Peak traced memory was {peak_mb:.1f} MB (limit 150 MB)"

            key, = market.store.keys()
            ptr = market.store.pointer(key)
            assert ptr is not None
            assert int(ptr["rows"]) == target_rows
            print(
                f"\n[U-03 100MB Benchmark] size={file_size_mb:.1f}MB rows={target_rows:,} "
                f"scan={scan_elapsed * 1000:.1f}ms import={import_elapsed:.2f}s "
                f"peak_py_ram={peak_mb:.1f}MB rss_delta={rss_delta_mb:.1f}MB"
            )
        finally:
            large_file.unlink(missing_ok=True)

    run(scenario())


def test_imported_quotes_and_trades_library_detail_and_export_seam(tmp_path):
    """Imported quotes/trades preserve capability & sessionScope across Library, Detail, Selections, and Export."""
    async def scenario():
        from modules.market.backend.panel_parts import library as panel_lib

        market = Market(None, tmp_path / "m_qt", sources=[])
        try:
            q_file = tmp_path / "EURUSD_quotes.csv"
            q_file.write_text(
                "time,bid,ask\n"
                "2026-01-05 09:00:00.100,1.0801,1.0803\n"
                "2026-01-05 09:00:01.200,1.0802,1.0804\n",
                encoding="utf-8",
            )
            res = await market.write_data.import_folder(q_file, {"market": "FX", "kind": "quotes", "symbol": "EURUSD"})
            assert res["rows"] == 2
            import_id = res["importId"]

            # Library view & rows carry capability='quotes' and sessionScope='continuous'.
            view = panel_lib.library_view(market.panel)
            ds = next(d for d in view["datasets"] if d["importId"] == import_id)
            assert ds["capability"] == "quotes"

            rows_page = panel_lib.library_rows(market, ds["id"], "", 0)
            cols = rows_page["series"]["columns"]
            row_dict = dict(zip(cols, rows_page["series"]["rows"][0], strict=True))
            assert row_dict["capability"] == "quotes"
            assert row_dict["sessionScope"] == "continuous"

            # Detail succeeds without 404 even when sessionScope is omitted for FX quotes.
            detail = await panel_lib.build_detail(market, {
                "instrumentId": row_dict["instrumentId"],
                "capability": "quotes",
                "importId": import_id,
            })
            assert detail["rows"] == 2
            assert len(detail["latest"]) == 2

            # build_selections + Exports write valid quotes file with 2 rows.
            selections = panel_lib.build_selections(market, {"series": [row_dict]})
            assert selections[0]["series"]["capability"] == "quotes"
            assert selections[0]["series"]["sessionScope"] == "continuous"
            out_dir = tmp_path / "out"
            exported = await market.exports.export({
                "selections": selections,
                "format": "parquet",
                "fill": "none",
                "destination": {"folder": str(out_dir)},
            })
            assert len(exported["files"]) == 1
            assert exported["files"][0]["rows"] == 2
        finally:
            await market.close()

    run(scenario())


def test_cross_chunk_unordered_duplicate_and_arrow_midfile_fallback(tmp_path, monkeypatch):
    """Out-of-order chunk-2 duplicates of chunk-1 bars are rejected, and ragged rows mid-CSV fall back cleanly."""
    from modules.market.backend import import_parser
    from modules.market.backend import imports as market_imports

    async def scenario():
        market = Market(None, tmp_path / "m_edge", sources=[])
        try:
            # 1. Cross-chunk duplicate: chunk 1 sorted (bars 0..3), chunk 2 repeats bar 1 (out of order).
            monkeypatch.setattr(market_imports, "CHUNK_ROWS", 4)
            dup_csv = tmp_path / "AAPL.csv"
            dup_csv.write_text(
                "time,open,high,low,close,volume\n"
                "2026-01-05 14:30:00,100,101,99,100.5,10\n"
                "2026-01-05 14:31:00,101,102,100,101.5,10\n"
                "2026-01-05 14:32:00,102,103,101,102.5,10\n"
                "2026-01-05 14:33:00,103,104,102,103.5,10\n"
                "2026-01-05 14:31:00,101,102,100,101.5,10\n"
                "2026-01-05 14:34:00,104,105,103,104.5,10\n",
                encoding="utf-8",
            )
            res = await market.write_data.import_folder(dup_csv, {"market": "US", "timeframe": "1m"})
            assert res["rows"] == 5
            assert res["rejectedCount"] == 1

            # 2. Arrow CSV mid-file ArrowInvalid fallback (ragged line in 2nd block on >256KB file).
            ragged_csv = tmp_path / "MSFT.csv"
            header = "time,open,high,low,close,volume\n"
            t0 = int(datetime(2026, 1, 5, 14, 30, 0, tzinfo=UTC).timestamp())
            lines = [header]
            for i in range(6000):
                ts = datetime.fromtimestamp(t0 + i, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"{ts},100.0,101.0,99.0,100.5,10\n")
            # Inject one ragged row with extra columns past the 256 KB threshold, followed by valid rows.
            lines.append("2026-01-05 16:30:00,100.0,101.0,99.0,100.5,10,EXTRA1,EXTRA2\n")
            for i in range(6001, 6011):
                ts = datetime.fromtimestamp(t0 + i, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f"{ts},100.0,101.0,99.0,100.5,10\n")
            ragged_csv.write_text("".join(lines), encoding="utf-8")
            assert ragged_csv.stat().st_size > import_parser.PREVIEW_BYTES
            res2 = await market.write_data.import_folder(ragged_csv, {"market": "US", "timeframe": "1s"})
            # All 6010 valid rows (plus the extra-column row whose first 6 columns parse cleanly) are imported without crash!
            assert res2["rows"] >= 6010
        finally:
            await market.close()

    run(scenario())


def test_import_timestamp_interval_beats_filename_token_and_infers_fx_pair(tmp_path):
    """Observed bar timestamps take precedence over misleading filename tokens (e.g. _M1_ on 1s bars),
    and 6-letter FX pairs like EURUSD infer FX market automatically when unspecified."""

    async def scenario():
        market = Market(None, tmp_path / "market", sources=[])
        try:
            mt5_1s = tmp_path / "XAUUSD_M1_MT5_SPACE.txt"
            mt5_1s.write_text(
                "<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
                "2025.01.01\t00:00:00\t2650.0\t2650.2\t2649.9\t2650.1\t10\t0\t15\n"
                "2025.01.01\t00:00:01\t2650.1\t2650.3\t2650.0\t2650.2\t11\t0\t15\n"
                "2025.01.01\t00:00:02\t2650.2\t2650.4\t2650.1\t2650.3\t12\t0\t15\n",
                encoding="utf-8",
            )
            scanned = await market.write_data.scan_folder(mt5_1s, {})
            assert scanned["files"][0]["timeframe"] == "1s"
            assert scanned["files"][0]["market"] == "FX"

            quotes_fx = tmp_path / "EURUSD_QUOTES_SAMPLE.csv"
            quotes_fx.write_text(
                "datetime,bid,ask,bid_size,ask_size\n"
                "2025-01-10T09:00:00Z,1.08500,1.08512,100000,120000\n"
                "2025-01-10T09:00:01Z,1.08505,1.08517,100000,120000\n",
                encoding="utf-8",
            )
            scanned_q = await market.write_data.scan_folder(quotes_fx, {})
            assert scanned_q["files"][0]["kind"] == "quotes"
            assert scanned_q["files"][0]["market"] == "FX"
            assert scanned_q["files"][0]["code"] == "EURUSD"
        finally:
            await market.close()

    run(scenario())
