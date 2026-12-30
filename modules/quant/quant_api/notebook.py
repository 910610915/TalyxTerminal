"""Notebook interactive API submodule for ``talyx_quant`` (Python 3.13 single environment).

Design invariants:
- Zero module-level mutable global state.
- ``q.data(...)`` freezes raw OHLCV + real ``turnover`` + exact float64 ``mp``/``mv`` via
  ``quant.freeze_research_bars``, reads frozen ``bars.parquet`` + ``info`` ``FileRef``, and
  computes local adjusted views via ``ResearchData``.
- ``q.run(...)`` reads frozen run materials & metrics via ``quant.read_run`` and
  ``quant.read_run_table``.
- ``q.backtest(...)`` stages any ``temp_signal`` DataFrame as Parquet inside Quant's
  per-``run_id`` private staging directory (``TALYX_RUN_STAGING_DIR``, NEVER system TEMP),
  starts ``quant.start_run(mode="notebook_backtest")``, polls ``platform.tasks.get(taskId)``,
  cancels via ``platform.tasks.cancel(taskId)`` on ``KeyboardInterrupt``, cleans staging on exit,
  and returns a ``RunHandle``.
- ``q.library.read(...)`` and ``q.library.publish(...)`` enforce explicit ``availableAt`` /
  ``timing_rule`` (or strategy-returns ``currency``/``calendar_id``/``net_of_cost``), stage
  Parquet in Quant's per-``run_id`` private staging directory (never 16 MB JSON frames, never
  system TEMP), poll ``platform.tasks.get(taskId)``, and guarantee staging file cleanup.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import time
import warnings
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd

if __package__ and "." in __package__:
    from ..native.i18n import t
else:
    from native.i18n import t
from .research import ResearchData

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_INSTANT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$")
_VALID_ADJUSTMENTS = ("raw", "split", "split_dividend")
_VALID_TIMING_RULES = ("closeAt", "openAt")
_VALID_NON_TRADING_RULES = ("previous_close", "error")
_TERMINAL_TASK_STATES = frozenset({"completed", "failed", "cancelled", "interrupted"})


def _channel():
    from talyx_call import call

    return call


def _iso_date_or_instant(value: Any, *, field: str) -> str:
    """Validate an ISO YYYY-MM-DD date or timezone-aware ISO8601 instant without losing zone."""
    if isinstance(value, bool):
        raise TypeError(f"{field} must be a date/timestamp string or datetime.date, not bool")
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            raise ValueError(f"{field} datetime must include timezone info (or pass YYYY-MM-DD)")
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if not isinstance(value, str):
        raise TypeError(f"{field} must be a YYYY-MM-DD date or ISO8601 timestamp string")
    text = value.strip()
    if _ISO_DATE_RE.match(text):
        dt.date.fromisoformat(text)
        return text
    if _ISO_INSTANT_RE.match(text):
        dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
        return text
    raise ValueError(
        f"Invalid {field} value {value!r}; expected 'YYYY-MM-DD' or timezone-aware ISO8601 timestamp."
    )


def _staging_dir() -> Path:
    """Return Quant's per-run private staging directory (NEVER falls back to system TEMP)."""
    raw = os.environ.get("TALYX_RUN_STAGING_DIR", "").strip()
    if not raw:
        raise RuntimeError(
            "Notebook private staging directory (TALYX_RUN_STAGING_DIR) is not set; "
            "run inside a TALYX notebook kernel or pass an explicit workspace file path."
        )
    target = Path(raw).resolve()
    target.mkdir(parents=True, exist_ok=True)
    return target


def _cleanup_staging_file(path: Path | None) -> None:
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return


def _wait_task(
    task_id: str,
    *,
    poll_interval: float = 0.25,
    on_progress=None,
) -> tuple[Any, dict[str, Any]]:
    """Poll ``platform.tasks.get(taskId)`` until terminal state; cancel on ``KeyboardInterrupt``."""
    call = _channel()
    last_progress: dict[str, Any] = {}
    try:
        while True:
            state = call("platform.tasks.get", {"taskId": task_id}, timeout=None)
            progress = state.get("progress")
            if isinstance(progress, dict):
                last_progress = dict(progress)
                if on_progress is not None:
                    on_progress(last_progress)
            status = state.get("state")
            if status in _TERMINAL_TASK_STATES:
                if status != "completed":
                    err = state.get("error") or {}
                    message = err.get("message") if isinstance(err, dict) else None
                    raise RuntimeError(message or f"Task {task_id} ended with state '{status}'")
                return state.get("result"), last_progress
            if poll_interval > 0:
                time.sleep(poll_interval)
    except KeyboardInterrupt:
        call("platform.tasks.cancel", {"taskId": task_id}, timeout=10)
        raise


def _frame_from_table_response(answer: dict[str, Any]) -> pd.DataFrame:
    file_ref = answer.get("file")
    if isinstance(file_ref, dict) and file_ref.get("path"):
        return pd.read_parquet(file_ref["path"])
    cols = [c["name"] if isinstance(c, dict) else str(c) for c in (answer.get("columns") or [])]
    rows = answer.get("rows") or []
    return pd.DataFrame(rows, columns=cols if cols else None)


