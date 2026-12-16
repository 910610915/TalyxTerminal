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
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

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

    def __init__(self, summary: dict[str, Any], materials: dict[str, Any] | None = None):
        self._summary = dict(summary)
        self._materials = dict(materials or {})
        self.cell: int | None = self._summary.get("cell")
        self._data_cache: ResearchData | None = None
        self._table_cache: dict[str, pd.DataFrame] = {}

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
            info = json.loads(Path(info_path).read_text(encoding="utf-8"))
            view = ResearchData(bars_df, info)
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
        """Read a run table via ``quant.read_run_table`` (using Parquet ``format='file'``)."""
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
    poll_interval: float = 0.25,
) -> ResearchData:
    """Freeze bars via ``quant.freeze_research_bars`` and return a ``ResearchData`` view.

    Computes adjusted price/volume views locally from exact float64 ``mp``/``mv`` multipliers,
    and exposes ``turnover``, ``raw_close``, ``raw_volume``, and real turnover-based ``vwap``.
    """
    if adjustment not in _VALID_ADJUSTMENTS:
        raise ValueError(f"adjustment must be one of {_VALID_ADJUSTMENTS}, got {adjustment!r}")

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
    if extras is not None:
        payload["extras"] = [str(e) for e in extras]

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
                loaded_extras[extra_key] = pd.read_parquet(extra_path)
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


def backtest(
    strategy: str,
    params: dict[str, Any] | None = None,
    *,
    temp_signal: pd.DataFrame | pd.Series | dict[str, Any] | None = None,
    signal_param: str = "signal",
    timing_rule: str = "closeAt",
    available_at_col: str | None = None,
    poll_interval: float = 0.25,
) -> RunHandle:
    """Run a strategy backtest from a notebook via ``quant.start_run(mode='notebook_backtest')``.

    - If ``temp_signal`` is a DataFrame/Series, writes it as Parquet inside Quant's per-``run_id``
      private staging directory (``TALYX_RUN_STAGING_DIR``, never system TEMP) and cleans it up.
    - Polls ``platform.tasks.get(taskId)`` (reading ``progress.runId``/``number``) and cancels
      via ``platform.tasks.cancel(taskId)`` on ``KeyboardInterrupt``.
    - Returns a ``RunHandle`` hydrated via ``quant.read_run``.
    """
    if not isinstance(strategy, str) or not strategy.strip():
        raise ValueError("strategy must be a non-empty strategy objectId or name.")
    if timing_rule not in _VALID_TIMING_RULES:
        raise ValueError(f"timing_rule must be one of {_VALID_TIMING_RULES}, got {timing_rule!r}")

    payload: dict[str, Any] = {"mode": "notebook_backtest", "strategy": strategy}
    if params is not None:
        payload["params"] = dict(params)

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

__all__ = ["LibraryValues", "RunHandle", "backtest", "data", "library", "run"]
