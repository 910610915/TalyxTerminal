"""Indicator definitions (built-in and the user's) and running them on feeds.

There is one kind of indicator: a Pine (PyneCore) script. Built-ins ship in ``builtin/``; a
user indicator is a ``.py`` file or a folder with ``main.py`` in Chart's indicator directory.
A definition's identity is the digest of its code. Indicators run in the Pine worker on a
feed's bars; ``PineLink`` hands one feed's bars to the engine once, however many indicators
and consumers read it.
"""
from __future__ import annotations

import ast
import asyncio
import hashlib
import shutil
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from vocabulary.instruments import derived_value_instrument

from ..derivatives import (
    NativeDerivativeInstance,
    NativeDerivativesManager,
    derivative_reads_view,
    is_native_derivative,
)
from ..derived import PRICE_SUFFIXES, PointsFeed, derived_of, parse_derived_suffix
from ..derived_native import (
    NativeDerivedInstance,
    NativeDerivedManager,
    derived_definition,
    is_derived_indicator,
)
from ..feeds import Feed, Hub, ProjectedFeed, is_feed_historical
from ..marketdata import market_timeframe
from ..orderflow import (
    NativeInstance,
    NativeOrderFlowManager,
    is_native_builtin,
    native_catalog_entry,
    native_definition,
    native_refs,
)
from . import signals as pine_signals
from . import visible
from .engine import Definition, Instance, PineEngine, pool_size, series_unavailable
from .history import FIELDS as PINE_FIELDS
from .symbols import iter_project_py_files, split_symbol

BUILTIN = Path(__file__).parents[1] / "builtin"
INTRABARS = 200_000  # bars a request.security feed holds at most: TradingView's lower-timeframe limit
ALERT_CONDITION = "alertcondition:"  # the worker's row key prefix for an alertcondition's value


