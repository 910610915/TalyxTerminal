"""A-share consolidated, cumulative statements. Never infer a historical vintage from period end."""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta, timezone
from weakref import WeakValueDictionary

from .common import MarketError
from .sources.eastmoney import DATACENTER_URL

MAIN = "RPT_F10_FINANCE_MAINFINADATA"
BACKUP = "RPT_LICO_FN_CPD"
CN = timezone(timedelta(hours=8))
SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
# CNY totals, percentages in percentage points and per-share amounts in CNY/share.
FIELDS = {
    "revenue": ("TOTALOPERATEREVE", "TOTAL_OPERATE_INCOME"),
    "revenueYoY": ("TOTALOPERATEREVETZ", "YSTZ"),
    "netIncome": ("PARENTNETPROFIT", "PARENT_NETPROFIT"),
    "netIncomeYoY": ("PARENTNETPROFITTZ", "SJLTZ"),
    "coreIncome": ("KCFJCXSYJLR", None),
    "coreIncomeYoY": ("KCFJCXSYJLRTZ", None),
    "operatingCashFlow": ("NETCASH_OPERATE_PK", None),
    "assets": ("TOTAL_ASSETS_PK", None),
    "liabilities": ("LIABILITY", None),
    "equity": ("TOTAL_EQUITY_PK", None),
    "debtRatio": ("ZCFZL", None),
    "currentRatio": ("LD", None),
    "grossMargin": ("XSMLL", "XSMLL"),
    "roe": ("ROEJQ", "WEIGHTAVG_ROE"),
    "eps": ("EPSJB", "BASIC_EPS"),
    "bookValuePerShare": ("BPS", "BPS"),
    "operatingCashFlowPerShare": ("MGJYXJJE", "MGJYXJJE"),
}
DETAIL = (
    "periodEnd",
    "periodLabel",
    "periodScope",
    "reportedDate",
    "currency",
    "revenue",
    "revenueYoY",
    "netIncome",
    "netIncomeYoY",
    "roe",
    "eps",
)


def number(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (ValueError, TypeError, OverflowError):
        return None


def day(value):
    return date.fromisoformat(str(value)[:10])


def normalize(symbol, source, payload, seen):
    if (
        not isinstance(payload, dict)
        or payload.get("success") is False
        or payload.get("code") not in (None, 0, "0")
    ):
        return [], ["provider_error"]
    result = payload.get("result")
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, list):
        return [], ["invalid_response"]
    alt = source == BACKUP
    today = datetime.fromtimestamp(seen / 1000, CN).date()
    periods, conflicts, issues = {}, set(), set()
    for item in data:
        if (
            not isinstance(item, dict)
            or item.get("SECUCODE") != symbol
            or item.get("SECURITY_CODE", symbol[:6]) != symbol[:6]
            or item.get("CURRENCY", "CNY" if alt else None) != "CNY"
        ):
            issues.add("identity_or_currency")
            continue
        try:
            end = day(item["REPORTDATE" if alt else "REPORT_DATE"])
            notice = day(item["NOTICE_DATE"])
            updated = day(item["UPDATE_DATE"]) if item.get("UPDATE_DATE") else None
        except (KeyError, ValueError):
            issues.add("invalid_date")
            continue
        label = str(item.get("DATATYPE" if alt else "REPORT_DATE_NAME") or end)
        if (
            not end <= notice <= today
            or (updated and updated > today)
            or (end.month, end.day) not in {(3, 31), (6, 30), (9, 30), (12, 31)}
            or "单季" in label
            or "单季" in str(item.get("REPORT_TYPE"))
        ):
            issues.add("invalid_period")
            continue
        metrics = {k: number(item.get(keys[int(alt)])) for k, keys in FIELDS.items()}
        if metrics["revenue"] is None or metrics["netIncome"] is None:
            issues.add("missing_totals")
            continue
        a, debt, equity = (metrics[k] for k in ("assets", "liabilities", "equity"))
        if a is not None and debt is not None and equity is not None:
            if a <= 0 or not math.isclose(a, debt + equity, abs_tol=0.02, rel_tol=1e-9):
                issues.add("unbalanced")
                for k in ("assets", "liabilities", "equity", "debtRatio"):
                    metrics[k] = None
            elif (
                metrics["debtRatio"] is not None
                and abs(metrics["debtRatio"] - debt / a * 100) > 0.01
            ):
                metrics["debtRatio"] = None
                issues.add("inconsistent_ratio")
        row = dict(
            periodEnd=str(end),
            periodLabel=label,
            periodScope="cumulative",
            currency="CNY",
            reportedDate=str(notice),
            updatedDate=str(updated) if updated else None,
            source=source,
            **metrics,
        )
        if end in periods and periods[end] != row:
            conflicts.add(end)
            issues.add("duplicate_conflict")
        periods[end] = row
    # Vendor growth fields may refer to an earlier, unrevised comparison base.
    # Keep them separate from growth recalculated from this single vintage.
    reports = []
    for end in sorted(periods.keys() - conflicts, reverse=True)[:8]:
        row = periods[end]
        previous = end.replace(year=end.year - 1)
        prior = periods.get(previous) if previous not in conflicts else None
        row["comparisonPeriod"] = str(previous) if prior else None
        for name in ("revenue", "netIncome", "coreIncome"):
            key = name + "YoY"
            supplied = row[key]
            row["vendor" + key[0].upper() + key[1:]] = supplied
            base = prior[name] if prior else None
            row["prior" + name[0].upper() + name[1:]] = base
            row[key] = None
            if base and row[name] is not None:
                row[key] = number((row[name] - base) / abs(base) * 100)
        reports.append(row)
    return reports, sorted(issues)