def _format_metric_value(key: str, value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        sign = "\u2212" if value < 0 else ""
        mag = abs(float(value))
        lower = key.lower()
        if any(tok in lower for tok in ("cagr", "return", "drawdown", "turnover", "longshort", "vol")):
            return f"{sign}{mag * 100:.1f}%"
        if "ic" in lower:
            return f"{'+' if value > 0 else sign}{mag:.4f}"
        return f"{sign}{mag:.2f}"
    return str(value)


class RunHandle:
    """Stateless handle to a Quant run's frozen summary, materials, and tables."""

    def __init__(
        self,
        summary: dict[str, Any],
        materials: dict[str, Any] | None = None,
        *,
        tables: dict[str, pd.DataFrame] | None = None,
        data_view: ResearchData | None = None,
        report: dict[str, Any] | None = None,
    ):
        self._summary = dict(summary)
        self._materials = dict(materials or {})
        self.cell: int | None = self._summary.get("cell")
        self._data_cache: ResearchData | None = data_view
        self._table_cache: dict[str, pd.DataFrame] = {k: v.copy() for k, v in (tables or {}).items()}
        self._report: dict[str, Any] | None = report
        self._in_memory: bool = bool(tables is not None or report is not None)

    @property
    def run_id(self) -> str:
        return str(self._summary.get("runId") or self._materials.get("runId") or "")

    @property
    def object_id(self) -> str:
        return str(self._summary.get("objectId") or self._materials.get("objectId") or "")

    @property
    def kind(self) -> str:
        return str(self._summary.get("objectKind") or self._materials.get("objectKind") or "")

    @property
    def run_kind(self) -> str:
        return str(self._summary.get("runKind") or self._materials.get("runKind") or "single")

    @property
    def number(self) -> int:
        return int(self._summary.get("number") or 0)

    @property
    def state(self) -> str:
        return str(self._summary.get("state") or self._materials.get("state") or "")

    @property
    def name(self) -> str:
        return str(self._summary.get("name") or "")

    @property
    def freeze_id(self) -> str | None:
        return self._summary.get("freezeId") or self._materials.get("freezeId")

    @property
    def metrics(self) -> dict[str, Any]:
        return dict(self._summary.get("metrics") or {})

    @property
    def warnings(self) -> list[dict[str, Any]]:
        return list(self._summary.get("warnings") or [])

    @property
    def summary(self) -> dict[str, Any]:
        return dict(self._summary)

    @property
    def materials(self) -> dict[str, Any]:
        return dict(self._materials)

    @property
    def until_latest(self) -> bool:
        return bool(self._summary.get("untilLatest", True))

    @property
    def resolved_until(self) -> str | None:
        return self._summary.get("resolvedUntil")

    @property
    def files(self) -> list[str]:
        return [str(item["name"]) for item in (self._materials.get("files") or []) if isinstance(item, dict) and item.get("name")]

    @property
    def data(self) -> ResearchData:
        if self._data_cache is None:
            bars_path = self._materials.get("barsPath")
            info_path = self._materials.get("infoPath")
            if not bars_path or not info_path:
                raise AttributeError(f"Run {self.run_id!r} has no frozen bars material.")
            bars_df = pd.read_parquet(bars_path)
            info_file = Path(info_path)
            info = json.loads(info_file.read_text(encoding="utf-8"))
            loaded_extras: dict[str, Any] = {}
            freeze_root = info_file.parent
            for extra_key, part in (info.get("extras") or {}).items():
                if not isinstance(part, dict) or not part.get("file"):
                    continue
                extra_path = freeze_root / str(part["file"])
                if not extra_path.is_file():
                    continue
                if part.get("format") == "parquet" or extra_path.suffix.lower() == ".parquet":
                    import pyarrow.parquet as pq

                    tbl = pq.read_table(extra_path)
                    loaded_extras[f"__table__:{extra_key}"] = tbl
                    loaded_extras[extra_key] = tbl.to_pandas()
                else:
                    try:
                        loaded_extras[extra_key] = json.loads(extra_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
            view = ResearchData(bars_df, info, extras=loaded_extras or None)
            view.readable = True
            self._data_cache = view
        return self._data_cache

    def table(
        self,
        name: str,
        *,
        cell: int | None = None,
        start: str | None = None,
        end: str | None = None,
        date: str | None = None,
        filter: dict[str, Any] | None = None,
    ) -> pd.DataFrame:
        """Read a run table via ``quant.read_run_table`` (or from in-memory notebook run tables)."""
        if self._in_memory:
            if name in self._table_cache:
                return self._table_cache[name].copy()
            raise KeyError(f"Table {name!r} is not available on this in-memory run.")
        payload: dict[str, Any] = {"runId": self.run_id, "table": name, "format": "file"}
        selected = self.cell if cell is None else cell
        if selected is not None:
            payload["cell"] = selected
        if start is not None:
            payload["start"] = _iso_date_or_instant(start, field="start")
        if end is not None:
            payload["end"] = _iso_date_or_instant(end, field="end")
        if date is not None:
            payload["date"] = _iso_date_or_instant(date, field="date")
        if filter is not None:
            payload["filter"] = filter
        answer = _channel()("quant.read_run_table", payload, timeout=None)
        return _frame_from_table_response(answer)

    def part(self, part_name: str, **kwargs: Any) -> dict[str, Any]:
        """Read a deep run section or pure-memory calculation via ``quant.read_run``."""
        if self._in_memory and self._report is not None:
            if part_name == "results":
                return {"runId": self.run_id, "part": "results", "data": self._report}
            if part_name == "summary":
                return self.summary
            sections = self._report.get("sections") or {}
            if part_name in sections:
                return {"runId": self.run_id, "part": part_name, "data": sections[part_name]}
            if part_name in self._report:
                return {"runId": self.run_id, "part": part_name, "data": self._report[part_name]}
            raise KeyError(f"Part {part_name!r} is not available on this in-memory run.")
        payload: dict[str, Any] = {"runId": self.run_id, "part": part_name, **kwargs}
        if self.cell is not None:
            payload.setdefault("cell", self.cell)
        return _channel()("quant.read_run", payload, timeout=None)

    def _local_parquet_path(self, key: str) -> Path | None:
        for entry in self._materials.get("files") or []:
            if not isinstance(entry, dict):
                continue
            rel = str(entry.get("name") or "")
            stem = Path(rel).stem
            if rel.endswith(".parquet") and (stem == key or rel == key or rel == f"tables/{key}.parquet"):
                path = Path(entry["path"])
                if path.is_file():
                    return path
        return None

    def __getitem__(self, key: str) -> pd.DataFrame:
        if key in self._table_cache:
            return self._table_cache[key]
        local = self._local_parquet_path(key) if self.cell is None else None
        if local is not None:
            frame = pd.read_parquet(local)
            self._table_cache[key] = frame
            return frame
        if self.run_id:
            frame = self.table(key)
            self._table_cache[key] = frame
            return frame
        raise KeyError(key)

    def __repr__(self) -> str:
        headline = ", ".join(f"{k}={_format_metric_value(k, v)}" for k, v in list(self.metrics.items())[:4])
        extra = f" ({headline})" if headline else ""
        return f"RunHandle(run_id={self.run_id!r}, kind={self.kind!r}, number={self.number}, state={self.state!r}{extra})"

    def _repr_mimebundle_(self, include=None, exclude=None) -> dict[str, Any]:
        rows: list[dict[str, str]] = []
        if self._materials.get("barsPath"):
            rows.append({"name": "run.data", "code": "ResearchData", "text": t("Frozen bars ({freeze_id})", freeze_id=self.freeze_id or "local")})
        for rel in self.files[:8]:
            if rel.endswith(".parquet"):
                stem = Path(rel).stem
                rows.append({"name": f"run.table({stem!r})", "code": "DataFrame", "text": rel})
        headline_parts = [f"{k} {_format_metric_value(k, v)}" for k, v in list(self.metrics.items())[:4]]
        if headline_parts:
            rows.append({"name": "Headline", "code": "", "text": ", ".join(headline_parts)})
        meta_parts = [p for p in (self.kind, self.state, f"to {self.resolved_until}" if self.resolved_until else "") if p]
        bundle = {
            "label": t("Run"),
            "title": f"{self.name or self.object_id or self.run_id} #{self.number}" if self.number else (self.name or self.run_id),
            "meta": " · ".join(meta_parts),
            "runId": self.run_id,
            "rows": rows,
        }
        return {
            "text/plain": repr(self),
            "application/vnd.talyx.runsummary+json": bundle,
        }


class LibraryValues(pd.DataFrame):
    """DataFrame subclass carrying immutable snapshot version metadata and rich notebook rendering."""

    _metadata = ["library_meta", "library_name"]

    @property
    def _constructor(self):
        return LibraryValues

    @property
    def meta(self) -> dict[str, Any]:
        return dict(getattr(self, "library_meta", None) or {})

    def _repr_mimebundle_(self, include=None, exclude=None) -> dict[str, Any]:
        meta = self.meta
        name = getattr(self, "library_name", None) or meta.get("itemId") or "Snapshot"
        ver = meta.get("version")
        title = f"{name} v{ver}" if ver is not None else str(name)
        meta_parts = [p for p in (meta.get("kind"), meta.get("currency"), meta.get("calendarId")) if p]
        rows = [
            {
                "name": "shape",
                "code": f"{len(self):,} × {len(self.columns)}",
                "text": ", ".join(map(str, self.columns[:8])),
            }
        ]
        if meta.get("versionId"):
            rows.append({"name": "versionId", "code": "str", "text": str(meta["versionId"])})
        return {
            "text/plain": super().__repr__(),
            "text/html": self._repr_html_(),
            "application/vnd.talyx.runsummary+json": {
                "label": t("Snapshot"),
                "title": title,
                "meta": " · ".join(str(x) for x in meta_parts),
                "rows": rows,
            },
        }


def _normalize_temp_signal_frame(frame: pd.DataFrame | pd.Series) -> pd.DataFrame:
    """Normalize a wide or tidy DataFrame into a Parquet-ready signal table."""
    if isinstance(frame, pd.Series):
        df = frame.to_frame(name="value").reset_index()
    elif isinstance(frame, pd.DataFrame):
        df = frame.copy()
    else:
        raise TypeError("temp_signal must be a pandas DataFrame/Series or a TempSignalSpec dict")

    cols_lower = {str(c).lower(): c for c in df.columns}
    if "date" in cols_lower and "symbol" in cols_lower and "value" in cols_lower:
        return df

    # Wide matrix: index = dates, columns = symbols -> tidy long form.
    if isinstance(df.index, pd.MultiIndex) and df.index.nlevels >= 2:
        long_df = df.reset_index()
        rename_map = {long_df.columns[0]: "date", long_df.columns[1]: "symbol"}
        if len(long_df.columns) >= 3 and "value" not in long_df.columns:
            rename_map[long_df.columns[2]] = "value"
        return long_df.rename(columns=rename_map)

    if not isinstance(df.index, pd.RangeIndex) or df.index.name is not None:
        idx_name = df.index.name or "date"
        wide = df.copy()
        wide.index.name = idx_name
        melted = wide.reset_index().melt(id_vars=[idx_name], var_name="symbol", value_name="value")
        return melted.rename(columns={idx_name: "date"})

    raise ValueError(
        "Signal DataFrame must either contain ('date', 'symbol', 'value') columns or have a date index with symbol columns."
    )


def _normalize_strategy_returns_frame(frame: pd.DataFrame | pd.Series) -> pd.DataFrame:
    if isinstance(frame, pd.Series):
        series = frame.copy()
        idx_name = series.index.name or "date"
        series.index.name = idx_name
        out = series.reset_index(name="value")
        return out.rename(columns={idx_name: "date"})
    if isinstance(frame, pd.DataFrame):
        df = frame.copy()
        if "date" in df.columns and "value" in df.columns:
            return df
        if df.shape[1] == 1 and (not isinstance(df.index, pd.RangeIndex) or df.index.name is not None):
            idx_name = df.index.name or "date"
            df.index.name = idx_name
            out = df.reset_index()
            return out.rename(columns={idx_name: "date", df.columns[0]: "value"})
        return df
    raise TypeError("strategy_returns data must be a pandas Series, DataFrame, or file path")


def data(
    symbols=None,
    timeframe: str = "1d",
    start: str | None = None,
    end: str | None = None,
    *,
    list: str | None = None,
    index: dict[str, Any] | None = None,
    adjustment: str = "split_dividend",
    extras: list[str] | None = None,
    derived_series: list[dict[str, Any]] | None = None,
    filing_date: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> ResearchData:
    """Freeze bars via ``quant.freeze_research_bars`` and return a ``ResearchData`` view.

    Computes adjusted price/volume views locally from exact float64 ``mp``/``mv`` multipliers,
    and exposes ``turnover``, ``raw_close``, ``raw_volume``, real turnover-based ``vwap``,
    and aligned PIT ``fundamentals`` when ``extras=["financials"]`` is requested.
    """
    if adjustment not in _VALID_ADJUSTMENTS:
        raise ValueError(f"adjustment must be one of {_VALID_ADJUSTMENTS}, got {adjustment!r}")
    if filing_date not in ("strict", "statutory_lag"):
        raise ValueError(f"filing_date must be 'strict' or 'statutory_lag', got {filing_date!r}")

    chosen = sum(1 for spec in (symbols, list, index) if spec is not None)
    if chosen != 1:
        raise TypeError("Specify exactly one of symbols, list, or index.")
    if start is None:
        raise TypeError("start is required (e.g. '2024-01-01').")

    payload: dict[str, Any] = {
        "timeframe": timeframe,
        "start": _iso_date_or_instant(start, field="start"),
    }
    if symbols is not None:
        payload["symbols"] = [symbols] if isinstance(symbols, str) else [str(s) for s in symbols]
    if list is not None:
        payload["list"] = str(list)
    if index is not None:
        if not isinstance(index, dict) or not index.get("symbol"):
            raise ValueError("index must be a dict like {'symbol': '^GSPC', 'at': '2024-01-01'}")
        payload["index"] = dict(index)
    if end is not None:
        payload["end"] = _iso_date_or_instant(end, field="end")
    eff_extras = [str(e) for e in extras] if extras is not None else []
    if derived_series:
        payload["derivedSeries"] = [dict(spec) for spec in derived_series]
        if "derived_value" not in eff_extras:
            eff_extras.append("derived_value")
    wants_fin = ("financials" in eff_extras) or bool(raw_financials)
    if wants_fin:
        for req_extra in ("financials", "shares", "corporate_actions"):
            if req_extra not in eff_extras:
                eff_extras.append(req_extra)
        payload["filingDateMode"] = filing_date
        if raw_financials is not None:
            payload["rawFinancials"] = [dict(spec) for spec in raw_financials]
    elif filing_date != "strict":
        payload["filingDateMode"] = filing_date
    if eff_extras:
        payload["extras"] = eff_extras

    submitted = _channel()("quant.freeze_research_bars", payload, timeout=None)
    if isinstance(submitted, dict) and "taskId" in submitted and "bars" not in submitted:
        result, _ = _wait_task(submitted["taskId"], poll_interval=poll_interval)
    else:
        result = submitted

    bars_df = pd.read_parquet(result["bars"]["path"])
    info = json.loads(Path(result["info"]["path"]).read_text(encoding="utf-8"))
    loaded_extras: dict[str, Any] = {}
    for extra_key, ref in (result.get("extras") or {}).items():
        if isinstance(ref, dict) and ref.get("path"):
            extra_path = Path(ref["path"])
            if extra_path.suffix.lower() == ".parquet":
                import pyarrow.parquet as pq

                tbl = pq.read_table(extra_path)
                loaded_extras[f"__table__:{extra_key}"] = tbl
                loaded_extras[extra_key] = tbl.to_pandas()
            else:
                loaded_extras[extra_key] = json.loads(extra_path.read_text(encoding="utf-8"))

    view = ResearchData(bars_df, info, extras=loaded_extras, adjustment=adjustment)
    view.readable = True
    return view


def run(run_id: str, *, cell: int | None = None) -> RunHandle:
    """Read a Quant run's summary and frozen materials via ``quant.read_run``."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string.")
    call = _channel()
    req: dict[str, Any] = {"runId": run_id, "part": "summary"}
    if cell is not None:
        req["cell"] = cell
    summary = call("quant.read_run", req, timeout=None)
    materials = call("quant.read_run", {**req, "part": "materials"}, timeout=None)["data"]
    if isinstance(materials, dict) and "file" in materials:
        materials = json.loads(Path(materials["file"]["path"]).read_text(encoding="utf-8"))
    return RunHandle(summary, materials)


class _InMemoryFreezeStore:
    """Read-only adapter letting ``strategy_inputs.load_market_data_from_freeze`` consume ``ResearchData`` in-process."""

    def __init__(self, bars: pd.DataFrame, info: dict[str, Any], extras: dict[str, Any] | None = None):
        self._bars = bars
        self._info = info
        self._extras = dict(extras or {})

    def read_bars(self, _freeze_id: str) -> tuple[pd.DataFrame, dict[str, Any]]:
        return self._bars, self._info

    def read_extra(self, _freeze_id: str, kind: str) -> Any:
        if f"__table__:{kind}" in self._extras:
            return None
        val = self._extras.get(kind)
        if kind in ("financials", "shares") and not isinstance(val, dict):
            return None
        if val is not None and kind in ("mark", "index", "premium", "fx") and isinstance(val, dict) and "byInstrument" not in val:
            return {"byInstrument": val}
        return val

    def read_extra_table(self, _freeze_id: str, kind: str) -> Any:
        """Return a Parquet extra (e.g. ``financials`` or ``shares``) as an Arrow table."""
        tbl = self._extras.get(f"__table__:{kind}")
        if tbl is not None:
            return tbl
        val = self._extras.get(kind)
        if val is None:
            return None
        if hasattr(val, "column_names") and hasattr(val, "to_pydict"):
            return val
        if isinstance(val, pd.DataFrame):
            import pyarrow as pa

            return pa.Table.from_pandas(val, preserve_index=False)
        return None

    def read_shares_extra(self, _freeze_id: str, *, info: dict[str, Any] | None = None) -> Any:
        del info
        tbl = self.read_extra_table(_freeze_id, "shares")
        if tbl is not None:
            return tbl
        return self.read_extra(_freeze_id, "shares")

    def read_liquidations_extra(self, _freeze_id: str) -> dict[str, Any] | None:
        if __package__ and "." in __package__:
            from ..native.signal_engine.panel import normalize_liquidations_extra
        else:
            from native.signal_engine.panel import normalize_liquidations_extra

        tbl = self._extras.get("__table__:liquidations")
        if tbl is not None:
            return normalize_liquidations_extra(tbl)
        raw = self._extras.get("liquidations")
        if raw is not None:
            return normalize_liquidations_extra(raw)
        return None


_ADJUSTMENT_ELIGIBLE_CLASSES = frozenset({"equity", "stock", "etf", "fund"})


def _is_adjustment_eligible(inst: dict[str, Any]) -> bool:
    if "adjustmentEligible" in inst and inst["adjustmentEligible"] is not None:
        return bool(inst["adjustmentEligible"])
    return str(inst.get("assetClass") or "").strip().lower() in _ADJUSTMENT_ELIGIBLE_CLASSES


def _is_crypto_perp_item(item: Any) -> bool:
    if isinstance(item, dict):
        raw_inst = item.get("instrument")
        inst: dict[str, Any] = raw_inst if isinstance(raw_inst, dict) else item
        mt = str(inst.get("marketType") or "").strip().lower()
        if mt in ("swap", "perpetual", "perp"):
            return True
        sym = str(inst.get("symbol") or inst.get("displaySymbol") or inst.get("column") or "").strip()
    else:
        sym = str(item or "").strip()
    if not sym:
        return False
    body = sym.split(":", 1)[1] if ":" in sym else sym
    if ":" in body:
        return True
    upper = body.upper()
    return upper.endswith(("-SWAP", "_SWAP", "-PERP", "_PERP", "PERP"))


def _needs_perp_reference_extras(symbols: Any, run_settings: dict[str, Any] | None) -> bool:
    if isinstance(run_settings, dict):
        ex = run_settings.get("exchange")
        if isinstance(ex, dict) and ex.get("stopTrigger") in ("mark", "index"):
            return True
    if symbols is None:
        return False
    items = [symbols] if isinstance(symbols, str) else list(symbols)
    return any(_is_crypto_perp_item(item) for item in items)


def _bars_have_factor_changes(bars: pd.DataFrame | None) -> bool:
    if bars is None or bars.empty:
        return False
    import numpy as np

    for factor_col in ("mp", "mv"):
        if factor_col not in bars.columns:
            continue
        if "column" in bars.columns:
            for _, group in bars.groupby("column"):
                arr = np.asarray(pd.to_numeric(group[factor_col], errors="coerce"), dtype=np.float64)
                vals = arr[np.isfinite(arr)]
                if vals.size >= 2 and float(vals.max() - vals.min()) > 1e-12:
                    return True
        else:
            arr = np.asarray(pd.to_numeric(bars[factor_col], errors="coerce"), dtype=np.float64)
            vals = arr[np.isfinite(arr)]
            if vals.size >= 2 and float(vals.max() - vals.min()) > 1e-12:
                return True
    return False


def _session_day_for_ms(ms: int, timezone: str | None, day_start: str | None = None) -> str:
    if timezone:
        tz = ZoneInfo(str(timezone))
        local_dt = dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).astimezone(tz)
        if day_start and ":" in str(day_start):
            hh, mm = (int(part) for part in str(day_start).split(":", 1))
            if (local_dt.hour, local_dt.minute) < (hh, mm):
                local_dt = local_dt - dt.timedelta(days=1)
        return local_dt.date().isoformat()
    return dt.datetime.fromtimestamp(ms / 1000.0, tz=dt.UTC).date().isoformat()


def _day_bounds_ms_in_tz(day_iso: str, timezone: str | None) -> tuple[int, int]:
    if timezone:
        tz = ZoneInfo(str(timezone))
        base = dt.datetime.fromisoformat(f"{day_iso}T00:00:00").replace(tzinfo=tz)
        end = (dt.datetime.fromisoformat(f"{day_iso}T00:00:00") + dt.timedelta(days=1)).replace(tzinfo=tz)
        return int(round(base.timestamp() * 1000.0)), int(round(end.timestamp() * 1000.0)) - 1
    ts = pd.Timestamp(day_iso, tz="UTC")
    start_ms = int(ts.value // 1_000_000)
    return start_ms, start_ms + 86_399_999


def _instrument_lookup_map(instruments: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map unambiguous symbol/instrument aliases to their instrument metadata dict."""
    exact: dict[str, dict[str, Any]] = {}
    alias_hits: dict[str, list[dict[str, Any]]] = {}
    for inst in instruments:
        if not isinstance(inst, dict):
            continue
        for key in ("instrumentId", "column"):
            val = inst.get(key)
            if val:
                exact[str(val)] = inst
        for key in ("symbol", "displaySymbol"):
            val = inst.get(key)
            if val:
                alias_hits.setdefault(str(val), []).append(inst)
    lookup = dict(exact)
    for alias, hits in alias_hits.items():
        if alias not in lookup and len(hits) == 1:
            lookup[alias] = hits[0]
    return lookup


def _build_session_maps(
    bars_df: pd.DataFrame | None,
    info: dict[str, Any],
    sym_to_inst: dict[str, dict[str, Any]],
) -> tuple[dict[str, dict[str, tuple[int, int]]], dict[str, dict[str, tuple[int, int]]], dict[str, tuple[int, int]]]:
    cal_sess_map: dict[str, dict[str, tuple[int, int]]] = {}
    for cal_id, cal_doc in (info.get("calendars") or {}).items():
        sessions = cal_doc.get("sessions") if isinstance(cal_doc, dict) else None
        if not isinstance(sessions, dict):
            continue
        bucket = cal_sess_map.setdefault(str(cal_id), {})
        for day_k, pair in sessions.items():
            if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                bucket[str(day_k)[:10]] = (int(pair[0]), int(pair[1]))

    sym_sess_map: dict[str, dict[str, tuple[int, int]]] = {}
    all_sess_map: dict[str, tuple[int, int]] = {}
    if bars_df is None or bars_df.empty:
        return sym_sess_map, cal_sess_map, all_sess_map

    for rec in bars_df.to_dict(orient="records"):
        raw_col = str(rec.get("column") or rec.get("instrumentId") or "")
        inst = sym_to_inst.get(raw_col)
        col_key = str(inst["column"]) if (inst and inst.get("column")) else raw_col
        o_ms = int(rec["openAt"] if rec.get("openAt") is not None else rec["label"])
        c_ms = int(rec["closeAt"] if rec.get("closeAt") is not None else (o_ms + 86_400_000))
        d_key = str(rec.get("sessionDate") or "")[:10] or _session_day_for_ms(
            o_ms, inst.get("timezone") if inst else None, inst.get("dayStart") if inst else None,
        )
        if col_key:
            col_bucket = sym_sess_map.setdefault(col_key, {})
            prev_c = col_bucket.get(d_key)
            col_bucket[d_key] = (o_ms, c_ms) if prev_c is None else (min(prev_c[0], o_ms), max(prev_c[1], c_ms))
        prev_all = all_sess_map.get(d_key)
        all_sess_map[d_key] = (o_ms, c_ms) if prev_all is None else (min(prev_all[0], o_ms), max(prev_all[1], c_ms))
    return sym_sess_map, cal_sess_map, all_sess_map


def _resolve_row_session_bounds(
    ds: str,
    row_sym: str,
    sym_to_inst: dict[str, dict[str, Any]],
    sym_sess_map: dict[str, dict[str, tuple[int, int]]],
    cal_sess_map: dict[str, dict[str, tuple[int, int]]],
    all_sess_map: dict[str, tuple[int, int]],
) -> tuple[int, int]:
    inst = sym_to_inst.get(row_sym) if row_sym else None
    col_key = str(inst["column"]) if (inst and inst.get("column")) else row_sym
    pair = sym_sess_map.get(col_key, {}).get(ds) if col_key else None
    if pair is not None:
        return pair
    if inst is not None:
        if inst.get("calendarId"):
            cal_pair = cal_sess_map.get(str(inst["calendarId"]), {}).get(ds)
            if cal_pair is not None:
                return cal_pair
        if inst.get("timezone"):
            return _day_bounds_ms_in_tz(ds, str(inst["timezone"]))
    elif ds in all_sess_map:
        return all_sess_map[ds]
    return _day_bounds_ms_in_tz(ds, None)


def _attach_available_at(
    frame: pd.DataFrame,
    bars_df: pd.DataFrame | None,
    info: dict[str, Any],
    *,
    t_rule: str,
    avail_col: str | None,
) -> pd.DataFrame:
    """Attach strictly causal per-symbol ``availableAt`` timestamps using each symbol's own session bounds."""
    out = frame.copy()
    col_name = avail_col or "availableAt"
    if col_name in out.columns:
        return out.rename(columns={col_name: "availableAt"}) if col_name != "availableAt" else out
    if "availableAt" in out.columns:
        return out
    if "date" not in out.columns:
        raise ValueError("temp_signal must contain an 'availableAt' or 'date' column.")
    if t_rule not in _VALID_TIMING_RULES:
        raise ValueError(f"timing_rule must be one of {_VALID_TIMING_RULES}, got {t_rule!r}")

    instruments = [inst for inst in (info.get("instruments") or []) if isinstance(inst, dict)]
    sym_to_inst = _instrument_lookup_map(instruments)
    sym_sess_map, cal_sess_map, all_sess_map = _build_session_maps(bars_df, info, sym_to_inst)

    if isinstance(out["date"].dtype, pd.DatetimeTZDtype):
        date_strs = out["date"].dt.strftime("%Y-%m-%d")
    else:
        date_strs = pd.to_datetime(out["date"], utc=True, errors="coerce").dt.strftime("%Y-%m-%d").fillna(
            out["date"].astype("string").str.slice(0, 10)
        )
    inst_vals = out["instrument"].tolist() if "instrument" in out.columns else [None] * len(out)
    sym_vals = out["symbol"].tolist() if "symbol" in out.columns else [None] * len(out)
    side_idx = 1 if t_rule == "closeAt" else 0
    stamps: list[int] = []
    for ds_raw, inst_v, sym_v in zip(date_strs.tolist(), inst_vals, sym_vals, strict=True):
        cand = inst_v if (inst_v is not None and pd.notna(inst_v) and str(inst_v).strip()) else sym_v
        row_sym = str(cand).strip() if (cand is not None and pd.notna(cand) and str(cand).strip()) else ""
        pair = _resolve_row_session_bounds(str(ds_raw), row_sym, sym_to_inst, sym_sess_map, cal_sess_map, all_sess_map)
        stamps.append(pair[side_idx])

    out["availableAt"] = pd.to_datetime(stamps, unit="ms", utc=True)
    return out


def _strategy_uses_fundamentals(strategy: Any) -> bool:
    """Detect whether an in-process Python Strategy class or instance accesses ``ctx.fundamentals``."""
    import inspect

    if __package__ and "." in __package__:
        from ..native.capabilities import _source_uses_fundamentals
    else:
        from native.capabilities import _source_uses_fundamentals

    cls = strategy if isinstance(strategy, type) else type(strategy)
    for base in cls.__mro__:
        if base is object:
            continue
        try:
            src = inspect.getsource(base)
        except (OSError, TypeError):
            continue
        if _source_uses_fundamentals(src):
            return True
    return False


def _auto_fetch_strategy_data(
    *,
    symbols: Any,
    timeframe: str,
    start: str | None,
    end: str | None,
    list_id: str | None,
    index: dict[str, Any] | None,
    adjustment: str,
    run_settings: dict[str, Any] | None,
    poll_interval: float,
    uses_fundamentals: bool = False,
    filing_date: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
) -> ResearchData:
    if symbols is None and list_id is None and index is None:
        raise ValueError("Pass data=ResearchData or symbols=/list=/index= with start= when backtesting a Strategy class.")
    auto_extras = ["corporate_actions", "funding", "limits", "fx"]
    if uses_fundamentals or raw_financials:
        for req_extra in ("financials", "shares"):
            if req_extra not in auto_extras:
                auto_extras.append(req_extra)
    if _needs_perp_reference_extras(symbols, run_settings):
        auto_extras.extend(["mark", "index"])
    fin_kw: dict[str, Any] = {}
    if uses_fundamentals or raw_financials or filing_date != "strict":
        fin_kw["filing_date"] = filing_date
    if raw_financials is not None:
        fin_kw["raw_financials"] = raw_financials
    fetched = data(
        symbols=symbols, timeframe=timeframe, start=start, end=end,
        list=list_id, index=index, adjustment=adjustment, extras=auto_extras, poll_interval=poll_interval,
        **fin_kw,
    )
    if "mark" not in auto_extras and any(_is_crypto_perp_item(i) for i in (fetched.info.get("instruments") or [])):
        fetched = data(
            symbols=symbols, timeframe=timeframe, start=start, end=end,
            list=list_id, index=index, adjustment=adjustment,
            extras=[*auto_extras, "mark", "index"], poll_interval=poll_interval,
            **fin_kw,
        )
    return fetched


def _synthesize_fallback_calendars(bars: pd.DataFrame, info: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cals: dict[str, dict[str, Any]] = {}
    has_col = "column" in bars.columns
    for inst in info.get("instruments") or []:
        cid = str(inst.get("calendarId") or "24_7")
        col = inst.get("column") or inst.get("displaySymbol") or inst.get("symbol")
        sub = bars[bars["column"] == col] if has_col else bars
        sessions = cals.setdefault(cid, {"sessions": {}, "breaks": {}})["sessions"]
        for rec in sub.to_dict(orient="records"):
            o_ms = int(rec["openAt"] if rec.get("openAt") is not None else rec["label"])
            c_ms = int(rec["closeAt"] if rec.get("closeAt") is not None else (o_ms + 86_400_000))
            day_key = str(rec.get("sessionDate") or "")[:10] or _session_day_for_ms(o_ms, inst.get("timezone"), inst.get("dayStart"))
            prev = sessions.get(day_key)
            sessions[day_key] = [o_ms, c_ms] if prev is None else [min(prev[0], o_ms), max(prev[1], c_ms)]
    return cals


def _warn_missing_stock_auxiliaries(
    bars: pd.DataFrame,
    info: dict[str, Any],
    extras: dict[str, Any],
) -> list[dict[str, Any]]:
    adj_insts = [i for i in (info.get("instruments") or []) if isinstance(i, dict) and _is_adjustment_eligible(i)]
    if not adj_insts or "corporate_actions" in extras:
        return []
    missing_aux = ["corporate_actions", *(["limits"] if "limits" not in extras and "terms" not in extras else [])]
    has_factor_changes = _bars_have_factor_changes(bars)
    detail = (
        " Split/dividend adjustment factor changes were detected in bars, so open positions will show "
        "unadjusted split-day PnL jumps."
        if has_factor_changes
        else " Any split or dividend in the window will not adjust positions or cash."
    )
    warn_msg = (
        "In-process q.backtest received ResearchData without 'corporate_actions' extras for "
        f"adjustment-eligible equity/ETF instruments.{detail} "
        "Fetch data with q.data(..., extras=['corporate_actions', 'limits', 'fx']) or call "
        "q.backtest(Strategy, symbols=..., start=...) directly."
    )
    warnings.warn(warn_msg, UserWarning, stacklevel=4)
    return [{
        "code": "missing_corporate_actions",
        "missing": missing_aux,
        "factorChangesDetected": has_factor_changes,
        "message": warn_msg,
    }]


def _run_inprocess_strategy(
    strategy: Any,
    params: dict[str, Any] | None = None,
    *,
    research_data: ResearchData | None = None,
    symbols=None,
    timeframe: str = "1d",
    start: str | None = None,
    end: str | None = None,
    list: str | None = None,
    index: dict[str, Any] | None = None,
    adjustment: str = "split_dividend",
    run_settings: dict[str, Any] | None = None,
    temp_signal: pd.DataFrame | pd.Series | dict[str, Any] | None = None,
    signal_param: str = "signal",
    timing_rule: str = "closeAt",
    available_at_col: str | None = None,
    filing_date: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> RunHandle:
    """Run a Strategy class or instance directly in-process over frozen ``ResearchData`` (preserves cell closures)."""
    if __package__ and "." in __package__:
        from ..backend import strategy_inputs
        from ..native.strategy_engine.clock import ClockEngine
        from ..native.strategy_engine.report import build_report
        from .research import _bind_parameters
    else:
        from backend import strategy_inputs
        from native.strategy_engine.clock import ClockEngine
        from native.strategy_engine.report import build_report
        from quant_api.research import _bind_parameters

    caller_supplied_data = research_data is not None
    if research_data is None:
        research_data = _auto_fetch_strategy_data(
            symbols=symbols, timeframe=timeframe, start=start, end=end,
            list_id=list, index=index, adjustment=adjustment,
            run_settings=run_settings, poll_interval=poll_interval,
            uses_fundamentals=_strategy_uses_fundamentals(strategy),
            filing_date=filing_date,
            raw_financials=raw_financials,
        )

    extras = dict(getattr(research_data, "_extras", None) or {})
    info_copy = dict(research_data.info or {})
    if not info_copy.get("calendars") and not research_data.bars.empty:
        info_copy["calendars"] = _synthesize_fallback_calendars(research_data.bars, info_copy)
    mem_store = _InMemoryFreezeStore(research_data.bars, info_copy, extras)
    inprocess_warnings = _warn_missing_stock_auxiliaries(research_data.bars, info_copy, extras) if caller_supplied_data else []

    def _by_inst(payload: Any) -> dict[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        inner = payload.get("byInstrument")
        return inner if isinstance(inner, dict) else payload

    signals_frames: dict[str, pd.DataFrame] | None = None
    if temp_signal is not None:
        if isinstance(temp_signal, dict):
            if not temp_signal.get("path"):
                raise ValueError("temp_signal dict must include 'path'.")
            sig_path = Path(temp_signal["path"])
            raw_sig = pd.read_parquet(sig_path) if sig_path.suffix.lower() == ".parquet" else pd.read_csv(sig_path)
            sig_df = _attach_available_at(
                raw_sig, research_data.bars, info_copy,
                t_rule=str(temp_signal.get("timingRule") or timing_rule),
                avail_col=temp_signal.get("availableAtCol") or available_at_col,
            )
            signals_frames = {str(temp_signal.get("param") or signal_param): sig_df}
        else:
            raw_sig = _normalize_temp_signal_frame(temp_signal)
            sig_df = _attach_available_at(
                raw_sig, research_data.bars, info_copy, t_rule=timing_rule, avail_col=available_at_col,
            )
            signals_frames = {signal_param: sig_df}

    md, cfg, _info = strategy_inputs.load_market_data_from_freeze(
        mem_store,
        "inprocess",
        dict(run_settings or {}),
        terms_by_id=_by_inst(extras.get("limits") or extras.get("terms")),
        corporate_actions_payload=_by_inst(extras.get("corporate_actions")),
        funding_payload=_by_inst(extras.get("funding")),
        signals_frames=signals_frames,
        adjustment=research_data.adjustment,
    )
    cfg.params = dict(params or {})

    _bind_parameters(params)
    try:
        strat_instance = strategy() if isinstance(strategy, type) else strategy
        if not (hasattr(strat_instance, "on_bars") or hasattr(strat_instance, "on_bar")):
            raise TypeError("strategy class/instance must define on_bars(ctx, bars) or on_bar(ctx, bar).")
        engine = ClockEngine(md, strat_instance, cfg)
        run_res = engine.run()
    finally:
        _bind_parameters(None)

    report_doc = build_report(run_res, md, cfg)
    raw_tables = report_doc.get("tables") or {}
    tables = {
        k: (v if isinstance(v, pd.DataFrame) else pd.DataFrame(v))
        for k, v in raw_tables.items()
    }
    strat_name = strategy.__name__ if isinstance(strategy, type) else type(strategy).__name__
    run_id = f"nb-{uuid4().hex[:12]}"
    merged_warnings: list[Any] = [
        *inprocess_warnings,
        *((report_doc.get("work") or {}).get("warnings") or ()),
    ]
    seen_warn_codes: set[str] = {
        str(w.get("code") or w.get("kind") or "")
        for w in merged_warnings
        if isinstance(w, dict) and (w.get("code") or w.get("kind"))
    }
    seen_warn_msgs: set[str] = {
        str(w.get("message") or "")
        for w in merged_warnings
        if isinstance(w, dict) and w.get("message")
    }
    for fw in (research_data.info.get("warnings") or ()):
        if not isinstance(fw, dict):
            continue
        w_code = str(fw.get("code") or fw.get("kind") or "")
        w_msg = str(fw.get("message") or "")
        if not w_msg and not w_code:
            continue
        if (w_code and w_code in seen_warn_codes) or (not w_code and w_msg in seen_warn_msgs):
            continue
        if w_code:
            seen_warn_codes.add(w_code)
        if w_msg:
            seen_warn_msgs.add(w_msg)
        merged_warnings.append(dict(fw))
    summary = {
        "runId": run_id,
        "objectId": "",
        "objectKind": "strategy",
        "runKind": "single",
        "number": 0,
        "state": "completed",
        "name": strat_name,
        "freezeId": research_data.info.get("freezeId"),
        "metrics": dict((report_doc.get("work") or {}).get("stats") or {}),
        "warnings": merged_warnings,
        "resolvedUntil": str(research_data.info.get("end") or ""),
    }
    return RunHandle(
        summary,
        {"runId": run_id, "objectKind": "strategy", "state": "completed", "files": [{"name": f"tables/{k}.parquet"} for k in tables]},
        tables=tables,
        data_view=research_data,
        report=report_doc,
    )


def backtest(
    strategy: str | type | Any,
    params: dict[str, Any] | None = None,
    *,
    data: ResearchData | None = None,
    symbols=None,
    timeframe: str = "1d",
    start: str | None = None,
    end: str | None = None,
    list: str | None = None,
    index: dict[str, Any] | None = None,
    adjustment: str = "split_dividend",
    run_settings: dict[str, Any] | None = None,
    temp_signal: pd.DataFrame | pd.Series | dict[str, Any] | None = None,
    signal_param: str = "signal",
    timing_rule: str = "closeAt",
    available_at_col: str | None = None,
    filing_date: str = "strict",
    raw_financials: list[dict[str, Any]] | None = None,
    poll_interval: float = 0.25,
) -> RunHandle:
    """Run a strategy backtest from a notebook.

    - When ``strategy`` is a Python class or Strategy instance, runs ``ClockEngine`` **in-process**
      over frozen ``data`` (preserving closures, helper functions, and variables from prior cells)
      and returns a standard ``RunHandle``.
    - When ``strategy`` is a string objectId or name, runs via ``quant.start_run(mode='notebook_backtest')``.
    """
    if timing_rule not in _VALID_TIMING_RULES:
        raise ValueError(f"timing_rule must be one of {_VALID_TIMING_RULES}, got {timing_rule!r}")
    if filing_date not in ("strict", "statutory_lag"):
        raise ValueError(f"filing_date must be 'strict' or 'statutory_lag', got {filing_date!r}")

    if not isinstance(strategy, str):
        if isinstance(strategy, type) or hasattr(strategy, "on_bars") or hasattr(strategy, "on_bar"):
            return _run_inprocess_strategy(
                strategy,
                params,
                research_data=data,
                symbols=symbols,
                timeframe=timeframe,
                start=start,
                end=end,
                list=list,
                index=index,
                adjustment=adjustment,
                run_settings=run_settings,
                temp_signal=temp_signal,
                signal_param=signal_param,
                timing_rule=timing_rule,
                available_at_col=available_at_col,
                filing_date=filing_date,
                raw_financials=raw_financials,
                poll_interval=poll_interval,
            )
        raise ValueError("strategy must be a strategy objectId/name string or a Strategy class/instance.")

    if not strategy.strip():
        raise ValueError("strategy must be a non-empty strategy objectId or name.")

    payload: dict[str, Any] = {"mode": "notebook_backtest", "strategy": strategy}
    if params is not None:
        payload["params"] = dict(params)
    if filing_date != "strict":
        payload["filingDateMode"] = filing_date
    if raw_financials is not None:
        payload["rawFinancials"] = [dict(spec) for spec in raw_financials]

    staged_path: Path | None = None
    try:
        if temp_signal is not None:
            if isinstance(temp_signal, dict):
                if not temp_signal.get("path") or not temp_signal.get("param"):
                    raise ValueError("temp_signal dict must include 'param' and 'path'.")
                payload["tempSignal"] = dict(temp_signal)
            else:
                normalized = _normalize_temp_signal_frame(temp_signal)
                staged_path = _staging_dir() / f"signal-{uuid4().hex[:16]}.parquet"
                normalized.to_parquet(staged_path, index=False)
                spec: dict[str, Any] = {
                    "param": signal_param,
                    "path": str(staged_path),
                    "timingRule": timing_rule,
                }
                if available_at_col is not None:
                    spec["availableAtCol"] = available_at_col
                elif "availableAt" in normalized.columns:
                    spec["availableAtCol"] = "availableAt"
                payload["tempSignal"] = spec

        submitted = _channel()("quant.start_run", payload, timeout=None)
        progress: dict[str, Any] = {}
        if isinstance(submitted, dict) and "taskId" in submitted and "runId" not in submitted:
            result, progress = _wait_task(submitted["taskId"], poll_interval=poll_interval)
        else:
            result = submitted

        run_id = (
            (result.get("runId") if isinstance(result, dict) else None)
            or progress.get("runId")
        )
        if not run_id:
            raise RuntimeError("start_run(mode='notebook_backtest') did not return a runId.")
        return run(str(run_id))
    finally:
        _cleanup_staging_file(staged_path)


class SignalEvaluation(dict):
    """Structured in-process signal evaluation result with rich notebook summary rendering."""

    def _repr_mimebundle_(self, include=None, exclude=None) -> dict[str, Any]:
        metrics = self.get("metrics") or {}
        rows = [
            {"name": k, "code": "", "text": _format_metric_value(k, v)}
            for k, v in list(metrics.items())[:6]
            if v is not None
        ]
        return {
            "text/plain": repr(dict(self)),
            "application/vnd.talyx.runsummary+json": {
                "label": t("Signal Evaluation"),
                "title": str(self.get("name") or "Signal"),
                "meta": f"holding={self.get('holding')} · groups={self.get('groupsCount')}",
                "rows": rows,
            },
        }


def evaluate_signal(
    signal: pd.DataFrame | pd.Series,
    research_data: ResearchData,
    *,
    holding: int = 5,
    delay: int = 1,
    return_clock: str = "close_to_close",
    groups: int = 5,
    cost_bps: float | None = None,
    borrow_pct: float | None = None,
    portfolio_mode: str = "auto",
    include_funding: bool = True,
    include_stamp_duty: bool = True,
    enforce_price_limits: bool = True,
    filter_halted: bool = True,
    exclude_st: bool = True,
    new_listing_days: int = 0,
    illiquid_percentile: float = 0.0,
    name: str | None = None,
) -> SignalEvaluation:
    """Evaluate a cross-sectional signal DataFrame in-process over ``ResearchData`` using ``native.signal_engine``."""
    import numpy as np

    if __package__ and "." in __package__:
        from ..native import metrics as M
        from ..native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset
        from ..native.signal_engine.evaluator import evaluate_signal as _eval_native
        from ..native.signal_engine.panel import (
            SignalPanel,
            attach_panel_extras,
        )
    else:
        from native import metrics as M
        from native.fundamentals import align_fundamentals_panel, build_fundamentals_dataset
        from native.signal_engine.evaluator import evaluate_signal as _eval_native
        from native.signal_engine.panel import (
            SignalPanel,
            attach_panel_extras,
        )

    if not isinstance(research_data, ResearchData):
        raise TypeError("research_data must be a ResearchData instance returned by q.data(...).")

    eff_cost_bps = M.DEFAULT_TRADE_BPS if cost_bps is None else float(cost_bps)
    eff_borrow_pct = M.DEFAULT_BORROW_PCT if borrow_pct is None else float(borrow_pct)

    extras = dict(getattr(research_data, "_extras", None) or {})
    panel = SignalPanel.from_bars(
        research_data.bars,
        research_data.info,
        adjustment=research_data.adjustment,
    )
    if extras.get("fx"):
        fx_df = research_data._fx_frame() if hasattr(research_data, "_fx_frame") else None
        if fx_df is not None:
            col_map = fx_df.attrs.get("column_map") if isinstance(getattr(fx_df, "attrs", None), dict) else None
            if isinstance(col_map, dict) and col_map:
                fx_df = fx_df.rename(columns=col_map)
            aligned_fx = fx_df.reindex(index=panel.dates, columns=panel.columns)
            panel.fx = aligned_fx.to_numpy(dtype=np.float64)

    # Normalize extras dict for unified attach_panel_extras (handles shares table, derivatives, funding, mark/index/premium, limits, st, margin, derived_value).
    panel_extras: dict[str, Any] = {}
    for k, v in extras.items():
        if k.startswith("__table__:"):
            continue
        panel_extras[k] = v
    raw_sh = extras.get("__table__:shares")
    if raw_sh is not None:
        panel_extras["shares"] = raw_sh
    raw_liq = extras.get("__table__:liquidations")
    if raw_liq is not None:
        panel_extras["liquidations"] = raw_liq
    attach_panel_extras(panel, panel_extras)

    # Attach PIT financials when frozen alongside ResearchData.
    fin_tbl = extras.get("__table__:financials")
    if fin_tbl is None:
        fin_raw = extras.get("financials")
        if hasattr(fin_raw, "column_names") and hasattr(fin_raw, "to_pydict"):
            fin_tbl = fin_raw
        elif isinstance(fin_raw, pd.DataFrame):
            import pyarrow as pa

            fin_tbl = pa.Table.from_pandas(fin_raw, preserve_index=False)
    if fin_tbl is not None:
        fin_ds = build_fundamentals_dataset(
            financials_table=fin_tbl,
            info=research_data.info,
            shares_extra=panel_extras.get("shares"),
            ca_extra=extras.get("corporate_actions") if isinstance(extras.get("corporate_actions"), dict) else None,
            fx_extra=extras.get("fx") if isinstance(extras.get("fx"), dict) else None,
        )
        fin_grids, fin_meta = align_fundamentals_panel(
            fin_ds,
            columns=panel.columns,
            bar_closes_ms=panel.bar_closes,
            close_times_ms=panel.close_times,
            raw_close=panel.fields["raw_close"],
        )
        for key, grid in fin_grids.items():
            panel.fields[key] = grid
        panel.fundamentals_meta = fin_meta

    elig, _ = panel.filter_mask(
        filter_halted=filter_halted,
        exclude_st=exclude_st,
        new_listing_days=int(new_listing_days),
        illiquid_percentile=float(illiquid_percentile),
        min_keep=max(3, int(groups)),
    )
    panel.eligible = elig

    # Align signal DataFrame (wide date x symbol OR tidy long date/symbol/value) to panel (T, N).
    if isinstance(signal, pd.Series):
        wide = signal.unstack() if isinstance(signal.index, pd.MultiIndex) else signal.to_frame()
    elif isinstance(signal, pd.DataFrame):
        cols_l = {str(c).lower(): c for c in signal.columns}
        if "date" in cols_l and "symbol" in cols_l and "value" in cols_l:
            tmp = signal.copy()
            tmp["_dt"] = pd.to_datetime(tmp[cols_l["date"]], utc=True)
            wide = tmp.pivot_table(index="_dt", columns=cols_l["symbol"], values=cols_l["value"], aggfunc="last")
        else:
            wide = signal.copy()
    else:
        raise TypeError("signal must be a pandas DataFrame or Series.")

    sig_col_map = wide.attrs.get("column_map") if isinstance(getattr(wide, "attrs", None), dict) else None
    if isinstance(sig_col_map, dict) and sig_col_map:
        wide = wide.rename(columns=sig_col_map)
    elif research_data.readable:
        ref_close = research_data.raw_close
        ref_map = ref_close.attrs.get("column_map") if isinstance(getattr(ref_close, "attrs", None), dict) else None
        if isinstance(ref_map, dict) and ref_map and any(c in ref_map and c not in panel.columns for c in wide.columns):
            wide = wide.rename(columns=ref_map)

    if isinstance(wide.index, pd.DatetimeIndex):
        if wide.index.tz is None:
            wide = wide.copy()
            wide.index = wide.index.tz_localize("UTC")
        else:
            wide = wide.copy()
            wide.index = wide.index.tz_convert("UTC")
    aligned = wide.reindex(index=panel.dates, columns=panel.columns)
    sig_arr = np.where(panel.eligible, aligned.to_numpy(dtype=np.float64), np.nan)
    fwd, _, _ = panel.forward_returns(holding=int(holding), delay=int(delay), return_clock=return_clock)
    ev = _eval_native(
        panel,
        sig_arr,
        fwd,
        holding=int(holding),
        delay=int(delay),
        return_clock=return_clock,
        n_groups=int(groups),
        cost_bps=eff_cost_bps,
        borrow_pct=eff_borrow_pct,
        portfolio_mode=portfolio_mode,
        include_funding=include_funding,
        include_stamp_duty=include_stamp_duty,
        enforce_price_limits=enforce_price_limits,
    )
    return SignalEvaluation({
        "name": name or "Signal",
        "holding": int(holding),
        "groupsCount": int(groups),
        "metrics": ev.get("metrics") or {},
        "sections": ev.get("tabs") or ev.get("sections") or {},
        "dailyTable": ev.get("dailyTable"),
        "raw": ev,
    })


_CHART_INLINE_LIMIT = 256_000


def _iso_utc(val: Any) -> str:
    if isinstance(val, (int, float)):
        return dt.datetime.fromtimestamp(int(val) / 1000.0, tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = str(val).strip()
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        return f"{text}T00:00:00Z"
    ts = pd.Timestamp(text)
    ts = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_file_ref(obj: Any) -> bool:
    return (
        isinstance(obj, dict)
        and isinstance(obj.get("path"), str)
        and isinstance(obj.get("sha256"), str)
        and isinstance(obj.get("bytes"), int)
    )


def _resolve_run_instrument_id(target: RunHandle, symbol: str | None) -> str | None:
    """Resolve a user-supplied symbol or instrumentId against run metadata for ``quant.read_run(part='chartLayer')``."""
    if not symbol:
        return None
    instruments: list[dict[str, Any]] = []
    summary_syms = target._summary.get("symbols")
    if isinstance(summary_syms, dict) and isinstance(summary_syms.get("instruments"), list):
        instruments.extend(item for item in summary_syms["instruments"] if isinstance(item, dict))
    if target._data_cache is not None:
        instruments.extend(item for item in (target._data_cache.info.get("instruments") or []) if isinstance(item, dict))
    if isinstance(target._materials.get("instruments"), list):
        instruments.extend(item for item in target._materials["instruments"] if isinstance(item, dict))
    if not instruments and target._materials.get("infoPath"):
        info_path = Path(str(target._materials["infoPath"]))
        if info_path.is_file():
            loaded_info = json.loads(info_path.read_text(encoding="utf-8"))
            if isinstance(loaded_info, dict) and isinstance(loaded_info.get("instruments"), list):
                instruments.extend(item for item in loaded_info["instruments"] if isinstance(item, dict))

    if not instruments:
        return symbol
    for item in instruments:
        if item.get("instrumentId") == symbol:
            return str(item["instrumentId"])
    matched_ids = list(dict.fromkeys(
        str(item["instrumentId"])
        for item in instruments
        if item.get("instrumentId") and symbol in (item.get("column"), item.get("symbol"), item.get("displaySymbol"))
    ))
    if len(matched_ids) == 1:
        return matched_ids[0]
    if len(matched_ids) > 1:
        raise ValueError(
            f"Symbol {symbol!r} matches multiple instruments in run {target.run_id!r}; pass an exact instrumentId or column."
        )
    return symbol


def show_in_chart(
    target: RunHandle | dict[str, Any],
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    chart_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Push a Quant run's ResearchLayer or a custom ResearchLayer dict into the optional Chart module.

    - Uses ``quant.read_run(part="chartLayer")`` for persisted runs (passing ``instrumentId``)
      and builds a schema-valid ``ResearchLayer`` only for in-process unpersisted ``RunHandle`` instances.
    - Stages payloads larger than 256 KB to a private staging JSON file as a valid ``FileRef``
      (``{path, sha256, bytes}``) and writes via ``chart.write_chart`` (``create`` or ``edit``).
    - Raises a clear error when the optional ``chart`` module is unavailable.
    """
    layer: dict[str, Any]
    if isinstance(target, RunHandle):
        if not target._in_memory and target.run_id:
            req_layer: dict[str, Any] = {"runId": target.run_id, "part": "chartLayer"}
            if target.cell is not None:
                req_layer["cell"] = target.cell
            resolved_instrument_id = _resolve_run_instrument_id(target, symbol)
            if resolved_instrument_id:
                req_layer["instrumentId"] = resolved_instrument_id
            built = _channel()("quant.read_run", req_layer, timeout=30)
            data_part = built.get("data") if isinstance(built, dict) and isinstance(built.get("data"), dict) else built
            raw_layer = data_part.get("layer") if isinstance(data_part, dict) else None
            if not isinstance(raw_layer, dict) or not raw_layer:
                raise RuntimeError(
                    f"quant.read_run(part='chartLayer') returned no chart layer for run {target.run_id!r}."
                )
            layer = dict(raw_layer)
            if title and not _is_file_ref(layer):
                layer["label"] = title
        else:
            markers: list[dict[str, Any]] = []
            fills_df = target._table_cache.get("fills")
            inferred_sym = symbol
            stamp_list: list[str] = []
            if fills_df is not None and not fills_df.empty:
                for row in fills_df.to_dict(orient="records"):
                    row_sym = str(row.get("instrument") or row.get("symbol") or "")
                    if symbol and row_sym and row_sym != symbol:
                        continue
                    if not inferred_sym and row_sym:
                        inferred_sym = row_sym
                    t_val = row.get("barOpenTime") if row.get("barOpenTime") is not None else (
                        row.get("time") if row.get("time") is not None else row.get("fillTime")
                    )
                    if t_val is None:
                        continue
                    t_iso = _iso_utc(t_val)
                    stamp_list.append(t_iso)
                    raw_side = str(row.get("side") or "").strip().lower()
                    side = "buy" if raw_side.startswith("b") else "sell"
                    qty_val = float(row.get("qty") if row.get("qty") is not None else (row.get("quantity") or 0.0))
                    markers.append({
                        "time": t_iso,
                        "side": side,
                        "price": float(row.get("price") or 0.0),
                        "quantity": qty_val,
                    })
            daily_df = target._table_cache.get("daily")
            if daily_df is not None and not daily_df.empty and "date" in daily_df.columns:
                from_iso = _iso_utc(daily_df["date"].iloc[0])
                to_iso = _iso_utc(daily_df["date"].iloc[-1])
            elif stamp_list:
                from_iso, to_iso = min(stamp_list), max(stamp_list)
            else:
                now_iso = dt.datetime.now(tz=dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                from_iso, to_iso = now_iso, now_iso
            resolved_inst = inferred_sym or symbol or ""
            layer = {
                "id": f"quant:notebook:{target.run_id or uuid4().hex[:12]}:{resolved_inst or 'run'}",
                "label": str(title or target.name or target.run_id or "Notebook run"),
                "instrumentId": resolved_inst,
                "timeframe": str(timeframe or "1d"),
                "adjustment": "raw",
                "window": {"from": from_iso, "to": to_iso},
                "panes": [],
                "series": [],
                "markers": markers,
            }
    elif isinstance(target, dict):
        layer = dict(target)
        if title and not _is_file_ref(layer) and "label" not in layer:
            layer["label"] = title
    else:
        raise TypeError("show_in_chart expects a RunHandle or a chart layer dict.")

    layer_or_ref: dict[str, Any]
    if _is_file_ref(layer):
        layer_or_ref = layer
    else:
        encoded = json.dumps(layer, ensure_ascii=False).encode("utf-8")
        if len(encoded) > _CHART_INLINE_LIMIT:
            staged = _staging_dir() / f"chart-layer-{uuid4().hex[:16]}.json"
            staged.write_bytes(encoded)
            layer_or_ref = {
                "path": str(staged),
                "sha256": hashlib.sha256(encoded).hexdigest(),
                "bytes": len(encoded),
            }
        else:
            layer_or_ref = layer

    try:
        call = _channel()
        if chart_id:
            existing = call("chart.read_chart", {"view": "one", "chartId": chart_id}, timeout=30)
            base_rev = int(
                existing.get("revision")
                if isinstance(existing, dict) and existing.get("revision") is not None
                else ((existing.get("chart") or {}).get("revision") if isinstance(existing, dict) else 0)
                or 0
            )
            operation: dict[str, Any] = {
                "op": "edit",
                "chartId": chart_id,
                "baseRevision": base_rev,
                "changes": [{"kind": "layer", "layer": layer_or_ref}],
            }
        else:
            operation = {
                "op": "create",
                "layers": [layer_or_ref],
            }
            if symbol:
                operation["symbol"] = symbol
            if timeframe:
                operation["timeframe"] = timeframe
        return call("chart.write_chart", {"operation": operation}, timeout=30)
    except Exception as exc:
        msg = str(exc).lower()
        if any(tok in msg for tok in ("unknown operation", "not_found", "unavailable", "no such operation", "chart")):
            raise RuntimeError(
                t("Chart module is not available for show_in_chart: {reason}", reason=str(exc))
            ) from exc
        raise


class _LibraryClient:
    """Stateless notebook helper for reading and publishing immutable snapshot library versions."""

    def read(
        self,
        name: str | None = None,
        *,
        version_id: str | None = None,
        version: int | None = None,
        start: str | None = None,
        end: str | None = None,
        as_of: str | None = None,
        date: str | None = None,
        symbols: list[str] | None = None,
        field: str | None = None,
        order: str | None = None,
    ) -> LibraryValues:
        """Read snapshot version values under strict ``availableAt <= asOf`` anti-lookahead filtering."""
        if not name and not version_id:
            raise ValueError("Specify either name or version_id to read a library snapshot.")

        payload: dict[str, Any] = {"format": "file"}
        if name is not None:
            payload["name"] = name
        if version_id is not None:
            payload["versionId"] = version_id
        if version is not None:
            payload["version"] = int(version)
        if start is not None:
            payload["start"] = _iso_date_or_instant(start, field="start")
        if end is not None:
            payload["end"] = _iso_date_or_instant(end, field="end")
        if as_of is not None:
            payload["asOf"] = _iso_date_or_instant(as_of, field="as_of")
        if date is not None:
            payload["date"] = _iso_date_or_instant(date, field="date")
        if symbols is not None:
            payload["symbols"] = [symbols] if isinstance(symbols, str) else [str(s) for s in symbols]
        if field is not None:
            payload["field"] = str(field)
        if order is not None:
            payload["order"] = str(order)

        answer = _channel()("quant.read_library_values", payload, timeout=None)
        frame = _frame_from_table_response(answer)
        for ts_col in ("date", "availableAt", "eventAt", "validUntil"):
            if ts_col in frame.columns and not frame.empty:
                if pd.api.types.is_datetime64_any_dtype(frame[ts_col]):
                    if frame[ts_col].dt.tz is None:
                        frame[ts_col] = frame[ts_col].dt.tz_localize("UTC")
                    else:
                        frame[ts_col] = frame[ts_col].dt.tz_convert("UTC")
                elif pd.api.types.is_string_dtype(frame[ts_col]):
                    frame[ts_col] = pd.to_datetime(frame[ts_col], format="ISO8601", utc=True)

        wrapped = LibraryValues(frame)
        wrapped.library_meta = dict(answer.get("meta") or {})
        wrapped.library_name = name or wrapped.library_meta.get("itemId")
        return wrapped

    def publish(
        self,
        data: pd.DataFrame | pd.Series | str | Path,
        name: str | None = None,
        *,
        kind: str = "signal",
        item_id: str | None = None,
        columns: dict[str, str] | None = None,
        market_hint: str | None = None,
        timing_rule: str | None = None,
        non_trading_day: str = "previous_close",
        timezone: str | None = None,
        currency: str | None = None,
        calendar_id: str | None = None,
        net_of_cost: bool | None = None,
        on_unmatched: str = "error",
        resolutions: dict[str, str] | None = None,
        note: str | None = None,
        poll_interval: float = 0.25,
    ) -> dict[str, Any]:
        """Publish a DataFrame/Series or workspace file as an immutable snapshot via Parquet staging.

        Anti-lookahead & metadata enforcement:
        - Requires explicit ``availableAt`` column OR explicit ``timing_rule`` (``'closeAt'`` or
          ``'openAt'``); never silently defaults to UTC midnight.
        - For ``kind='strategy_returns'``, requires explicit ``currency``, ``calendar_id``, and
          boolean ``net_of_cost``.
        - Writes DataFrames to Quant's per-``run_id`` private staging directory (never system TEMP)
          and guarantees staging file cleanup on completion, cancellation, or error.
        """
        if kind not in ("signal", "strategy_returns"):
            raise ValueError("kind must be 'signal' or 'strategy_returns'.")
        if not name and not item_id:
            raise ValueError("Specify either name or item_id when publishing a snapshot.")
        if non_trading_day not in _VALID_NON_TRADING_RULES:
            raise ValueError(f"non_trading_day must be one of {_VALID_NON_TRADING_RULES}.")
        if on_unmatched not in ("error", "skip"):
            raise ValueError("on_unmatched must be 'error' or 'skip'.")

        if kind == "strategy_returns":
            if not currency or not isinstance(currency, str):
                raise ValueError("currency is required when publishing strategy_returns.")
            if not calendar_id or not isinstance(calendar_id, str):
                raise ValueError("calendar_id is required when publishing strategy_returns.")
            if not isinstance(net_of_cost, bool):
                raise ValueError("net_of_cost (True/False) is required when publishing strategy_returns.")

        staged_path: Path | None = None
        try:
            if isinstance(data, (str, Path)):
                file_path = str(data)
                col_map = dict(columns or ({"date": "date", "symbol": "symbol", "value": "value"} if kind == "signal" else {"date": "date", "value": "value"}))
                has_avail = bool(col_map.get("availableAt"))
                if not has_avail:
                    if timing_rule not in _VALID_TIMING_RULES:
                        raise ValueError(
                            "Explicit timing semantics required: provide an 'availableAt' column or "
                            "pass timing_rule='closeAt' or timing_rule='openAt'."
                        )
                elif timing_rule is not None and timing_rule not in _VALID_TIMING_RULES:
                    raise ValueError(f"timing_rule must be one of {_VALID_TIMING_RULES}.")
            else:
                normalized = (
                    _normalize_strategy_returns_frame(data)
                    if kind == "strategy_returns"
                    else _normalize_temp_signal_frame(data)
                )
                if normalized.empty:
                    raise ValueError("Cannot publish an empty table to the snapshot library.")
                col_map = dict(columns or {})
                col_map.setdefault("date", "date")
                col_map.setdefault("value", "value")
                if kind == "signal":
                    col_map.setdefault("symbol", "symbol")
                if "field" in normalized.columns and "field" not in col_map:
                    col_map["field"] = "field"
                if kind == "signal" and "validUntil" in normalized.columns:
                    col_map.setdefault("validUntil", "validUntil")
                if "availableAt" in normalized.columns and "availableAt" not in col_map:
                    col_map["availableAt"] = "availableAt"
                has_avail = bool(col_map.get("availableAt") and col_map["availableAt"] in normalized.columns)
                if not has_avail:
                    if timing_rule not in _VALID_TIMING_RULES:
                        raise ValueError(
                            "Explicit timing semantics required: provide an 'availableAt' column or "
                            "pass timing_rule='closeAt' or timing_rule='openAt'."
                        )
                elif timing_rule is not None and timing_rule not in _VALID_TIMING_RULES:
                    raise ValueError(f"timing_rule must be one of {_VALID_TIMING_RULES}.")
                staged_path = _staging_dir() / f"publish-{uuid4().hex[:16]}.parquet"
                normalized.to_parquet(staged_path, index=False)
                file_path = str(staged_path)

            payload: dict[str, Any] = {
                "source": "from_import",
                "filePath": file_path,
                "kind": kind,
                "columns": col_map,
                **({"timingRule": timing_rule} if timing_rule is not None else {}),
                "nonTradingDay": non_trading_day,
                "onUnmatched": on_unmatched,
            }
            if name is not None:
                payload["name"] = name
            if item_id is not None:
                payload["itemId"] = item_id
            if market_hint is not None:
                payload["marketHint"] = market_hint
            if timezone is not None:
                payload["timezone"] = timezone
            if currency is not None:
                payload["currency"] = currency
            if calendar_id is not None:
                payload["calendarId"] = calendar_id
            if net_of_cost is not None:
                payload["netOfCost"] = net_of_cost
            if resolutions is not None:
                payload["resolutions"] = dict(resolutions)
            if note is not None:
                payload["note"] = note

            submitted = _channel()("quant.publish_snapshot", payload, timeout=None)
            if isinstance(submitted, dict) and "taskId" in submitted and "versionId" not in submitted:
                result, _ = _wait_task(submitted["taskId"], poll_interval=poll_interval)
                return result
            return submitted
        finally:
            _cleanup_staging_file(staged_path)


library = _LibraryClient()

__all__ = ["LibraryValues", "RunHandle", "SignalEvaluation", "backtest", "data", "evaluate_signal", "library", "run", "show_in_chart"]
