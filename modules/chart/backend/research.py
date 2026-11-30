"""Immutable overlays and the exact Market bar window shared by an embed and its saved chart."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError
from talyx_sdk import ContractError
from talyx_sdk.atomic import read_bytes_shared, write_atomic
from talyx_sdk.i18n import t

from vocabulary.identity import timeframe_nanoseconds
from vocabulary.python.types import FileRef

from . import bars
from .models import ResearchLayer

BAR_LIMIT = 200_000
MARKER_LIMIT = 20_000
PAGE_SIZE = 10_000  # Market.read_series maximum
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")


class LayerStore:
    """Content-addressed read-only sidecar storage for immutable ResearchLayer payloads."""

    def __init__(self, directory: Path):
        self.directory = directory

    def path_for(self, digest: str) -> Path:
        if not _DIGEST_RE.match(digest):
            raise ContractError("invalid_input", t("Invalid research layer digest"))
        return self.directory / f"{digest}.json"

    def write(self, layer: ResearchLayer) -> str:
        payload = layer.model_dump_json(by_alias=True).encode("utf-8")
        digest = hashlib.sha256(payload).hexdigest()
        target = self.directory / f"{digest}.json"
        if not target.exists():
            self.directory.mkdir(parents=True, exist_ok=True)
            write_atomic(target, payload)
        return digest

    def read(self, digest: str) -> dict:
        target = self.path_for(digest)
        try:
            data = read_bytes_shared(target)
        except OSError as error:
            raise ContractError("not_found", t("The stored research layer file is unavailable")) from error
        return json.loads(data)


def _externalize_layers_in_doc(raw: str | None, layer_store: LayerStore) -> tuple[str | None, bool]:
    """Convert v1 inline ResearchLayer entries in a serialized ChartDocument JSON into v2 sidecar references."""
    if not raw:
        return raw, False
    doc = json.loads(raw)
    if not isinstance(doc, dict):
        return raw, False
    layers = doc.get("layers")
    if not isinstance(layers, list) or not layers:
        return raw, False
    changed = False
    upgraded = []
    for item in layers:
        if not isinstance(item, dict):
            upgraded.append(item)
            continue
        if "digest" in item and "series" not in item and "markers" not in item:
            upgraded.append(item)
            continue
        full_fields = {
            key: item[key]
            for key in ("id", "label", "instrumentId", "timeframe", "adjustment", "window", "panes", "series", "markers")
            if key in item
        }
        full_fields.setdefault("panes", [])
        full_fields.setdefault("series", [])
        full_fields.setdefault("markers", [])
        validated = ResearchLayer.model_validate(full_fields)
        digest = layer_store.write(validated)
        upgraded.append({
            "id": validated.id,
            "label": validated.label,
            "instrumentId": validated.instrumentId,
            "timeframe": validated.timeframe,
            "adjustment": validated.adjustment,
            "window": validated.window.model_dump(mode="json", by_alias=True),
            "panes": [pane.model_dump(mode="json", by_alias=True) for pane in validated.panes],
            "visible": bool(item.get("visible", True)),
            "version": str(item.get("version") or uuid.uuid4().hex),
            "symbol": str(item.get("symbol") or ""),
            "digest": digest,
        })
        changed = True
    if not changed:
        return raw, False
    doc["layers"] = upgraded
    return json.dumps(doc, separators=(",", ":"), allow_nan=False), True


def migrate_v1_to_v2(data_dir: Path) -> None:
    """Data format v1 -> v2 migration: externalize inline research layers from chart.db into sidecar files."""
    db_path = data_dir / "chart.db"
    if not db_path.exists():
        return
    layer_store = LayerStore(data_dir / "research_layers")
    db = sqlite3.connect(db_path, isolation_level=None)
    try:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        db.execute("BEGIN")
        if "charts" in tables:
            rows = db.execute("SELECT id, document, saved_document FROM charts").fetchall()
            for chart_id, doc_raw, saved_raw in rows:
                new_doc, doc_changed = _externalize_layers_in_doc(doc_raw, layer_store)
                new_saved, saved_changed = _externalize_layers_in_doc(saved_raw, layer_store)
                if doc_changed or saved_changed:
                    db.execute("UPDATE charts SET document = ?, saved_document = ? WHERE id = ?",
                               (new_doc, new_saved, chart_id))
        if "changes" in tables:
            rows = db.execute("SELECT rowid, original, changed FROM changes WHERE kind = 'chart'").fetchall()
            for rowid, orig_raw, chg_raw in rows:
                new_orig, orig_changed = _externalize_layers_in_doc(orig_raw, layer_store)
                new_chg, chg_changed = _externalize_layers_in_doc(chg_raw, layer_store)
                if orig_changed or chg_changed:
                    db.execute("UPDATE changes SET original = ?, changed = ? WHERE rowid = ?",
                               (new_orig, new_chg, rowid))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    finally:
        db.close()


def milliseconds(text: str) -> int:
    try:
        instant = datetime.fromisoformat(text)
        return int((instant if instant.tzinfo else instant.replace(tzinfo=UTC)).timestamp() * 1000)
    except (ValueError, OverflowError) as error:
        raise ContractError("invalid_input", t("Invalid ISO-8601 time: {text}", text=text)) from error


def limit(item: str, count: int, maximum: int) -> None:
    if count > maximum:
        raise ContractError("too_large", t("{item} contains {count} entries, {value} over the {maximum} limit", item=item, count=f'{count:,}', value=f'{count - maximum:,}', maximum=f'{maximum:,}'))


def load_reference(ref: FileRef, module_data: Path) -> ResearchLayer:
    path = Path(ref.path).resolve()
    if not path.is_relative_to(module_data):
        raise ContractError("invalid_input", t("A research snapshot must come from module storage"))
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ContractError("not_found", t("The research snapshot file is unavailable")) from error
    if len(data) != ref.bytes or hashlib.sha256(data).hexdigest() != ref.sha256:
        raise ContractError("invalid_input", t("The research snapshot differs from its file reference"))
    try:
        return ResearchLayer.model_validate_json(data)
    except ValidationError as error:
        raise ContractError("invalid_input", "Invalid ResearchLayer file: " + str(error.errors(include_input=False)[:1])) from error


def check_layer(layer: ResearchLayer) -> tuple[int, int, bool]:
    start, end = milliseconds(layer.window.start), milliseconds(layer.window.to)
    if end < start:
        raise ContractError("invalid_input", t("Research window ends before it starts"))
    try:
        step = timeframe_nanoseconds(layer.timeframe)
    except ValueError as error:
        raise ContractError("invalid_input", str(error)) from error
    panes = [pane.key for pane in layer.panes]
    if "price" in panes or len(panes) != len(set(panes)):
        raise ContractError("invalid_input", t("Research panes need unique keys distinct from price"))
    for series in layer.series:
        limit(series.name, len(series.points), BAR_LIMIT)
        if series.pane != "price" and series.pane not in panes:
            raise ContractError("invalid_input", t("{name} refers to unknown pane {pane}", name=series.name, pane=series.pane))
        for point in series.points:
            milliseconds(point.time)
    limit("Trade markers", len(layer.markers), MARKER_LIMIT)
    for marker in layer.markers:
        milliseconds(marker.time)
    # Calendar months/years and exchange closures only reduce the possible count. Exchange daily opens
    # shift with DST, so only sub-day steps use this fast upper bound.
    safe_step = min(step or 86_400_000_000_000, 23 * 3_600_000_000_000)
    return start, end, (end - start) * 1_000_000 // safe_step >= BAR_LIMIT


async def history(market, instrument, series, start: int, end: int) -> dict:
    """Market reads the oldest page when start and end are supplied. Both bounds are inclusive."""
    columns = {key: [] for key in bars.FIELDS}
    count = 0
    cursor = start * 1_000_000
    while cursor <= end * 1_000_000:
        page = await market.client.read_series({"instrumentId": instrument["instrumentId"], "series": series,
                    "start": str(cursor), "end": str(end * 1_000_000), "limit": PAGE_SIZE, "fill": "await"})
        rows = page["columns"]
        count += len(rows["time"])
        if count <= BAR_LIMIT:
            for key, values in bars.columns(rows).items():
                columns[key].extend(values)
        if len(rows["time"]) < PAGE_SIZE:
            break
        cursor = int(rows["time"][-1]) + 1
    limit("Window bars", count, BAR_LIMIT)
    return columns