class Fundamentals:
    """One store per Market. The first local observation gates each distinct revision."""

    ttl_ms = 1800_000

    def __init__(self, root, board, clock=lambda: time.time_ns() // 1_000_000):
        self.path = root / "fundamentals.sqlite"
        self.board = board
        self.clock = clock
        self.locks = WeakValueDictionary()
        self.checked = {}

    def save(self, symbol, rows, seen):
        retained = False
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS statements (
                       id INTEGER PRIMARY KEY, symbol TEXT, period TEXT, seen INTEGER, payload TEXT)""")
            db.execute(
                "CREATE INDEX IF NOT EXISTS statement_time ON statements(symbol,period,seen DESC,id DESC)"
            )
            for row in rows:
                period = row["periodEnd"]
                old = db.execute(
                    "SELECT seen,payload FROM statements WHERE symbol=? AND period=? "
                    "ORDER BY seen DESC,id DESC LIMIT 1",
                    (symbol, period),
                ).fetchone()
                encoded = json.dumps(row, ensure_ascii=False, sort_keys=True, allow_nan=False)
                if old:
                    prior = json.loads(old[1])
                    if old[1] == encoded:
                        continue
                    previous_date = prior["updatedDate"] or prior["reportedDate"]
                    incoming_date = row["updatedDate"] or row["reportedDate"]
                    if (
                        old[0] > seen
                        or previous_date > incoming_date
                        or (
                            previous_date == incoming_date
                            and prior["source"] == MAIN
                            and row["source"] == BACKUP
                        )
                    ):
                        retained = True
                        continue
                db.execute(
                    "INSERT INTO statements(symbol,period,seen,payload) VALUES(?,?,?,?)",
                    (symbol, period, seen, encoded),
                )
        return retained

    def history(self, symbol, cutoff):
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute(
                """SELECT seen,payload FROM (
                SELECT seen,payload,period,row_number() OVER (PARTITION BY period ORDER BY seen DESC,id DESC) AS n
                FROM statements WHERE symbol=? AND seen<=?)
                WHERE n=1 ORDER BY period DESC LIMIT 8""",
                (symbol, cutoff),
            )
            return [dict(json.loads(raw), availableAt=seen) for seen, raw in rows]

    def archive(self, symbols, cursor=0, through=None):
        if not self.path.exists():
            return dict(through=0, nextCursor=None, rows=[])
        with closing(sqlite3.connect(self.path)) as db:
            if through is None:
                through = db.execute("SELECT coalesce(max(id),0) FROM statements").fetchone()[0]
            batch = db.execute(
                """SELECT id,symbol,period,seen,payload FROM statements
                WHERE id>? AND id<=? AND symbol IN (SELECT value FROM json_each(?)) ORDER BY id LIMIT 501""",
                (cursor, through, json.dumps(symbols)),
            ).fetchall()
        return dict(
            through=through,
            nextCursor=batch[499][0] if len(batch) > 500 else None,
            rows=[
                dict(
                    symbol=s,
                    kind="fundamentals",
                    key=p,
                    availableAt=t,
                    row=dict(json.loads(raw), availableAt=t),
                )
                for _, s, p, t, raw in batch[:500]
            ],
        )

    async def _fetch(self, symbol, timeout):
        b = self.board
        issues = []
        for source in (MAIN, BACKUP):
            params = dict(
                reportName=source,
                columns="ALL",
                filter=f'(SECUCODE="{symbol}")',
                pageNumber="1",
                pageSize="12",
                sortTypes="-1",
                sortColumns="REPORTDATE" if source == BACKUP else "REPORT_DATE",
            )
            try:
                if b.fin_summary_url == DATACENTER_URL:
                    payload = await b._dc_json(params, timeout=timeout)
                else:
                    payload = await b.market.egress.json(
                        "eastmoney", b.fin_summary_url, params=params, timeout=timeout
                    )
            except (MarketError, OSError, ValueError, RuntimeError, TimeoutError):
                issues.append("transport_error")
                continue
            seen = self.clock()
            rows, problems = normalize(symbol, source, payload, seen)
            issues.extend(problems)
            if rows:
                if await asyncio.to_thread(self.save, symbol, rows, seen):
                    issues.append("retained_version")
                return seen, issues + (["fallback"] if source == BACKUP else [])
        return None, issues + ["no_valid_reports"]

    async def read(self, symbol, as_of=None, *, timeout=8.0):
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            raise ValueError("Expected an A-share symbol with its exchange suffix")
        issues, checked = [], None
        cutoff = self.clock()
        if as_of is not None:
            instant = datetime.fromisoformat(as_of.replace("Z", "+00:00"))
            if instant.tzinfo is None:
                raise ValueError("asOf requires a time zone")
            delta = instant - datetime(1970, 1, 1, tzinfo=UTC)
            cutoff = min(cutoff, delta // timedelta(milliseconds=1))
        elif not self.board._source_enabled("eastmoney") or not self.board._can_refresh(
            self.board.fin_summary_url
        ):
            issues = ["offline"]
        else:
            lock = self.locks.setdefault(symbol, asyncio.Lock())
            async with lock:
                attempt, checked, issues = self.checked.get(symbol, (None, None, []))
                ttl = self.ttl_ms if checked and "fallback" not in issues else 60_000
                if attempt is None or not 0 <= self.clock() - attempt < ttl:
                    try:
                        checked, issues = await asyncio.wait_for(
                            self._fetch(symbol, timeout / 2), timeout
                        )
                    except (TimeoutError, OSError, sqlite3.Error):
                        checked, issues = None, ["refresh_failed"]
                    self.checked[symbol] = (self.clock(), checked, issues)
                cutoff = self.clock()
        try:
            rows = await asyncio.to_thread(self.history, symbol, cutoff)
        except (sqlite3.Error, OSError, ValueError, TypeError):
            rows, issues = [], [*issues, "archive_error"]
        status = (
            "missing"
            if not rows
            else "historical"
            if as_of is not None
            else "stale"
            if checked is None
            else "partial"
            if issues
            else "ok"
        )
        return dict(
            symbol=symbol,
            asOf=as_of,
            checkedAt=checked,
            status=status,
            issues=sorted(set(issues)),
            rows=rows,
        )
