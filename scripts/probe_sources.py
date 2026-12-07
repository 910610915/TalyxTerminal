"""Standalone read-only live probe for free Market external sources.

Not part of pytest or CI. Run manually before a release to catch upstream URL,
channel, or schema changes across free unauthenticated sources.

Dynamically reads ``Market.registry.entries`` (zero hardcoded URLs), skips
credential-required / usage-billed / local-program sources so it never incurs
charges or launches desktop terminals, and skips CN-domestic-only sources by
default unless ``--include-cn`` is explicitly passed (respecting dev-machine
TUN network boundaries).

Usage:
    python -B scripts/probe_sources.py [--include-cn] [--sources binance,okx] [--strict] [--json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "sdk") not in sys.path:
    sys.path.insert(0, str(ROOT / "sdk"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.market.backend.app import Market  # noqa: E402

# Sources whose endpoints block or rate-ban non-mainland/TUN developer egress.
CN_DOMESTIC_SOURCES = frozenset({"baostock", "eastmoney", "sina", "tencent"})


def _classify(raw: dict[str, Any]) -> tuple[str, str]:
    """Classify a SourceAdmin.probe() result into a clear operational bucket."""
    unreachable = raw.get("unreachable")
    status = raw.get("httpStatus")
    failed = raw.get("failed") or []
    if raw.get("passed", 0) >= 1 and unreachable is None and not failed:
        return "ok", f"{raw.get('latencyMs')}ms"
    if status in (403, 451):
        return "region_blocked", f"HTTP {status}"
    if unreachable == "rate_limited" or status == 429:
        return "rate_limited", f"HTTP {status or 429}"
    if unreachable == "local_program_off":
        return "skipped_local_program", "local desktop program not running"
    if unreachable == "timeout":
        return "timeout", "timed out"
    if unreachable == "network_unreachable":
        return "network_unreachable", "network unreachable"
    if failed:
        detail = str(failed[0].get("detail") or failed[0].get("check") or "failed")[:140]
        if "check your network or proxy" in detail.lower() or "can't reach" in detail.lower():
            return "network_unreachable", detail
        return "protocol_failed", detail
    return "protocol_failed", f"{unreachable or 'unknown'} (HTTP {status})"


async def _run_probes(
    data_dir: Path,
    *,
    include_cn: bool,
    only_sources: set[str] | None,
) -> list[dict[str, Any]]:
    market_root = data_dir / "modules" / "market"
    market = Market(None, market_root, user_dir=data_dir / "module-files" / "market")
    results: list[dict[str, Any]] = []
    try:
        entries = sorted(market.registry.entries.items())
        to_probe: list[str] = []
        for source_id, entry in entries:
            if only_sources is not None and source_id not in only_sources:
                continue
            desc = entry.descriptor
            if desc.get("credentials") == "required" or getattr(entry.source, "usage_billed", False):
                results.append({
                    "source": source_id,
                    "status": "skipped_paid_or_key",
                    "detail": "requires credentials or usage billing",
                    "latencyMs": None,
                })
                continue
            if hasattr(entry.source, "launch_plan") or desc.get("kind") == "gateway" or desc.get("credentials") == "local":
                results.append({
                    "source": source_id,
                    "status": "skipped_local_program",
                    "detail": "local desktop program gateway",
                    "latencyMs": None,
                })
                continue
            if not market.registry.configured(entry):
                results.append({
                    "source": source_id,
                    "status": "skipped_not_configured",
                    "detail": "requires optional local setting/contact",
                    "latencyMs": None,
                })
                continue
            if not include_cn and source_id in CN_DOMESTIC_SOURCES:
                results.append({
                    "source": source_id,
                    "status": "skipped_cn_domestic",
                    "detail": "pass --include-cn on a mainland direct connection",
                    "latencyMs": None,
                })
                continue
            to_probe.append(source_id)

        sem = asyncio.Semaphore(4)

        async def _probe_one(sid: str) -> dict[str, Any]:
            async with sem:
                entry = market.registry.entry(sid)
                if entry.coverage is None:
                    try:
                        entry.coverage = await asyncio.wait_for(entry.source.describe(sid), 10.0)
                    except Exception:  # noqa: BLE001 - let admin.probe report the concrete error
                        pass
                raw = await market.admin.probe(sid)
                bucket, detail = _classify(raw)
                return {
                    "source": sid,
                    "status": bucket,
                    "detail": detail,
                    "latencyMs": raw.get("latencyMs"),
                    "httpStatus": raw.get("httpStatus"),
                }

        probed = await asyncio.gather(*(_probe_one(sid) for sid in to_probe))
        results.extend(probed)
        results.sort(key=lambda item: item["source"])
        return results
    finally:
        await market.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--include-cn", action="store_true", help="Also probe CN domestic sources (run from direct CN egress).")
    parser.add_argument("--sources", default="", help="Optional comma-separated subset of source IDs.")
    parser.add_argument("--strict", action="store_true", help="Exit 1 if any probed source is not 'ok'.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output.")
    args = parser.parse_args(argv)

    only_sources = {s.strip() for s in args.sources.split(",") if s.strip()} or None
    data_dir = (ROOT / "output" / "trial" / "probe-sources").resolve()
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    try:
        rows = asyncio.run(_run_probes(data_dir, include_cn=args.include_cn, only_sources=only_sources))
    finally:
        if data_dir.exists():
            shutil.rmtree(data_dir, ignore_errors=True)

    if args.as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        print(f"{'SOURCE':<18} {'STATUS':<22} DETAIL")
        print("-" * 72)
        for row in rows:
            print(f"{row['source']:<18} {row['status']:<22} {row['detail']}")
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["status"]] = counts.get(row["status"], 0) + 1
        print("-" * 72)
        print("SUMMARY:", ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    probed_rows = [r for r in rows if not r["status"].startswith("skipped_")]
    if args.strict:
        return 0 if all(r["status"] == "ok" for r in probed_rows) else 1
    return 0 if not any(r["status"] == "protocol_failed" for r in probed_rows) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
