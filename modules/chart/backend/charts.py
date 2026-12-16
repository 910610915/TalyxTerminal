"""Chart documents: the only way a chart changes.

Every change is a commit of commands at a base revision; the UI, AI and other modules commit
the same way. Each chart keeps 100 undo steps in memory (gone when TALYX closes). A chart has
its current revision and the revision the workspace was last saved with; closing a workspace
without saving returns its charts to the saved revision, and charts never saved go away.
"""
from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from . import research
from .commands import CommandError, apply
from .document import (
    BRICK_TYPES,
    MAX_UNDO,
    PRICE_PANE,
    ChartDocument,
    ComparisonAdd,
    Drawing,
    DrawingAdd,
    DrawingsReplace,
    Indicator,
    IndicatorAdd,
    IndicatorsReplace,
    LayerSet,
    Pane,
    SavedLayer,
    SelectionSet,
    drawing_group,
)
from .marketdata import Market


def supports_price_basis(instrument: dict) -> bool:
    """Only futures and perpetual/swap contracts carry distinct mark and index prices."""
    return str(instrument.get("marketType") or "").lower() in ("swap", "future", "perpetual")


def normalize_price_basis(instrument: dict, price_basis: str | None) -> str | None:
    if price_basis is None:
        return None
    if price_basis in ("mark", "index") and not supports_price_basis(instrument):
        return "last"
    return price_basis
from .models import ResearchLayer
from .store import Store

DEFAULT_INSTRUMENT = "okx:BTC/USDT"  # Market's exact form for a spot pair: VENUE:BASE/QUOTE
MAX_CHARTS_PER_WORKSPACE = 8
MAX_DRAWINGS_PER_GROUP = 2000


def _is_brick_group(group: str) -> bool:
    return any(group.endswith(f":{bt}") for bt in BRICK_TYPES)


@dataclass(frozen=True)
class _SyncedGroupDelta:
    """Layout-synced drawing changes in one non-brick symbol group:
    - ``added``: drawings that became layout-synced (created, promoted, or redone).
    - ``updated``: drawings already layout-synced whose geometry/style/state changed.
    - ``removed``: drawing ids that were layout-synced and are now deleted or unsynced.
    - ``order``: relative z-order of synced drawings when reordered or restored mid-stack.
    """
    added: tuple[Drawing, ...]
    updated: tuple[Drawing, ...]
    removed: frozenset[str]
    order: tuple[str, ...] | None = None


def _synced_deltas(before: ChartDocument, after: ChartDocument) -> dict[str, _SyncedGroupDelta]:
    deltas: dict[str, _SyncedGroupDelta] = {}
    for group in set(before.drawings) | set(after.drawings):
        if _is_brick_group(group):
            continue
        before_items = [
            item
            for item in before.drawings.get(group, ())
            if item.sync == "layout" and item.paneId == PRICE_PANE
        ]
        before_synced = {item.id: item for item in before_items}
        after_items = [
            item
            for item in after.drawings.get(group, ())
            if item.sync == "layout" and item.paneId == PRICE_PANE
        ]
        after_synced = {item.id: item for item in after_items}
        added = tuple(item for item in after_items if item.id not in before_synced)
        updated = tuple(
            item for item in after_items if item.id in before_synced and before_synced[item.id] != item
        )
        removed = frozenset(before_synced.keys() - after_synced.keys())
        surviving_before = [item.id for item in before_items if item.id in after_synced]
        surviving_after = [item.id for item in after_items if item.id in before_synced]
        order = (
            tuple(item.id for item in after_items)
            if len(after_items) >= 2 and (surviving_before != surviving_after or bool(added))
            else None
        )
        if added or updated or removed or order is not None:
            deltas[group] = _SyncedGroupDelta(added=added, updated=updated, removed=removed, order=order)
    return deltas