def digest_of(paths: list[Path], root: Path) -> str:
    hasher = hashlib.sha256()
    for path in sorted(paths):
        hasher.update(path.relative_to(root).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return hasher.hexdigest()


def constants_of(path: Path) -> dict:
    """The script's ``DESCRIPTION`` and ``CATEGORY`` (TradingView-style: Trend, Oscillators, ...)
    and the titles of its ``alertcondition`` calls."""
    tree = ast.parse(path.read_bytes())
    found = {"description": "", "category": "Other", "alertConditions": []}
    for node in tree.body:
        name = getattr(node.targets[0], "id", None) if isinstance(node, ast.Assign) else None
        if name in ("DESCRIPTION", "CATEGORY") and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            found[name.lower()] = node.value.value
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == "alertcondition":
            title = next((item.value for item in node.keywords if item.arg == "title"),
                         node.args[1] if len(node.args) > 1 else None)
            found["alertConditions"].append(title.value if isinstance(title, ast.Constant) else "Alert")
    return found


class Catalog:
    def __init__(self, engine: PineEngine, user_dir: Path):
        self.engine, self.user_dir = engine, user_dir
        user_dir.mkdir(parents=True, exist_ok=True)  # Chart declares it to Developer: it exists from the start
        self.described: dict[tuple[str, str, str], dict] = {}
        self._inflight: dict[tuple[str, str, str], asyncio.Task[dict]] = {}

    def definition(self, ref: dict) -> Definition:
        if is_native_builtin(ref):
            return native_definition(ref)
        if is_derived_indicator(ref):
            return derived_definition(ref)
        if ref["source"] == "builtin":
            path = BUILTIN / f"{ref['id']}.py"
            if not path.is_file() or path.parent != BUILTIN:
                raise ContractError("not_found", t("No built-in indicator {id}", id=ref['id']))
            return Definition(digest=digest_of([path], BUILTIN), path=path)
        path = (self.user_dir / ref["id"]).resolve()
        if not path.is_relative_to(self.user_dir.resolve()):
            raise ContractError("not_found", t("No indicator {id}", id=ref['id']))
        if path.is_dir():
            files = iter_project_py_files(path)
            return Definition(digest=digest_of(files, path), path=path / "main.py", root=path)
        if path.suffix == ".py" and path.is_file():
            return Definition(digest=digest_of([path], path.parent), path=path)
        raise ContractError("not_found", t("No indicator {id}", id=ref['id']))

    @staticmethod
    def reads_view(definition: Definition, params: dict | None = None) -> bool:
        """Whether the code reads the chart's visible range: it runs on charts only."""
        if definition.digest.startswith("native:"):
            return derivative_reads_view(definition, params)
        if definition.digest.startswith("derived:"):
            return False
        return visible.uses(definition.digest, definition.path, definition.root)

    @staticmethod
    def reads_signals(definition: Definition) -> bool:
        """Whether the code reads external signals: it runs on charts and read_data, not alerts."""
        if definition.digest.startswith(("native:", "derived:")):
            return False
        return pine_signals.uses(definition.digest, definition.path, definition.root)

    async def signal_channels(self, ref: dict, definition: Definition, params: dict) -> list[str]:
        """Return every unique non-empty external signal channel ref configured or referenced by this indicator."""
        channels: list[str] = []
        seen: set[str] = set()
        if not definition.digest.startswith(("native:", "derived:")):
            entry = await self.describe(ref)
            for item in entry.get("inputs") or ():
                if item.get("type") == "signal_channel":
                    item_id = item["id"]
                    raw = params[item_id] if item_id in params else item.get("default")
                    if isinstance(raw, str):
                        ch = raw.strip()
                        if ch and ch not in seen:
                            seen.add(ch)
                            channels.append(ch)
            include_defaults = bool(entry.get("error"))
            for ch in pine_signals.extract_channel_literals(
                definition.digest,
                definition.path,
                definition.root,
                include_input_defaults=include_defaults,
            ):
                if ch not in seen:
                    seen.add(ch)
                    channels.append(ch)
        return channels

    # Built-in Pine scripts superseded by native backend implementations stay resolvable by id
    # for saved charts, but are hidden from catalog listings to avoid duplicate entries.
    _HIDDEN_BUILTINS = frozenset({"cumulative_volume_delta", "open_interest", "funding_rate"})

    def refs(self) -> list[dict]:
        builtin = [
            {"source": "builtin", "id": path.stem}
            for path in sorted(BUILTIN.glob("*.py"))
            if path.stem not in self._HIDDEN_BUILTINS
        ] + native_refs()
        user = [{"source": "user", "id": path.name} for path in sorted(self.user_dir.iterdir())
                if path.suffix == ".py" or path.is_dir() and (path / "main.py").is_file()]
        return builtin + user

    def _static_metadata(self, definition: Definition) -> tuple[dict, bool, bool, list[str]]:
        try:
            constants = constants_of(definition.path)
        except (SyntaxError, UnicodeDecodeError, ValueError, OSError):
            constants = {"description": "", "category": "Other", "alertConditions": []}
        code_channels = list(
            pine_signals.extract_channel_literals(
                definition.digest,
                definition.path,
                definition.root,
                include_input_defaults=False,
            )
        )
        return constants, self.reads_view(definition), self.reads_signals(definition), code_channels

    async def _describe_uncached(self, ref: dict, definition: Definition, key: tuple[str, str, str]) -> dict:
        reply = await self.engine.describe(definition)
        base = {"source": ref["source"], "id": ref["id"], "digest": definition.digest}
        if "ok" in reply:   # code that failed to load may not even parse: only loaded code is read for these
            constants, visible_range, reads_signals, code_channels = await asyncio.to_thread(
                self._static_metadata, definition
            )
            entry = {
                **base,
                "visibleRange": visible_range,
                "readsSignals": reads_signals,
                "codeSignalChannels": code_channels,
                **constants,
                **reply["ok"],
                "error": None,
                "line": None,
            }
            self.described[key] = entry
            return entry
        entry = {
            **base,
            "visibleRange": False,
            "readsSignals": False,
            "codeSignalChannels": [],
            "description": "",
            "category": "Other",
            "alertConditions": [],
            "title": ref["id"],
            "shortTitle": ref["id"],
            "overlay": False,
            "inputs": [],
            "error": reply["error"],
            "line": reply["line"],
        }
        # Never poison the digest cache with transient worker/timeout failures.
        if not reply.get("transient"):
            self.described[key] = entry
        return entry

    async def describe(self, ref: dict) -> dict:
        if is_native_builtin(ref):
            return native_catalog_entry(ref)
        definition = await asyncio.to_thread(self.definition, ref)
        key = (ref["source"], ref["id"], definition.digest)
        cached = self.described.get(key)
        if cached is not None:
            return cached
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.create_task(self._describe_uncached(ref, definition, key))
            self._inflight[key] = task

            def _cleanup(done: asyncio.Task[dict], k: tuple[str, str, str] = key) -> None:
                if self._inflight.get(k) is done:
                    del self._inflight[k]
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(_cleanup)
        return await asyncio.shield(task)

    async def entries(self) -> list[dict]:
        refs = await asyncio.to_thread(self.refs)
        sem = asyncio.Semaphore(max(2, pool_size(())))

        async def _one(ref: dict) -> dict | None:
            async with sem:
                try:
                    return await self.describe(ref)
                except FileNotFoundError:
                    return None
                except ContractError as error:
                    if error.code == "not_found":
                        return None
                    raise

        results = await asyncio.gather(*(_one(ref) for ref in refs))
        return [entry for entry in results if entry is not None]


def pine_bar(columns: dict, index: int) -> dict:
    return {name: columns[name][index] for name in PINE_FIELDS}


class PineLink:
    """Hands one feed's bars to the engine. On brick chart types the last confirmed brick runs
    as the forming bar (it can still grow); provisional bricks are not computed."""

    def __init__(self, feed: Feed | ProjectedFeed, engine: PineEngine):
        self.feed, self.engine = feed, engine
        self.users = 0
        self.fed = 0
        self.last: dict | None = None
        feed.listeners.append(self)
        if feed.ready.is_set():
            self.on_replaced(feed)

    def split(self) -> tuple[int, dict | None]:
        feed = self.feed
        if not feed.projected:
            return len(feed.columns["time"]), feed.forming
        if feed.kind == "heikin_ashi":
            closed = feed.confirmed
            forming = pine_bar(feed.columns, closed) if len(feed.columns["time"]) > closed else None
            return closed, forming
        closed = max(0, feed.confirmed - 1)
        return closed, pine_bar(feed.columns, closed) if feed.confirmed else None

    def on_replaced(self, feed) -> None:
        closed, forming = self.split()
        columns = {name: feed.columns[name][:closed] for name in PINE_FIELDS}
        raw = feed.raw
        replay = bool(getattr(raw, "replay", False))
        replay_end = None
        if replay and isinstance(getattr(raw, "all", None), dict):
            all_closes = raw.all.get("closeTime") or raw.all.get("time") or ()
            if all_closes:
                replay_end = all_closes[-1]
        self.engine.set_series(
            feed.key,
            feed.syminfo,
            columns,
            forming,
            whole=raw.whole.is_set(),
            replay=replay,
            historical=is_feed_historical(raw),
            forming_seq=getattr(feed, "forming_seq", None) if not feed.projected and feed.forming is not None else None,
            end=replay_end,
        )
        self.fed = closed
        self.last = pine_bar(feed.columns, closed - 1) if closed else None

    def on_appended(self, feed, count: int) -> None:
        start = max(0, len(feed.columns["time"]) - count)
        rows = [pine_bar(feed.columns, index) for index in range(start, len(feed.columns["time"]))]
        if rows:
            self.engine.bars(feed.key, rows)
        self.fed = len(feed.columns["time"])

    def on_forming(self, feed) -> None:
        if not feed.projected and feed.forming is not None:
            self.engine.bar(
                feed.key,
                {name: feed.forming[name] for name in PINE_FIELDS},
                False,
                seq=getattr(feed, "forming_seq", None),
            )

    def on_spliced(self, feed, start: int) -> None:
        closed, forming = self.split()
        if closed < self.fed or self.fed and pine_bar(feed.columns, self.fed - 1) != self.last:
            self.on_replaced(feed)
            return
        rows = [pine_bar(feed.columns, index) for index in range(self.fed, closed)]
        if rows:
            self.engine.bars(feed.key, rows)
        self.fed = closed
        self.last = pine_bar(feed.columns, closed - 1) if closed else None
        if forming is not None:
            self.engine.bar(feed.key, forming, False)

    def on_format(self, feed) -> None:
        pass  # syminfo.mintick follows the format the next time the series is set

    def on_status(self, feed) -> None:
        pass

    def close(self) -> None:
        self.feed.listeners.remove(self)
        self.engine.drop_series(self.feed.key)


class SecondaryLink:
    """Hands a feed a script reads with request.security to the engine: Market's newest page at once,
    then its whole window and the bars after it (a new history restarts the scripts reading it, as the
    chart's own window does)."""

    def __init__(self, engine: PineEngine, need: tuple[str, str], feed: Feed | PointsFeed):
        self.engine, self.need, self.feed = engine, need, feed
        feed.listeners.append(self)
        self.on_replaced(feed)

    @staticmethod
    def row(columns: dict, index: int) -> dict:
        return {name: columns[name][index] for name in PINE_FIELDS}

    def on_replaced(self, feed) -> None:
        self.engine.set_secondary(self.need, {name: list(feed.columns[name]) for name in PINE_FIELDS}, feed.forming)

    def on_appended(self, feed, count: int) -> None:
        for index in range(len(feed.columns["time"]) - count, len(feed.columns["time"])):
            self.engine.secondary_bar(self.need, self.row(feed.columns, index), True)

    def on_forming(self, feed) -> None:
        if feed.forming is not None:
            self.engine.secondary_bar(self.need, feed.forming, False)

    def on_spliced(self, feed, start: int) -> None:
        pass

    def on_status(self, feed) -> None:
        pass  # failing after its history: the scripts keep the bars they have

    def on_format(self, feed) -> None:
        pass

    def close(self) -> None:
        self.feed.listeners.remove(self)


class Pins:
    """The code an alert was made with: a copy per digest, so the alert keeps computing what it
    was made on after the indicator changes (and says it is outdated)."""

    def __init__(self, catalog: Catalog, directory: Path):
        self.catalog, self.directory = catalog, directory

    def _pinned_entry(self, ref: dict, copy: Path) -> Definition:
        if ref["source"] == "user" and not ref["id"].endswith(".py"):  # a project folder
            return Definition(digest=copy.name, path=copy / "main.py", root=copy)
        return Definition(digest=copy.name, path=copy / (ref["id"] if ref["source"] == "user" else f"{ref['id']}.py"))

    def pin(self, ref: dict, params: dict | None = None) -> str:
        if is_derived_indicator(ref):
            return derived_definition(ref).digest
        definition = self.catalog.definition(ref)
        if self.catalog.reads_view(definition, params):
            raise ContractError("unsupported", t("{id} reads the chart's visible range, so it runs on charts only", id=ref['id']))
        if definition.digest.startswith(("native:", "derived:")):
            return definition.digest
        if self.catalog.reads_signals(definition):
            raise ContractError("unsupported", t("{id} reads external signals, so it runs on charts only", id=ref['id']))
        copy = self.directory / definition.digest
        expected = self._pinned_entry(ref, copy)
        if not copy.exists():
            staging = copy.with_name(copy.name + ".tmp")
            shutil.rmtree(staging, ignore_errors=True)
            if definition.root is None:
                target = staging / expected.path.relative_to(copy)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(definition.path, target)
            else:
                sources = iter_project_py_files(definition.root)
                for source in sources:
                    target = staging / source.relative_to(definition.root)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
            staging.rename(copy)
        elif not expected.path.exists():
            if definition.root is None:
                expected.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = expected.path.with_name(expected.path.name + ".tmp")
                shutil.copyfile(definition.path, tmp)
                tmp.replace(expected.path)
            else:
                sources = iter_project_py_files(definition.root)
                for source in sources:
                    target = copy / source.relative_to(definition.root)
                    if target.exists():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    tmp = target.with_name(target.name + ".tmp")
                    shutil.copyfile(source, tmp)
                    tmp.replace(target)
        return definition.digest

    def definition(self, ref: dict, digest: str) -> tuple[Definition, bool]:
        """The immutable pinned code to run for this alert, and whether the indicator changed since."""
        if is_native_builtin(ref):
            return native_definition(ref), False
        if is_derived_indicator(ref):
            return derived_definition(ref), False
        try:
            current = self.catalog.definition(ref)
        except ContractError:  # the indicator is gone; its copy still runs
            current = None
        changed = current is None or current.digest != digest
        copy = self.directory / digest
        pinned = self._pinned_entry(ref, copy)
        if not pinned.path.exists() and current is not None and current.digest == digest:
            self.pin(ref)
        if pinned.path.exists():
            return pinned, changed
        if current is not None:
            return current, changed
        return pinned, True


class Indicators:
    """Indicator instances on feeds for charts and alerts. Feeds a script reads with
    request.security ("OKX:ETHUSDT" on "60") come from Market through the same hub."""

    def __init__(self, engine: PineEngine, catalog: Catalog, hub: Hub):
        self.engine, self.catalog, self.hub = engine, catalog, hub
        self.links: dict[str, PineLink] = {}
        self.warm_grace = 44.0
        self.warm_max = 8
        self._warm_links: OrderedDict[str, tuple[PineLink, asyncio.TimerHandle]] = OrderedDict()
        self.native = NativeOrderFlowManager()
        self.derivatives = NativeDerivativesManager(hub.market)
        self.derived = NativeDerivedManager(hub.market)
        engine.supply = self.supply
        engine.supply_scoped = self.supply_scoped
        add_evict = getattr(hub, "add_warm_evict_listener", None)
        if callable(add_evict):
            add_evict(self.evict_warm_key)

    def supply(self, symbol: str, timeframe: str, start: int | None) -> Callable[[], None]:
        task = asyncio.ensure_future(self.follow_secondary(symbol, timeframe, start))
        return task.cancel

    def supply_scoped(self, scope: str, symbol: str, timeframe: str,
                      start: int | None, end: int | None) -> Callable[[], None]:
        task = asyncio.ensure_future(self.follow_secondary(symbol, timeframe, start, scope=scope, end=end))
        return task.cancel

    async def follow_secondary(self, symbol: str, timeframe: str, start: int | None, *,
                               scope: str = "", end: int | None = None) -> None:
        """A feed a script reads, from ``start`` (its chart's first bar) on: intrabars of a long window
        go back that far, up to ``INTRABARS``. When ``scope`` / ``end`` are set (historical or replay
        window), reads are bounded and strictly isolated from shared live feeds."""
        need = (scope, symbol, timeframe) if scope else (symbol, timeframe)
        market = self.hub.market
        clean_symbol = symbol.split("\x1f", 1)[0]
        derived = derived_of(clean_symbol)

        def failed(message: str) -> None:
            self.engine.secondary_failed(need, series_unavailable(clean_symbol, timeframe, message))
        parsed_derived = parse_derived_suffix(derived[1]) if derived else None
        points = derived is not None and derived[1] not in PRICE_SUFFIXES
        feed = None
        try:
            try:
                base = derived[0] if derived else clean_symbol
                series_timeframe = market_timeframe(timeframe)
                if parsed_derived is not None:
                    provider, key = parsed_derived
                    if not base:
                        instrument = derived_value_instrument(provider, key).wire_dict()
                    else:
                        venue, code = split_symbol(base)
                        lookup = f"{venue.lower()}:{code}" if venue else code
                        instrument, = await market.records([lookup])
                    derived_tf: str | None = series_timeframe
                    try:
                        catalog_items = (
                            await market.derived_catalog(provider=provider, binding="global")
                            if not base
                            else await market.derived_catalog(
                                instrument_id=instrument["instrumentId"],
                                provider=provider,
                            )
                        )
                    except ContractError:
                        catalog_items = []
                    matched = next(
                        (item for item in catalog_items if item.get("provider") == provider and item.get("key") == key),
                        None,
                    )
                    if matched is not None:
                        periods = matched.get("periods") or []
                        if periods and series_timeframe not in periods:
                            derived_tf = matched.get("defaultTimeframe") or periods[0]
                    feed = PointsFeed(market, instrument, derived[1], series_timeframe, failed,
                                      derived_timeframe=derived_tf, start_ms=start, end_ms=end)
                    await feed.open()
                    await feed.ready.wait()
                else:
                    venue, code = split_symbol(base)
                    lookup = f"{venue.lower()}:{code}" if venue else code
                    instrument, = await market.records([lookup])
                    if derived and derived[1] in PRICE_SUFFIXES and instrument["marketType"] not in ("swap", "future"):
                        raise ContractError("unsupported", t("Market has mark and index prices for futures and perpetual contracts only"))
                    if derived and derived[1] in PRICE_SUFFIXES:
                        from vocabulary.identity import is_sub_minute_timeframe
                        if is_sub_minute_timeframe(series_timeframe):
                            raise ContractError("unsupported", t("Mark and index prices are available on 1m and longer timeframes only"))
                    if points:  # Market's open interest or funding as bars (derived.py); it fails through ``failed``
                        feed = PointsFeed(market, instrument, derived[1], series_timeframe, failed,
                                          start_ms=start, end_ms=end)
                        await feed.open()
                        await feed.ready.wait()  # start with the first points; the completed window replaces them
                    else:  # bars: last price, or the contract's mark or index price
                        basis = PRICE_SUFFIXES[derived[1]] if derived else None
                        feed = await self.hub.acquire(instrument, market.default_series(instrument, series_timeframe,
                                                                                        price_basis=basis),
                                                      start=start, end=end, cap=INTRABARS)
            except ContractError as error:
                failed(error.message)
                return
            except ValueError:  # a timeframe Market has no name for
                failed(t("Market has no period {period}", period=timeframe))
                return
            link = SecondaryLink(self.engine, need, feed)
            try:
                if not points:
                    try:
                        await feed.wait_whole()
                    except ContractError as error:  # Market failed the series before giving any bars
                        if not feed.columns["time"]:
                            failed(error.message)
                            return
                await asyncio.Event().wait()  # until no instance reads it any more
            finally:
                link.close()
        finally:
            if feed is not None:
                await (feed.close() if points else self.hub.release(feed))

    async def attach(self, feed: Feed | ProjectedFeed, ref: dict, params: dict,
                     listener: Callable[[dict], None], definition: Definition | None = None,
                     signals: dict | None = None, *, isolated: bool = False
                     ) -> Instance | NativeInstance | NativeDerivativeInstance | NativeDerivedInstance:
        """``definition``: exact code to run instead of the catalog's current one (an alert's pin)."""
        if is_native_derivative(ref):
            if not await feed.wait_ready():
                problem = (feed.status or {}).get("problem") or {}
                raise ContractError(problem.get("code", "unavailable"),
                                    problem.get("message") or t("That didn't go through"), execution="failed")
            return await self.derivatives.attach(feed, ref, params, listener)
        if is_native_builtin(ref):
            if not await feed.wait_ready():
                problem = (feed.status or {}).get("problem") or {}
                raise ContractError(problem.get("code", "unavailable"),
                                    problem.get("message") or t("That didn't go through"), execution="failed")
            return await self.native.attach(feed, ref, params, listener)
        if is_derived_indicator(ref):
            if not await feed.wait_ready():
                problem = (feed.status or {}).get("problem") or {}
                raise ContractError(problem.get("code", "unavailable"),
                                    problem.get("message") or t("That didn't go through"), execution="failed")
            return await self.derived.attach(feed, ref, params, listener)
        definition = definition or self.catalog.definition(ref)
        warm_link = self._warm_links.pop(feed.key, None)
        if warm_link is not None:
            warm_link[1].cancel()
        link = self.links.get(feed.key)
        if link is None:
            if not await feed.wait_ready():
                problem = (feed.status or {}).get("problem") or {}
                raise ContractError(problem.get("code", "unavailable"),
                                    problem.get("message") or t("That didn't go through"), execution="failed")
            link = self.links.get(feed.key) or PineLink(feed, self.engine)
            self.links[feed.key] = link
        link.users += 1
        try:
            return await self.engine.attach(feed.key, definition, params, listener, signals=signals, isolated=isolated)
        except BaseException:
            link.users -= 1
            if link.users == 0 and self.links.get(feed.key) is link:
                del self.links[feed.key]
                link.close()
            raise

    async def retry(self, feed: Feed | ProjectedFeed, instance: Instance | NativeInstance | NativeDerivativeInstance | NativeDerivedInstance) -> None:
        """Restart one indicator instance on ``feed`` (clears stuck/error state and recomputes)."""
        if isinstance(instance, (NativeInstance, NativeDerivativeInstance, NativeDerivedInstance)):
            instance.restart()
            return
        await self.engine.retry_instance(instance)

    def evict_warm_key(self, key: str) -> None:
        """Drop any warm-cached link and warm engine instances bound to feed ``key``."""
        entry = self._warm_links.pop(key, None)
        if entry is not None:
            link, handle = entry
            handle.cancel()
        else:
            link = self.links.get(key)
        self.engine.evict_warm_for_series(key)
        if link is not None and link.users == 0 and self.links.get(key) is link:
            del self.links[key]
            link.close()

    def evict_warm_instrument(self, instrument_id: str) -> None:
        """Drop warm links & instances for ``instrument_id`` when switching away from that instrument."""
        targets = [
            key for key, (link, _h) in list(self._warm_links.items())
            if link.feed.instrument.get("instrumentId") == instrument_id
        ]
        for key in targets:
            self.evict_warm_key(key)

    def evict_warm_digest(self, digest: str) -> None:
        """Drop warm engine instances whose definition digest matches ``digest``."""
        self.engine.evict_warm_matching(lambda inst: inst.definition.digest == digest)

    def evict_warm_user_indicators(self) -> None:
        """Drop warm engine instances for user indicators whenever source files on disk are reloaded."""
        user_root = self.catalog.user_dir.resolve()

        def _is_user(inst: Instance) -> bool:
            if inst.definition.root is not None:
                return True
            try:
                return inst.definition.path.resolve().is_relative_to(user_root)
            except OSError:
                return False

        self.engine.evict_warm_matching(_is_user)

    def flush_warm(self) -> None:
        """Immediately tear down every warm link and warm engine instance (e.g. workspace/app shutdown)."""
        self.engine.flush_warm()
        for key in list(self._warm_links):
            self.evict_warm_key(key)

    def detach(self, feed: Feed | ProjectedFeed, instance: Instance | NativeInstance | NativeDerivativeInstance | NativeDerivedInstance,
               listener: Callable[[dict], None], *, keep_warm: bool = False) -> None:
        if isinstance(instance, NativeDerivativeInstance):
            self.derivatives.detach(instance, listener)
            return
        if isinstance(instance, NativeInstance):
            self.native.detach(instance, listener)
            return
        if isinstance(instance, NativeDerivedInstance):
            self.derived.detach(instance, listener)
            return
        self.engine.detach(instance, listener, keep_warm=keep_warm)
        link = self.links[feed.key]
        link.users -= 1
        if link.users == 0:
            raw = feed.raw
            eligible = (
                keep_warm
                and self.warm_grace > 0
                and self.warm_max > 0
                and "@" not in feed.key
                and not is_feed_historical(raw)
                and not getattr(raw, "replay", False)
            )
            if eligible:
                prev = self._warm_links.pop(feed.key, None)
                if prev is not None:
                    prev[1].cancel()
                handle = asyncio.get_running_loop().call_later(self.warm_grace, self.evict_warm_key, feed.key)
                self._warm_links[feed.key] = (link, handle)
                while len(self._warm_links) > self.warm_max:
                    old_key, (_old_link, old_handle) = self._warm_links.popitem(last=False)
                    old_handle.cancel()
                    self.evict_warm_key(old_key)
                return
            prev = self._warm_links.pop(feed.key, None)
            if prev is not None:
                prev[1].cancel()
            del self.links[feed.key]
            link.close()
