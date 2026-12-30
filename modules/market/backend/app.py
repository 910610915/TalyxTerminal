"""The Market application: one owner of identities, storage, sources and serving."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import uuid
from pathlib import Path
from typing import Any

from talyx_sdk.i18n import t
from talyx_sdk.network import (
    NetworkConfigurationError,
    NetworkRouteChanged,
    ProxyPolicy,
    await_network_route,
    proxy_fingerprint,
    retire_network_connections,
    validate_proxy_policy,
)

from vocabulary.instruments import MarketInstrument

from . import calendars
from .actions import Actions
from .admin import SourceAdmin
from .board_data import BoardService
from .common import MarketError
from .data import Data
from .display import place_name
from .exports import Exports
from .fundamentals import Fundamentals
from .handoff import Handoff
from .identity import IdentityStore
from .imports import WriteData
from .instruments import Instruments
from .intel import IntelService
from .jobs import Jobs
from .live import Sessions
from .merged_store import MergedStore
from .microstructure import Microstructure
from .network import Egress
from .panel import Panel
from .public_actions import PublicActions
from .quotes import Quotes
from .research import Research
from .routing import Registry, in_worker
from .screener import Screener
from .screens import Screens
from .store import DocumentStore, SeriesStore
from .terms import Terms
from .watchlists import Watchlists
from .workspace_store import WorkspaceStore

logger = logging.getLogger(__name__)
_STARTUP_AUTO_LAUNCH_RAN = False


class Market:
    def __init__(self, ctx, root: Path, *, egress: Egress | None = None, sources=None, user_dir: Path | None = None):
        self.ctx, self.root = ctx, root
        self.user_dir = Path(user_dir) if user_dir is not None else (root / "user")
        root.mkdir(parents=True, exist_ok=True)
        calendars.set_cache_dir(root / "calendar-cache")
        self.egress = egress or Egress()
        from .intelligence import Intelligence
        from .fuyao_live import Live
        self.intelligence = Intelligence(root, self.egress, fuyao=Live(self) if ctx is not None else None)
        self.identity = IdentityStore(root / "identity.sqlite")
        self.workspace_store = WorkspaceStore(root / "workspace.sqlite")
        self.store = SeriesStore(root)
        self.identity.seed_builtin_precious_metals(store=self.store)
        self.identity.migrate_tw_listings(store=self.store)
        self.identity.repair_mt5_crypto_calendars()
        self.actions = Actions(DocumentStore(root, "actions"), self.store)
        self.registry = Registry(root)
        self.data = Data(self)
        self.instruments = Instruments(self)
        self.handoff = Handoff(self)
        self.sessions = Sessions(self)
        self.quotes = Quotes(self)
        self.research = Research(self)
        self.jobs = Jobs(self)
        self.watchlists = Watchlists(self, self.workspace_store)
        self.screens = Screens(self, self.workspace_store, user_dir=self.user_dir)
        self.workspace_watch = None
        self.exports = Exports(self)
        self.admin = SourceAdmin(self)
        self.terms = Terms(self)
        self.write_data = WriteData(self)
        self.microstructure = Microstructure(self)
        self.merged = MergedStore(self)
        self.store.on_commit = self.merged.on_series_commit
        self.store.on_delete = self.merged.on_series_delete
        self.actions.on_commit = self.merged.on_actions_commit
        self.research.on_financials_commit = self.merged.on_financials_commit
        self.research.on_shares_commit = self.merged.on_shares_commit
        self.screener = Screener(self)
        self.intel = IntelService(self)
        self.board = BoardService(self)
        self.fundamentals = Fundamentals(root, self.board)
        from .monitor import Monitor
        self.monitor = Monitor(self)
        self.panel = Panel(self)
        self.public = PublicActions(self)
        self._tasks: set[asyncio.Task] = set()
        self._load_catalogs: bool = False
        self._extension_init_gen: dict[str, int] = {}
        self._secrets: dict[str, str] = {}
        self._source_proxy_passwords: dict[str, str] = {}
        self._auto_update_override: bool | None = None
        self._startup_launch: dict[str, Any] = {"failure": None, "acked": set(), "notified": False}
        for source in sources if sources is not None else _official(self):
            self.registry.add(source)
        for source_id in self.registry.entries:
            self._apply_source_network(source_id)

    # ── lifecycle ───────────────────────────────────────────────────────────

    async def folder(self, text: str | None, workspace_id: str | None) -> Path:
        path = Path(text or ".")
        if path.is_absolute():
            return path.resolve()
        if path.anchor or not workspace_id:
            raise MarketError("invalid_input", t("Give an absolute path or a path relative to a bound workspace"))
        base = Path(await self.ctx.platform.workspace_folder(workspace_id)).resolve()
        target = (base / path).resolve()
        if not target.is_relative_to(base):
            raise MarketError("invalid_input", t("Relative path {text} leaves the workspace folder", text=text))
        return target

    async def start(self, *, load_catalogs: bool = True) -> None:
        from .sources._archive_io import cleanup_source_tmp_dirs
        from .sources.extension import ExtensionSource

        await in_worker(self.store.cleanup_orphans)
        await in_worker(cleanup_source_tmp_dirs, self.root)
        official_ids: list[str] = []
        ext_ids: list[str] = []
        secret_tasks: list = []

        async def _load_source_secret(sid: str, entry) -> None:
            await entry.source.load_secrets(sid)
            self.registry.restore_rejected(sid)

        async def _load_proxy_password(sid: str) -> None:
            pwd = await self.secret_get(f"source:{sid}:proxyPassword")
            if pwd:
                self._source_proxy_passwords[sid] = pwd

        for source_id, entry in list(self.registry.entries.items()):
            if isinstance(entry.source, ExtensionSource):
                ext_ids.append(source_id)
            else:
                if entry.source.secret_settings:
                    secret_tasks.append(_load_source_secret(source_id, entry))
                else:
                    self.registry.restore_rejected(source_id)
                official_ids.append(source_id)
            if not entry.descriptor.get("localGateway") and isinstance(
                self.registry.saved.get(source_id, {}).get("network"), dict
            ):
                secret_tasks.append(_load_proxy_password(source_id))
        if secret_tasks:
            await asyncio.gather(*secret_tasks)
        for source_id in list(self.registry.entries):
            self._apply_source_network(source_id)
        await asyncio.gather(
            *(self.registry.refresh(sid) for sid in official_ids),
            *(self._init_extension_source(sid, load_catalogs=False) for sid in ext_ids),
        )
        if load_catalogs:
            await in_worker(self.identity.seed_builtin_benchmarks)
            self._load_catalogs = True
            self.instruments.start_loading()
            self.track_task(asyncio.ensure_future(self._after_loading()))
        else:
            self._load_catalogs = False
        self.track_task(asyncio.ensure_future(self._housekeeping()))
        self.track_task(asyncio.ensure_future(self._auto_update_loop()))
        self.track_task(asyncio.create_task(self._watch_routes()))
        self.watchlists.check_migration_pending()
        await self.microstructure.resume_recordings()
        self.monitor.start()
        self.track_task(asyncio.ensure_future(self.run_startup_auto_launch()))

    def pending_startup_launch_failure(self) -> dict[str, Any] | None:
        """Return the unacknowledged startup auto-launch failure for this boot, if any."""
        failure = self._startup_launch["failure"]
        if failure is None or failure.get("id") in self._startup_launch["acked"]:
            return None
        return dict(failure)

    def acknowledge_startup_launch_failure(self, failure_id: str | None = None) -> bool:
        """Mark the startup launch failure notification as acknowledged so it won't repeat this boot."""
        failure = self._startup_launch["failure"]
        if failure is None:
            return False
        fid = str(failure.get("id") or "")
        if failure_id is not None and str(failure_id) != fid:
            return False
        if fid:
            self._startup_launch["acked"].add(fid)
        return True

    def _should_run_startup_auto_launch(self) -> bool:
        if _STARTUP_AUTO_LAUNCH_RAN:
            return False
        if self.ctx is None:
            return False
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return False
        opt_out = str(os.environ.get("TALYX_NO_AUTO_LAUNCH") or "").strip().lower()
        if opt_out in ("1", "true", "yes", "on"):
            return False
        headless = str(os.environ.get("TALYX_HEADLESS") or "").strip().lower()
        if headless in ("1", "true", "yes", "on"):
            return False
        return True

    async def _notify_startup_launch_failure(
        self, failure: dict[str, Any], *, workspace_id: str | None = None
    ) -> bool:
        if self.ctx is None:
            return False
        from talyx_sdk.errors import ContractError

        ws_id: str | None = str(workspace_id) if workspace_id else None
        platform = getattr(self.ctx, "platform", None)
        open_ws_fn = getattr(platform, "open_workspaces", None) if platform is not None else None
        if ws_id is None and callable(open_ws_fn):
            try:
                workspaces = await open_ws_fn()
            except (ContractError, OSError, RuntimeError):
                workspaces = []
            if not workspaces:
                # Defer until the first workspace opens so Host banners & navigation target a live workspace.
                return False
            ws_id = str(workspaces[0])
        payload: dict[str, Any] = {
            "title": t("Could not start {source}", source=failure["sourceName"]),
            "message": failure["message"],
        }
        if ws_id is not None:
            payload["navigation"] = {
                "workspaceId": ws_id,
                "panel": "market.main",
                "state": {"objectId": failure["openTarget"]},
            }
        call_fn = getattr(self.ctx, "call", None)
        if not callable(call_fn):
            return False
        try:
            if ws_id is not None:
                await call_fn("platform.notifications.toast", payload, workspace=ws_id)
            else:
                await call_fn("platform.notifications.toast", payload)
            self._startup_launch["notified"] = True
            return True
        except (ContractError, OSError, RuntimeError) as exc:
            logger.debug("Failed to dispatch startup launch failure toast: %s", exc)
            return False

    async def notify_pending_startup_launch_failure(self, workspace_id: str) -> bool:
        """Dispatch a deferred startup auto-launch failure notification once the first workspace opens."""
        failure = self.pending_startup_launch_failure()
        if failure is None or self._startup_launch["notified"]:
            return False
        return await self._notify_startup_launch_failure(failure, workspace_id=workspace_id)

    async def run_startup_auto_launch(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Auto-launch enabled local-program sources that have ``autoLaunchOnStartup=True`` once per Host boot."""
        global _STARTUP_AUTO_LAUNCH_RAN
        if not force and not self._should_run_startup_auto_launch():
            return []
        if not force:
            _STARTUP_AUTO_LAUNCH_RAN = True
        results: list[dict[str, Any]] = []
        for source_id, entry in sorted(self.registry.entries.items()):
            if not entry.descriptor.get("localGateway"):
                continue
            setting_names = {item.get("name") for item in (entry.descriptor.get("settings") or ())}
            if "autoLaunchOnStartup" not in setting_names:
                continue
            if not self.registry.enabled(source_id):
                continue
            if not bool(entry.source.settings.get("autoLaunchOnStartup")):
                continue
            try:
                res = await self.launch_source(source_id)
                results.append(res)
            except (MarketError, OSError) as exc:
                failure = {
                    "id": f"startup-launch:{source_id}:{uuid.uuid4().hex[:8]}",
                    "source": source_id,
                    "sourceName": entry.descriptor.get("name") or source_id,
                    "code": exc.code if isinstance(exc, MarketError) else "launch_failed",
                    "message": exc.message if isinstance(exc, MarketError) else str(exc),
                    "openTarget": f"source:{source_id}",
                }
                self._startup_launch["failure"] = failure
                self._startup_launch["notified"] = False
                logger.warning("Auto-launch of %s failed on startup: %s", source_id, failure["message"])
                await self._notify_startup_launch_failure(failure)
                results.append({"source": source_id, "launched": False, "alreadyRunning": False, "error": failure})
        return results

    async def auto_update_enabled(self) -> bool:
        """True when background auto-updating of stored series is enabled (Market setting ``autoUpdate``)."""
        if self._auto_update_override is not None:
            return self._auto_update_override
        if self.ctx is None:
            return True
        from talyx_sdk.errors import ContractError

        try:
            platform = getattr(self.ctx, "platform", None)
            if platform is not None and hasattr(platform, "setting"):
                value = await platform.setting("autoUpdate", workspace="global")
                return bool(value)
            if hasattr(self.ctx, "call"):
                read = await self.ctx.call(
                    "platform.settings.read",
                    {"module": "market", "workspaceId": "global", "keys": ["autoUpdate"]},
                )
                entry = (read.get("values") or {}).get("autoUpdate")
                if isinstance(entry, dict) and "value" in entry:
                    return bool(entry["value"])
                if entry is not None:
                    return bool(entry)
        except (AttributeError, KeyError, RuntimeError, OSError, ContractError) as exc:
            logger.debug("Failed to read autoUpdate setting: %s", exc)
        return True

    async def auto_update_once(self) -> int:
        """Fill recent tails for locally stored free series when ``autoUpdate`` is enabled:
        locally stored ``>= 1m`` bar timeframes + equity corporate actions (splits/dividends) +
        crypto funding_rate & open_interest. Strictly excludes sub-minute (``< 1m``) bars,
        financials, dragon_tiger, trades, quotes, order_book, imports, delisted symbols,
        disabled sources, and usage-billed sources."""
        if not await self.auto_update_enabled():
            return 0
        from vocabulary.identity import timeframe_nanoseconds
        from vocabulary.instruments import MarketInstrument, market_data_series, ohlcv_series

        from .common import DAY_NS, NS, now_ns

        now = now_ns()
        updated = 0
        updated_keys = []
        actions_refreshed: set[tuple[str, str]] = set()
        keys = await in_worker(self.store.keys)
        for key in keys:
            if key.import_id is not None:
                continue
            if key.capability not in ("ohlcv", "funding_rate", "open_interest"):
                continue
            if key.capability == "ohlcv":
                step_ns = timeframe_nanoseconds(key.timeframe or "1d")
                if step_ns is not None and step_ns < 60 * NS:
                    continue
            pointer = await in_worker(self.store.pointer, key)
            if not pointer or pointer.get("last") is None:
                continue
            source_id = pointer.get("source")
            entry = self.registry.entries.get(source_id) if source_id else None
            if (
                entry is None
                or not self.registry.usable(entry)
                or self.registry.role(source_id) == "disabled"
                or self.registry.is_usage_billed(entry)
            ):
                continue
            record = await in_worker(self.identity.record, key.instrument_id)
            if record is None or record.get("active") is False or record.get("delistedAt"):
                continue
            last_ns = int(pointer["last"])
            # Only fill recent tails (<= 30 days behind) in background auto-update.
            if now - last_ns > 30 * DAY_NS:
                continue
            model = MarketInstrument.from_wire(record)
            if key.capability == "ohlcv":
                series = ohlcv_series(
                    model,
                    key.timeframe or "1d",
                    price_basis=key.price_basis,
                    session_scope=key.session_scope,
                    adjustment="raw",
                )
            else:
                series = market_data_series(model, key.capability, timeframe=key.timeframe)
            plan = await in_worker(self.data.plan, record, series, last_ns, environment=key.environment)
            if plan.source_id is None:
                continue
            plan_entry = self.registry.entries.get(plan.source_id)
            if plan_entry is not None and self.registry.is_usage_billed(plan_entry):
                continue
            gaps = await in_worker(self.data.missing, plan, last_ns, now)
            if not gaps:
                continue
            try:
                await self.data.fill(plan, last_ns, now, limit=10)
                updated += 1
                updated_keys.append(key)
                if (
                    key.capability == "ohlcv"
                    and record.get("identityVersion") == 2
                    and record.get("adjustmentEligible")
                    and (key.instrument_id, key.environment) not in actions_refreshed
                ):
                    actions_refreshed.add((key.instrument_id, key.environment))
                    try:
                        await self.data.fill_actions(plan, last_ns, now, None, key.environment)
                    except MarketError:
                        pass
            except MarketError:
                continue

        if updated_keys:
            notified: set[int] = set()
            for target in (getattr(self, "live", None), getattr(self, "sessions", None)):
                if target is None or id(target) in notified:
                    continue
                notify = getattr(target, "notify_history_updated", None)
                if callable(notify):
                    notified.add(id(target))
                    res = notify(updated_keys)
                    if asyncio.iscoroutine(res):
                        await res
        return updated

    async def _auto_update_loop(self) -> None:
        while True:
            await asyncio.sleep(300)
            try:
                await self.auto_update_once()
            except asyncio.CancelledError:
                raise
            except (MarketError, OSError, RuntimeError) as exc:
                logger.warning("Background auto-update failed: %s", exc)

    async def _watch_routes(self) -> None:
        while True:
            fingerprint = await in_worker(proxy_fingerprint)
            try:
                await await_network_route(asyncio.Event().wait, fingerprint)
            except NetworkRouteChanged:
                await self.route_changed()

    def source_network_view(self, source_id: str) -> dict:
        saved = self.registry.saved.get(source_id, {}).get("network")
        cfg = saved if isinstance(saved, dict) else {}
        mode = cfg.get("mode") if cfg.get("mode") in ("global", "direct", "custom") else "global"
        protocol = cfg.get("protocol") if cfg.get("protocol") in ("http", "socks5") else "http"
        host = str(cfg.get("host") or "127.0.0.1")
        raw_port = cfg.get("port")
        port = raw_port if isinstance(raw_port, int) and 1 <= raw_port <= 65535 else 7890
        username = str(cfg.get("username") or "")
        return {
            "mode": mode,
            "protocol": protocol,
            "host": host,
            "port": port,
            "username": username,
            "passwordConfigured": bool(self._source_proxy_passwords.get(source_id)),
        }

    def _apply_source_network(self, source_id: str) -> None:
        cfg = self.source_network_view(source_id)
        mode = cfg["mode"]
        if mode == "global":
            self.egress.set_source_policy(source_id, None)
            return
        policy = ProxyPolicy(
            mode=mode,
            protocol=cfg["protocol"],
            host=cfg["host"],
            port=cfg["port"],
            username=cfg["username"],
            password=self._source_proxy_passwords.get(source_id),
        )
        try:
            self.egress.set_source_policy(source_id, policy)
        except NetworkConfigurationError as exc:
            logger.warning("Invalid network route saved for source %s: %s", source_id, exc)

    async def configure_source_network(self, source_id: str, values: dict) -> dict:
        entry = self.registry.entry(source_id)
        if entry.descriptor.get("localGateway"):
            raise MarketError("invalid_input", t("{source} connects to a local program and does not use a network proxy", source=self.source_ref(source_id)["name"]))
        current = self.source_network_view(source_id)
        mode = str(values.get("mode") or current["mode"]).strip().lower()
        if mode not in ("global", "direct", "custom"):
            raise MarketError("invalid_input", t("Network route mode must be global, direct, or custom"))
        protocol = str(values.get("protocol") or current["protocol"]).strip().lower()
        host = str(values.get("host") if values.get("host") is not None else current["host"]).strip()
        raw_port = values.get("port") if values.get("port") is not None else current["port"]
        if isinstance(raw_port, bool):
            raise MarketError("invalid_input", t("Port must be an integer between 1 and 65535"))
        try:
            port = int(raw_port)
        except (TypeError, ValueError) as exc:
            raise MarketError("invalid_input", t("Port must be an integer between 1 and 65535")) from exc
        if not (1 <= port <= 65535):
            raise MarketError("invalid_input", t("Port must be an integer between 1 and 65535"))
        username = str(values.get("username") if values.get("username") is not None else current["username"]).strip()
        clear_password = bool(values.get("clearPassword", False))
        if clear_password:
            next_password: str | None = None
        elif "password" in values:
            raw_pwd = values["password"]
            next_password = str(raw_pwd) if raw_pwd not in (None, "") else None
        else:
            next_password = self._source_proxy_passwords.get(source_id)

        if mode == "custom":
            try:
                validated = validate_proxy_policy(ProxyPolicy(
                    mode="custom",
                    protocol=protocol,
                    host=host,
                    port=port,
                    username=username,
                    password=next_password,
                ))
            except NetworkConfigurationError as exc:
                raise MarketError("invalid_input", str(exc)) from exc
            protocol, host, port, username = validated.protocol, validated.host, validated.port or port, validated.username

        if clear_password or ("password" in values):
            await self.secrets_set(f"source:{source_id}:proxyPassword", next_password)
            if next_password:
                self._source_proxy_passwords[source_id] = next_password
            else:
                self._source_proxy_passwords.pop(source_id, None)

        stored = {
            "mode": mode,
            "protocol": protocol,
            "host": host,
            "port": port,
            "username": username,
        }
        self.registry.preferences.write(source_id, "network", stored.keys(), stored)
        self._apply_source_network(source_id)
        await self.egress.reset_source(source_id)
        await entry.source.reset_network(source_id)
        retire_network_connections()
        if entry.failed is not None:
            entry.failed = None
        self.admin.last_tests.pop(source_id, None)
        self.data.clear_api_refusals(source_id=source_id)
        self.sessions.retry_region_refusals(source_id)
        self.quotes.retry_region_refusals(source_id)
        return self.source_network_view(source_id)

    async def route_changed(self) -> None:
        retire_network_connections()
        await self.egress.reset_global()
        await in_worker(self.store.clear_region_refusals)
        self.data.clear_api_refusals()
        for source_id, entry in self.registry.entries.items():
            if not entry.descriptor.get("localGateway") and self.source_network_view(source_id)["mode"] == "global":
                await entry.source.reset_network(source_id)
            if entry.failed and entry.failed.get("status") in (403, 451):
                entry.failed = None
            tested = self.admin.last_tests.get(source_id)
            if tested and tested["tests"][0]["httpStatus"] in (403, 451):
                del self.admin.last_tests[source_id]
        self.sessions.retry_region_refusals()
        self.quotes.retry_region_refusals()

    async def _after_loading(self) -> None:
        loads = [task for task in self.instruments._loads.values() if not task.done()]
        await asyncio.gather(*loads, return_exceptions=True)
        await self.load_code_history()

    async def _housekeeping(self) -> None:
        while True:
            await self.handoff.sweep()
            await in_worker(self.intel.store.purge_expired)
            await asyncio.sleep(3600)

    async def load_code_history(self, *, force: bool = False) -> int:
        """Apply the renames sources know (Alpaca's name changes) to the listings' code periods, newest
        first; at most once a day per source unless forced (a key was just configured). Returns how many
        renames were applied."""
        from .common import now_ns
        states = {(c["venue"], c["family"]): c for c in await in_worker(self.identity.catalogs)}
        applied = 0
        for source_id, entry in list(self.registry.entries.items()):
            if not hasattr(entry.source, "code_history") or not self.registry.usable(entry):
                continue
            state = states.get((source_id, "code_history"))
            if not force and state and state["state"] == "ready" and state["loadedAt"] and \
                    now_ns() - state["loadedAt"] < 86_400 * 10**9:
                continue
            try:
                changes = await self.registry.call(source_id, "code_history")
            except MarketError as exc:
                await in_worker(self.identity.catalog_state, source_id, "code_history", "failed", exc.problem())
                continue
            for change in sorted(changes, key=lambda item: -int(item["at"])):
                result = await in_worker(self.identity.apply_rename, change["market"], change["old"],
                                         change["new"], int(change["at"]), source_id)
                if result["state"] == "applied":
                    applied += 1
                    if result.get("merged"):
                        await self.merge_listings(result["instrumentId"], result["merged"])
                    self.instrument_changed(result["instrumentId"])
            await in_worker(self.identity.catalog_state, source_id, "code_history", "ready")
        return applied

    async def close(self) -> None:
        self.monitor.push.close()
        if self.intelligence.fuyao is not None:
            self.intelligence.fuyao.close()
        if self.workspace_watch is not None:
            changes, watcher = self.workspace_watch
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)  # failures are reported by its done callback
            await changes.close()
            self.workspace_watch = None
        await self.jobs.close()
        await self.screener.close()
        await self.microstructure.close()
        await self.watchlists.close()
        await self.sessions.close()
        await self.quotes.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        closed = set()
        for entry in self.registry.entries.values():
            if id(entry.source) not in closed:
                closed.add(id(entry.source))
                await entry.source.close()
        await self.egress.close()
        try:
            await in_worker(self.merged.sync)
        except OSError as exc:
            logger.warning("Failed to flush merged store on close: %s", exc)
        self.intel.close()
        self.workspace_store.close()
        self.identity.close()

    def track_task(self, task: asyncio.Task) -> asyncio.Task:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _init_extension_source(
        self,
        source_id: str,
        *,
        load_catalogs: bool | None = None,
        gen: int | None = None,
    ) -> None:
        """Restore key_configured/settings and refresh coverage for one third-party source, isolated per source."""
        entry = self.registry.entries.get(source_id)
        if entry is None:
            return
        expected = entry.source

        def _current():
            cur = self.registry.entries.get(source_id)
            if cur is None or cur.source is not expected:
                return None
            if gen is not None and self._extension_init_gen.get(source_id) != gen:
                return None
            return cur

        try:
            await entry.source.load_secrets(source_id)
        except MarketError as exc:
            logger.warning("Failed to configure extension source %s: %s", source_id, exc)
            current = _current()
            if current is None:
                return
            current.coverage = None
            current.problem = exc.problem()
            if exc.code == "unauthorized" and (
                current.descriptor.get("credentials") == "required"
                or getattr(current.source, "key_configured", False)
            ):
                self.registry.set_rejected(source_id, "unauthorized", exc.problem())
            return
        except (TimeoutError, OSError, RuntimeError) as exc:
            logger.warning("Failed to configure extension source %s: %s", source_id, exc)
            current = _current()
            if current is None:
                return
            current.coverage = None
            current.problem = MarketError(
                "source_unavailable",
                str(exc) or "Extension source failed during configure",
                source_id=source_id,
            ).problem()
            return
        current = _current()
        if current is None:
            return
        current.rejected = None
        current.problem = None
        current.failed = None
        self.registry.restore_rejected(source_id)
        try:
            await self.registry.refresh(source_id)
        except (TimeoutError, OSError, RuntimeError) as exc:
            logger.warning("Failed to refresh extension source %s: %s", source_id, exc)
            current = _current()
            if current is None:
                return
            current.coverage = None
            current.problem = MarketError(
                "source_unavailable",
                str(exc) or "Extension source failed during describe",
                source_id=source_id,
            ).problem()
            return
        current = _current()
        if current is None:
            return
        should_load = self._load_catalogs if load_catalogs is None else load_catalogs
        if should_load and current.source.supports("catalog") and self.registry.usable(current):
            self.instruments.start_loading()

    def _schedule_extension_init(self, source_id: str) -> asyncio.Task:
        gen = self._extension_init_gen.get(source_id, 0) + 1
        self._extension_init_gen[source_id] = gen
        return self.track_task(
            asyncio.ensure_future(self._init_extension_source(source_id, load_catalogs=None, gen=gen))
        )

    def extensions_changed(self, items: list[dict]) -> list[asyncio.Task]:
        """Third-party data sources come and go with their modules: ``items`` are the enabled modules'
        implementations, ``{moduleId, id, descriptor}``."""
        from .sources.extension import ExtensionSource

        live = set()
        tasks: list[asyncio.Task] = []
        for item in items:
            if item["moduleId"] == "market":
                continue
            descriptor = item.get("descriptor") or {}
            for source_id in descriptor.get("sourceIds") or ():
                live.add(source_id)
                existing = self.registry.entries.get(source_id)
                needs_add = existing is None or (
                    isinstance(existing.source, ExtensionSource)
                    and (
                        existing.source.module_id != item["moduleId"]
                        or existing.source.implementation != item["id"]
                        or existing.descriptor != descriptor
                    )
                )
                if needs_add:
                    source = ExtensionSource(self, item)
                    self.registry.add(source, source_ids=[source_id])
                    self._apply_source_network(source_id)
                    tasks.append(self._schedule_extension_init(source_id))
                elif isinstance(existing.source, ExtensionSource):
                    tasks.append(self._schedule_extension_init(source_id))
        for source_id, entry in list(self.registry.entries.items()):
            if isinstance(entry.source, ExtensionSource) and source_id not in live:
                self._extension_init_gen.pop(source_id, None)
                del self.registry.entries[source_id]
                if self.sessions is not None:
                    self.sessions.fail_source(
                        source_id,
                        "source_unavailable",
                        t("Data source {source} is no longer available", source=source_id),
                    )
        return tasks

    async def after_catalog(self, source_id: str, venue: str, family: str) -> None:
        """A source may check its fresh directory for listings that are one (A-share code changes)."""
        hook = getattr(self.registry.entry(source_id).source, "after_catalog", None)
        if hook is not None:
            await hook(source_id, venue, family)

    async def merge_listings(self, survivor_id: str, merged_id: str, *, market: str | None = None,
                             periods: list[tuple[str, int, int | None]] | None = None) -> None:
        """``merged_id`` is the same listing as ``survivor_id``: its data moves over (one copy of each kind
        stays: the current source's, else the longer), its codes and keys follow, and the old id redirects."""
        if self.identity.survivor(merged_id) == survivor_id:
            return
        await in_worker(self._move_data, survivor_id, merged_id)
        await in_worker(self.identity.merge, survivor_id, merged_id)
        if periods:
            await in_worker(self.identity.set_code_periods, survivor_id, market, periods)
        self.instrument_changed(survivor_id)

    def _move_data(self, survivor_id: str, merged_id: str) -> None:
        record = self.identity.record(survivor_id)
        for key in self.store.keys(merged_id, environment=None):
            target = dataclasses.replace(key, instrument_id=survivor_id)
            theirs, mine = self.store.pointer(key), self.store.pointer(target)
            if mine is None or self._better(record, key, theirs, mine):
                self.store.move(key, target)
            else:
                self.store.delete(key)
        merged_actions, own_actions = self.actions.documents.read(merged_id), self.actions.documents.read(survivor_id)
        if merged_actions is not None:
            if own_actions is None or len(merged_actions["rows"]) > len(own_actions["rows"]):
                self.actions.documents.write(survivor_id, merged_actions)
            self.actions.documents.delete(merged_id)
            if self.actions.on_commit is not None:
                self.actions.on_commit(survivor_id)
                self.actions.on_commit(merged_id)
        from .research import MULTI_SOURCE_KINDS, doc_key, parse_doc_key

        for kind, documents in self.research.documents.items():
            if kind in MULTI_SOURCE_KINDS:
                moved_any = False
                for raw_key in list(documents.ids()):
                    inst_part, src_part = parse_doc_key(raw_key)
                    if inst_part != merged_id:
                        continue
                    theirs = documents.read_uncached(raw_key)
                    if theirs is None:
                        continue
                    target_key = doc_key(survivor_id, src_part) if src_part else survivor_id
                    mine = documents.read_uncached(target_key)
                    if mine is None or len(theirs.get("rows", [])) > len(mine.get("rows", [])):
                        documents.write(
                            target_key,
                            theirs if mine is None else {**theirs, "revision": max(theirs["revision"], mine["revision"] + 1)},
                        )
                        if kind == "financials":
                            theirs_raw = self.research.financials_raw.read_uncached(raw_key)
                            if theirs_raw is not None:
                                self.research.financials_raw.write(target_key, theirs_raw)
                            else:
                                self.research.financials_raw.delete(target_key)
                    documents.delete(raw_key)
                    if kind == "financials":
                        self.research.financials_raw.delete(raw_key)
                    moved_any = True
                if moved_any:
                    if kind == "financials" and self.research.on_financials_commit is not None:
                        self.research.on_financials_commit(survivor_id)
                    elif kind == "shares" and self.research.on_shares_commit is not None:
                        self.research.on_shares_commit(survivor_id)
                continue
            theirs = documents.read(merged_id)
            if theirs is None:
                continue
            mine = documents.read(survivor_id)
            if mine is None or len(theirs.get("rows", [])) > len(mine.get("rows", [])):
                # The survivor's revision only moves on, so a reader that froze its document sees the change.
                documents.write(survivor_id, theirs if mine is None else {**theirs, "revision": max(theirs["revision"], mine["revision"] + 1)})
            documents.delete(merged_id)

    def _better(self, record: dict | None, key, theirs: dict, mine: dict) -> bool:
        """True when the merged listing's copy of a series should be the one kept."""
        preferred = None
        if record is not None and key.capability == "ohlcv":
            ranked = self.registry.rank(record, "bars", key.timeframe)
            preferred = ranked[0][0] if ranked else None
        def score(pointer):
            first, last = pointer.get("first"), pointer.get("last")
            span = (int(last) - int(first)) if first is not None and last is not None else 0
            return (pointer.get("source") == preferred, span, pointer.get("rows") or 0)
        return score(theirs) > score(mine)

    # ── secrets (Market's own platform secrets for official sources) ────────

    async def secret_get(self, key: str) -> str | None:
        if self.ctx is None:
            return self._secrets.get(key)
        return await self.ctx.platform.secret(key)

    async def secrets_set(self, key: str, value: str | None) -> None:
        normalized = None if value is None or (isinstance(value, str) and not value.strip()) else value
        if self.ctx is None:
            if normalized is None:
                self._secrets.pop(key, None)
            else:
                self._secrets[key] = normalized
            return
        await self.ctx.platform.set_secret(key, normalized)

    async def secret_configured(self, key: str) -> bool:
        if self.ctx is None:
            return key in self._secrets
        return await self.ctx.platform.secret_configured(key)

    # ── identity helpers ────────────────────────────────────────────────────

    def instrument_record(self, value: dict) -> dict:
        """The current local record of an instrument handed in by a caller."""
        record = self.identity.record(value["instrumentId"])
        if record is not None:
            return record
        if set(value) == {"instrumentId"}:
            raise MarketError("not_found", t("Unknown instrument ID {instrumentId}", instrumentId=value['instrumentId']))
        outcome = self.instruments.accept_record(value)
        if outcome["kind"] == "missing":
            raise MarketError("not_found", t("Market does not know {symbol} ({instrumentId})", symbol=value['symbol'], instrumentId=value['instrumentId']),
                              details={"candidates": outcome["candidates"]})
        return self.identity.record(outcome["id"])

    def instrument(self, value: dict) -> MarketInstrument:
        return MarketInstrument.from_wire(self.instrument_record(value))

    def has_local(self, instrument_id: str, environment: str = "production") -> bool:
        return bool(self.store.keys(instrument_id, environment=environment))

    def extra_series(self, record: dict) -> list[dict]:
        found = []
        for key in self.store.keys(record["instrumentId"]):
            if key.import_id:
                from vocabulary.instruments import MarketSeries
                series = MarketSeries(instrumentId=record["instrumentId"], capability=key.capability,
                                      timeframe=key.timeframe, priceBasis=key.price_basis,
                                      sessionScope=key.session_scope,
                                      adjustment="raw" if record["adjustmentEligible"] else "not_applicable",
                                      importId=key.import_id)
                found.append({"series": series.to_dict(), "label": t("Imported {import_id}", import_id=key.import_id)})
        return found

    def instrument_changed(self, instrument_id: str) -> None:
        pass

    def next_revision(self, instrument_id: str) -> int:
        values = [self.actions.read(instrument_id)["revision"]]
        for key in self.store.keys(instrument_id, environment=None):
            pointer = self.store.pointer(key)
            if pointer:
                values.append(pointer["revision"])
        return max(values) + 1

    async def launch_source(self, source_id: str, *, terminal_path: str | None = None) -> dict:
        """Launch a local program for a source that declares one (detached from TALYX's Job object)."""
        from talyx_sdk.jobs import spawn_detached

        entry = self.registry.entry(source_id)
        if not entry.descriptor.get("localGateway"):
            raise MarketError("unsupported", t("{source} is not a local program source", source=source_id),
                              source_id=source_id)
        launcher = getattr(entry.source, "launch_plan", None)
        if launcher is None:
            raise MarketError("unsupported", t("{source} does not support launching its local program", source=source_id),
                              source_id=source_id)
        plan = await launcher(source_id, terminal_path=terminal_path)
        probe_fn = getattr(entry.source, "probe", None)
        if plan.get("alreadyRunning"):
            if probe_fn is not None:
                try:
                    await probe_fn(source_id)
                except MarketError:
                    pass
            return {
                "source": source_id,
                "launched": False,
                "alreadyRunning": True,
                "pid": plan.get("pid"),
                "message": plan.get("message") or t("{source} is already running", source=entry.descriptor["name"]),
            }
        argv = plan.get("argv")
        if not argv:
            raise MarketError("not_found", plan.get("message") or t("Program executable for {source} was not found", source=source_id),
                              source_id=source_id)
        proc = await in_worker(spawn_detached, argv, cwd=plan.get("cwd"))
        if probe_fn is not None:
            async def _poll_after_launch() -> None:
                for _ in range(20):
                    await asyncio.sleep(1.5)
                    try:
                        await probe_fn(source_id)
                        return
                    except MarketError:
                        continue
            self.track_task(asyncio.create_task(_poll_after_launch()))
        return {
            "source": source_id,
            "launched": True,
            "alreadyRunning": False,
            "pid": proc.pid,
            "message": plan.get("message") or t("Started {source}", source=entry.descriptor["name"]),
        }

    async def install_mt5_bridge(self, *, terminal_path: str | None = None) -> dict[str, Any]:
        """Install or update precompiled ``TALYXBridge.ex5`` into the target MetaTrader 5 terminal."""
        entry = self.registry.entries.get("mt5")
        if entry is None:
            raise MarketError("unsupported", t("MetaTrader 5 source is not available"), source_id="mt5")
        installer = getattr(entry.source, "install_bridge", None)
        if installer is None:
            raise MarketError(
                "unsupported",
                t("MetaTrader 5 does not support installing the connection plugin"),
                source_id="mt5",
            )
        return await installer(terminal_path=terminal_path)

    def source_ref(self, source_id: str | None) -> dict | None:
        if source_id is None:
            return None
        if source_id.startswith("import:"):
            return {"sourceId": source_id, "name": f"Imported {source_id[7:]}"}
        entry = self.registry.entries.get(source_id)
        name = entry.descriptor["name"] if entry else source_id
        if entry and entry.source.id == "ccxt":
            name = place_name(source_id)
        return {"sourceId": source_id, "name": name}


def _official_source_classes() -> tuple[type, ...]:
    from .sources.alpaca import AlpacaSource
    from .sources.baostock import BaostockSource
    from .sources.coinalyze import CoinalyzeSource
    from .sources.coingecko import CoinGecko
    from .sources.coinglass import CoinGlassSource
    from .sources.crypto import CryptoSource
    from .sources.databento import DatabentoSource
    from .sources.eastmoney import EastmoneySource
    from .sources.fugle import FugleSource
    from .sources.futu_openapi import FutuOpenApiSource
    from .sources.gateways import FutuSource, IbSource
    from .sources.hkex import HkexListings
    from .sources.indices import Sp500History
    from .sources.listings import NasdaqListings
    from .sources.mt5 import Mt5Source
    from .sources.precious import DukascopySource
    from .sources.sec import SecFilings
    from .sources.sharadar import SharadarSource
    from .sources.sina import SinaSource
    from .sources.tardis import TardisSource
    from .sources.tencent import TencentSource
    from .sources.tushare import TushareSource
    from .sources.twse import TwseSource
    from .sources.yahoo import YahooSource

    return (
        YahooSource, CryptoSource, DukascopySource, Mt5Source,
        SinaSource, TencentSource, EastmoneySource, TardisSource,
        CoinalyzeSource, CoinGlassSource,
        NasdaqListings, Sp500History, SecFilings, CoinGecko,
        BaostockSource, TushareSource, TwseSource, FugleSource, HkexListings,
        AlpacaSource, SharadarSource, DatabentoSource, IbSource,
        FutuSource, FutuOpenApiSource,
    )


def _official(market: Market) -> list:
    return [cls(market) for cls in _official_source_classes()]