def _reorder_synced(existing: list[Drawing], order: tuple[str, ...]) -> list[Drawing] | None:
    """Reorder only layout-synced drawings in ``order`` within the slots they already occupy,
    leaving every unsynced local drawing at its exact z-order index."""
    rank = {drawing_id: idx for idx, drawing_id in enumerate(order)}
    slots = [
        idx for idx, item in enumerate(existing)
        if item.sync == "layout" and item.paneId == PRICE_PANE and item.id in rank
    ]
    if len(slots) < 2:
        return None
    current_items = [existing[idx] for idx in slots]
    ordered_items = sorted(current_items, key=lambda item: rank[item.id])
    if ordered_items == current_items:
        return None
    reordered = list(existing)
    for slot, item in zip(slots, ordered_items, strict=True):
        reordered[slot] = item
    return reordered


def _disambiguate_local_id(base_id: str, used: set[str]) -> str:
    prefix = base_id[:116]
    candidate = f"{prefix}-local"
    if candidate not in used:
        return candidate
    index = 2
    while True:
        suffix = f"-local-{index}"
        candidate = f"{base_id[:128 - len(suffix)]}{suffix}"
        if candidate not in used:
            return candidate
        index += 1


def _apply_synced_deltas(
    document: ChartDocument,
    deltas: dict[str, _SyncedGroupDelta],
    *,
    history: bool = False,
) -> ChartDocument | None:
    """Apply layout-synced deltas to one peer document (or one of its history snapshots).

    In live documents (``history=False``), ``added`` and ``updated`` upsert into the group.
    In history snapshots (``history=True``), ``updated`` only updates drawings that already
    exist as synced in that snapshot so earlier undo steps (before a drawing was created)
    remain intact.
    """
    if not deltas:
        return None
    next_drawings: dict[str, list[Drawing]] | None = None
    for group, delta in deltas.items():
        existing = list(document.drawings.get(group, ()))
        group_changed = False
        if delta.removed:
            kept = [item for item in existing if not (item.id in delta.removed and item.sync == "layout")]
            if len(kept) != len(existing):
                existing = kept
                group_changed = True
        by_id = {item.id: idx for idx, item in enumerate(existing)}
        used_ids = set(by_id)
        for is_added, items in ((True, delta.added), (False, delta.updated)):
            for incoming in items:
                incoming_copy = incoming.model_copy(deep=True)
                if incoming.id in by_id:
                    idx = by_id[incoming.id]
                    current = existing[idx]
                    if current.sync == "layout":
                        if current != incoming_copy:
                            existing[idx] = incoming_copy
                            group_changed = True
                    elif not history or is_added:
                        # Collision with an unsynced local copy (for example, from an earlier copyOf split):
                        # promote in place if unchanged, otherwise preserve the peer's local edit under a distinct id.
                        if current.model_copy(update={"sync": "layout"}) == incoming_copy:
                            existing[idx] = incoming_copy
                            group_changed = True
                        elif len(existing) < MAX_DRAWINGS_PER_GROUP:
                            local_id = _disambiguate_local_id(current.id, used_ids)
                            used_ids.add(local_id)
                            existing[idx] = current.model_copy(update={"id": local_id})
                            by_id[local_id] = idx
                            by_id[incoming.id] = len(existing)
                            existing.append(incoming_copy)
                            group_changed = True
                elif not history or is_added:
                    if len(existing) < MAX_DRAWINGS_PER_GROUP:
                        by_id[incoming.id] = len(existing)
                        used_ids.add(incoming.id)
                        existing.append(incoming_copy)
                        group_changed = True
        if delta.order is not None:
            reordered = _reorder_synced(existing, delta.order)
            if reordered is not None:
                existing = reordered
                group_changed = True
        if group_changed:
            if next_drawings is None:
                next_drawings = dict(document.drawings)
            if existing:
                next_drawings[group] = existing
            else:
                next_drawings.pop(group, None)
    if next_drawings is None:
        return None
    return document.model_copy(update={"drawings": next_drawings})


def _sync_history_stack(
    stack: list[ChartDocument],
    current: ChartDocument,
    deltas: dict[str, _SyncedGroupDelta],
) -> list[ChartDocument]:
    synced: list[ChartDocument] = []
    for snapshot in stack:
        next_snapshot = _apply_synced_deltas(snapshot, deltas, history=True) or snapshot
        if synced and synced[-1] == next_snapshot:
            continue
        synced.append(next_snapshot)
    while synced and synced[-1] == current:
        synced.pop()
    return synced


@dataclass
class Entry:
    id: str
    workspace: str
    revision: int
    document: ChartDocument
    saved_revision: int | None
    saved_document: ChartDocument | None = None
    undo: list[ChartDocument] = field(default_factory=list)
    redo: list[ChartDocument] = field(default_factory=list)


class Charts:
    def __init__(self, store: Store, market: Market, publish: Callable[[str, dict], None],
                 layer_store: research.LayerStore | None = None):
        self.store, self.market, self.publish = store, market, publish
        self.layer_store = layer_store or research.LayerStore(store.path.parent / "research_layers")
        self.entries: dict[str, Entry] = {}
        self.listeners: dict[str, list[Callable[[Entry, ChartDocument], None]]] = {}
        self.changed: list[Callable[[str, str, ChartDocument | None], None]] = []  # alerts follow drawings

    def entry(self, workspace: str, chart_id: str) -> Entry:
        entry = self.entries.get(chart_id)
        if entry is None:
            stored = self.store.chart(chart_id)
            if stored is None:
                raise ContractError("not_found", t("No chart {chart_id}", chart_id=chart_id))
            saved_doc = ChartDocument.model_validate(stored["savedDocument"]) if stored["savedDocument"] else None
            entry = self.entries[chart_id] = Entry(chart_id, stored["workspace"], stored["revision"],
                                                   ChartDocument.model_validate(stored["document"]),
                                                   stored["savedRevision"], saved_doc)
        if entry.workspace != workspace:
            raise ContractError("not_found", t("No chart {chart_id} in this workspace", chart_id=chart_id))
        return entry

    @staticmethod
    def is_saved(entry: Entry) -> bool:
        if entry.saved_revision is None:
            return False
        return entry.revision == entry.saved_revision or entry.saved_document == entry.document

    @staticmethod
    def state(entry: Entry) -> dict:
        return {"chartId": entry.id, "revision": entry.revision,
                "document": entry.document.for_view(),
                "drawingGroup": drawing_group(entry.document), "canUndo": bool(entry.undo), "canRedo": bool(entry.redo)}

    async def default_instrument(self) -> dict:
        """A new chart without a symbol: OKX BTC/USDT spot (live around the clock, no account)."""
        record, = await self.market.records([DEFAULT_INSTRUMENT])
        return record

    async def create(self, workspace: str, instrument_id: str | None, timeframe: str | None,
                     import_id: str | None, copy_of: str | None, *, indicators: list[Indicator] | None = None,
                     layers: Sequence[ResearchLayer] = (), price_basis: str | None = None,
                     chart_type: str | None = None, adjustment: str | None = None) -> dict:
        chart_id = "chart-" + uuid.uuid4().hex[:12]
        if copy_of is not None:
            document = self.entry(workspace, copy_of).document.model_copy(update={"id": chart_id}, deep=True)
        else:
            instrument = (await self.market.instrument(instrument_id))[0] if instrument_id else \
                await self.default_instrument()
            # An indicator drawn below the price (RSI) comes with its own pane, as when added to a chart.
            extra_panes = list(dict.fromkeys(item.paneId for item in indicators or [] if item.paneId != PRICE_PANE))
            panes = [Pane(id=PRICE_PANE, height=3.0), *(Pane(id=pane_id) for pane_id in extra_panes)]
            saved_layers = [await self.prepare_layer(layer, instrument) for layer in layers]
            normalized_basis = normalize_price_basis(instrument, price_basis)
            effective_adjustment = layers[0].adjustment if layers else adjustment
            series = self.market.default_series(instrument, timeframe or "1d", import_id=import_id,
                                                **({"price_basis": normalized_basis} if normalized_basis else {}),
                                                **({"adjustment": effective_adjustment} if effective_adjustment else {}))
            if layers:
                ids = {layer.id for layer in layers}
                for old_id in self.store.charts(workspace):
                    old = self.entry(workspace, old_id)
                    if any(item.id in ids for item in old.document.layers):
                        return self.commit_resolved(old, [{"type": "selection.set", "instrument": instrument, "series": series},
                            *({"type": "layer.set", "layer": layer.model_dump(mode="json", by_alias=True)} for layer in saved_layers)])
            document = ChartDocument(id=chart_id, instrument=instrument, panes=panes,
                                     chartType=chart_type or "candles",
                                     layers=saved_layers,
                                     series=series,
                                     # TradingView's: a new chart comes with Volume, an indicator like any other.
                                     indicators=indicators if indicators is not None else [Indicator.model_validate(
                                         {"id": "volume", "definition": {"source": "builtin", "id": "volume"}})])
        self.store.put_chart(chart_id, workspace, 1, document.model_dump(mode="json", by_alias=True))
        entry = self.entries[chart_id] = Entry(chart_id, workspace, 1, document, None, None)
        self.published(entry)
        return self.state(entry)

    async def prepare_layer(self, layer: ResearchLayer, instrument: dict) -> SavedLayer:
        start, end, count_bars = research.check_layer(layer)
        if instrument["instrumentId"] != layer.instrumentId:
            instrument, _ = await self.market.instrument(layer.instrumentId)
        if count_bars:
            series = self.market.default_series(instrument, layer.timeframe, adjustment=layer.adjustment)
            await research.history(self.market, instrument, series, start, end)
        digest = self.layer_store.write(layer)
        return SavedLayer(
            id=layer.id, label=layer.label, instrumentId=layer.instrumentId,
            timeframe=layer.timeframe, adjustment=layer.adjustment,
            window=layer.window, panes=layer.panes,
            symbol=instrument["displaySymbol"], version=uuid.uuid4().hex, digest=digest,
        )

    async def resolve(self, document: ChartDocument, commands: list) -> list[dict]:
        """The commands as values; ``selection.set`` and ``comparison.add`` with Market's instrument
        and default series."""
        resolved = []
        selected_instrument, selected_series = document.instrument, document.series
        for command in commands:
            whole = isinstance(command, (DrawingAdd, IndicatorAdd, DrawingsReplace, IndicatorsReplace))
            value = command.model_dump(mode="json", by_alias=True, exclude_unset=not whole)
            if isinstance(command, SelectionSet):
                instrument = selected_instrument
                instrument_changed = bool(command.instrumentId and command.instrumentId != instrument["instrumentId"])
                if instrument_changed:
                    instrument = (await self.market.instrument(command.instrumentId))[0]
                    # Back on a research layer's instrument, the chart takes the layer's adjustment so the layer shows.
                    choice = next(({"adjustment": layer.adjustment} for layer in document.layers
                                   if layer.instrumentId == instrument["instrumentId"]), {})
                else:
                    current = selected_series
                    choice = {"price_basis": current["priceBasis"], "adjustment": current["adjustment"],
                              "adjustment_anchor": current.get("adjustmentAnchor"),
                              "import_id": current.get("importId")}
                choice.update({key: value for key, value in (
                    ("price_basis", command.priceBasis), ("adjustment", command.adjustment),
                    ("adjustment_anchor", command.adjustmentAnchor), ("import_id", command.importId)) if value is not None})
                if "price_basis" in choice:
                    choice["price_basis"] = normalize_price_basis(instrument, choice["price_basis"])
                if choice.get("adjustment_anchor") == "latest":
                    choice["adjustment_anchor"] = None
                series = self.market.default_series(instrument, command.timeframe or selected_series["timeframe"],
                                                    **choice)
                selected_instrument, selected_series = instrument, series
                value = {"type": "selection.set", "instrument": instrument, "series": series}
            elif isinstance(command, LayerSet):
                layer = await self.prepare_layer(command.layer, selected_instrument)
                value["layer"] = layer.model_dump(by_alias=True)
            elif isinstance(command, ComparisonAdd):
                instrument = (await self.market.instrument(command.instrumentId))[0]
                series = self.market.default_series(instrument, selected_series["timeframe"])
                value = {**value, "instrument": instrument, "series": series}
            resolved.append(value)
        return resolved

    async def commit(self, workspace: str, chart_id: str, base_revision: int, commands: list,
                     *, sync_chart_ids: Sequence[str] = ()) -> dict:
        entry = self.entry(workspace, chart_id)
        if base_revision != entry.revision:
            raise ContractError("conflict", t("The chart changed meanwhile"), {"revision": entry.revision})
        resolved = await self.resolve(entry.document, commands)
        if base_revision != entry.revision:
            raise ContractError("conflict", t("The chart changed meanwhile"), {"revision": entry.revision})
        return self.commit_resolved(entry, resolved, sync_chart_ids=sync_chart_ids)

    def commit_resolved(self, entry: Entry, resolved: list[dict],
                        *, sync_chart_ids: Sequence[str] = ()) -> dict:
        try:
            document = apply(entry.document, resolved)
        except (CommandError, ValueError) as error:
            raise ContractError("invalid_input", str(error)) from error
        previous = entry.document

        def _update_history() -> None:
            entry.undo = [*entry.undo, previous][-MAX_UNDO:]
            entry.redo = []

        return self._commit_with_sync(entry, document, on_commit=_update_history, sync_chart_ids=sync_chart_ids)

    def step(self, workspace: str, chart_id: str, back: bool,
             *, sync_chart_ids: Sequence[str] = ()) -> dict:
        entry = self.entry(workspace, chart_id)
        source, target = (entry.undo, entry.redo) if back else (entry.redo, entry.undo)
        if not source:
            raise ContractError("invalid_input", t("Nothing to undo") if back else t("Nothing to redo"))
        current = entry.document

        def _update_history() -> None:
            source.pop()
            target.append(current)

        return self._commit_with_sync(entry, source[-1], on_commit=_update_history, sync_chart_ids=sync_chart_ids)

    def _commit_with_sync(
        self,
        entry: Entry,
        document: ChartDocument,
        *,
        on_commit: Callable[[], None] | None,
        sync_chart_ids: Sequence[str],
    ) -> dict:
        deltas = _synced_deltas(entry.document, document) if sync_chart_ids else {}
        peer_updates: list[tuple[Entry, ChartDocument, ChartDocument, list[ChartDocument], list[ChartDocument]]] = []
        if deltas:
            seen: set[str] = {entry.id}
            for peer_id in sync_chart_ids:
                if peer_id in seen:
                    continue
                seen.add(peer_id)
                try:
                    peer = self.entry(entry.workspace, peer_id)
                except ContractError:
                    continue
                next_peer = _apply_synced_deltas(peer.document, deltas)
                if next_peer is None:
                    continue
                next_undo = _sync_history_stack(peer.undo, next_peer, deltas)
                next_redo = _sync_history_stack(peer.redo, next_peer, deltas)
                peer_updates.append((peer, peer.document, next_peer, next_undo, next_redo))
        if not peer_updates:
            self.set(entry, document, on_commit=on_commit)
            return self.state(entry)

        previous, revision = entry.document, entry.revision + 1
        with self.store.transaction():
            self.store.put_chart(entry.id, entry.workspace, revision, document.model_dump(mode="json", by_alias=True))
            for peer, _peer_prev, next_peer, _peer_undo, _peer_redo in peer_updates:
                self.store.put_chart(
                    peer.id,
                    peer.workspace,
                    peer.revision + 1,
                    next_peer.model_dump(mode="json", by_alias=True),
                )
        entry.document, entry.revision = document, revision
        if on_commit is not None:
            on_commit()
        for peer, _peer_prev, next_peer, next_undo, next_redo in peer_updates:
            peer.document = next_peer
            peer.revision += 1
            peer.undo = next_undo
            peer.redo = next_redo
        self._notify(entry, previous)
        for peer, peer_prev, _next_peer, _peer_undo, _peer_redo in peer_updates:
            self._notify(peer, peer_prev)
        return {**self.state(entry), "syncedCharts": [self.state(peer) for peer, *_ in peer_updates]}

    def _notify(self, entry: Entry, previous: ChartDocument) -> None:
        self.published(entry)
        if previous.drawings != entry.document.drawings:
            self.drawings_changed(entry.workspace, entry.id, entry.document)
        for listener in self.listeners.get(entry.id, ()):
            listener(entry, previous)

    def delete(self, workspace: str, chart_id: str) -> dict:
        """Delete one chart document from the workspace, notify alerts and mounted panels."""
        entry = self.entry(workspace, chart_id)
        self.store.delete_chart(chart_id)
        self.entries.pop(chart_id, None)
        self.drawings_changed(workspace, chart_id, None)
        self.publish(workspace, {"type": "chart_removed", "chartId": chart_id})
        return {"chartId": chart_id, "revision": entry.revision}

    def set(self, entry: Entry, document: ChartDocument, *, on_commit: Callable[[], None] | None = None) -> None:
        """The chart's next revision: written first, so a write that fails leaves the chart (and its undo) as it was and
        the caller's base revision still current."""
        previous, revision = entry.document, entry.revision + 1
        self.store.put_chart(entry.id, entry.workspace, revision, document.model_dump(mode="json", by_alias=True))
        entry.document, entry.revision = document, revision
        if on_commit is not None:
            on_commit()
        self._notify(entry, previous)

    def drawings_changed(self, workspace: str, chart_id: str, document: ChartDocument | None) -> None:
        for listener in self.changed:
            listener(workspace, chart_id, document)

    def published(self, entry: Entry) -> None:
        self.publish(entry.workspace, {"type": "chart", "chartId": entry.id, "revision": entry.revision,
                                       "saved": self.is_saved(entry)})

    def save(self, workspace: str, charts: list[dict]) -> None:
        if len(charts) > MAX_CHARTS_PER_WORKSPACE:
            raise ContractError("invalid_input", t("A workspace can hold at most {limit} charts", limit=MAX_CHARTS_PER_WORKSPACE))
        kept = {}
        for item in charts:
            entry = self.entry(workspace, item["chartId"])
            if item["revision"] != entry.revision:
                raise ContractError("conflict", t("The chart changed meanwhile"), {"revision": entry.revision})
            kept[entry.id] = entry
        removed = self.store.charts(workspace, saved_only=True) - kept.keys()
        with self.store.transaction():
            for chart_id in removed:
                self.store.delete_chart(chart_id)
            for chart_id in kept:
                self.store.save_chart(chart_id)
        for chart_id in removed:
            self.entries.pop(chart_id, None)
            self.drawings_changed(workspace, chart_id, None)
        for entry in kept.values():
            entry.saved_revision = entry.revision
            entry.saved_document = entry.document
            self.published(entry)

    def workspace_closed(self, workspace: str) -> None:
        """Back to the saved revision; never-saved charts go away. Undo history goes too."""
        notifications: list[tuple[str, ChartDocument | None]] = []
        with self.store.transaction():
            for chart_id in self.store.charts(workspace):
                stored = self.store.chart(chart_id)
                self.entries.pop(chart_id, None)
                if stored is None:
                    continue
                if stored["savedRevision"] is None:
                    self.store.delete_chart(chart_id)
                    notifications.append((chart_id, None))
                elif stored["savedRevision"] != stored["revision"]:
                    self.store.revert_chart(chart_id)
                    notifications.append((chart_id, ChartDocument.model_validate(stored["savedDocument"])))
        for chart_id, doc in notifications:
            self.drawings_changed(workspace, chart_id, doc)

    def listen(self, chart_id: str, listener: Callable[[Entry, ChartDocument], None]) -> Callable[[], None]:
        self.listeners.setdefault(chart_id, []).append(listener)
        return lambda: self.listeners[chart_id].remove(listener)
