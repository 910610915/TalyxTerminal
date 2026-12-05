"""Workspace board preferences (benchmarks & global symbol groups) with dynamic i18n localization."""

from __future__ import annotations

import json
from typing import Any

from talyx_sdk.i18n import t

from .constants import (
    DEFAULT_BENCHMARKS,
    DEFAULT_GLOBAL_GROUPS,
    KNOWN_BENCHMARK_NAMES,
    KNOWN_GLOBAL_GROUP_NAMES,
)


class BoardPreferencesService:
    """Persist and localize per-workspace Market Board benchmarks and global groups."""

    def __init__(self, board: Any) -> None:
        self.board = board

    @staticmethod
    def pref_key(workspace_id: str | None, name: str) -> str:
        return f"board_pref:{workspace_id or 'global'}:{name}"

    def _primary_crypto_venue(self) -> str:
        enabled = self.board._enabled_crypto_venues()
        return "binance" if "binance" in enabled else (enabled[0] if enabled else "binance")

    def get_benchmarks(self, market: str, workspace_id: str | None) -> list[dict[str, Any]]:
        defaults = DEFAULT_BENCHMARKS.get(market, [])
        default_names = {
            str(b["symbol"]).upper(): b["name"]
            for b in defaults
            if b.get("name") and b["name"] not in ("BTC", "ETH", "SOL", "BNB")
        }
        raw = self.board.market.workspace_store.get_meta(self.pref_key(workspace_id, f"bench:{market}"))
        if raw:
            parsed = self._localize_saved_benchmarks(raw, default_names)
            if parsed:
                return parsed
        if market == "crypto":
            primary = self._primary_crypto_venue()
            return [
                {**b, "symbol": f"{primary}:{b['symbol'].split(':', 1)[1]}", "code": f"{primary}:{b['symbol'].split(':', 1)[1]}"}
                for b in defaults
            ]
        return [{**b, "name": t(b["name"])} for b in defaults]

    @staticmethod
    def _localize_saved_benchmarks(raw: str, default_names: dict[str, str]) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list) or not parsed:
            return []
        out: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict):
                continue
            sym_u = str(item.get("symbol") or item.get("code") or "").upper()
            def_name = default_names.get(sym_u) or KNOWN_BENCHMARK_NAMES.get(sym_u)
            if def_name and item.get("name") == def_name:
                out.append({**item, "name": t(def_name)})
            else:
                out.append(item)
        return out

    def set_benchmarks(self, market: str, items: list[dict[str, Any]], workspace_id: str | None) -> list[dict[str, Any]]:
        self.board.market.workspace_store.set_meta(
            self.pref_key(workspace_id, f"bench:{market}"),
            json.dumps(items, separators=(",", ":"), ensure_ascii=False),
        )
        return items

    def get_global_groups(self, workspace_id: str | None) -> list[dict[str, Any]]:
        default_item_names = {
            str(it["symbol"]).upper(): it["name"]
            for g in DEFAULT_GLOBAL_GROUPS
            for it in g["items"]
            if it.get("name") and "/" not in str(it["name"])
        }
        raw = self.board.market.workspace_store.get_meta(self.pref_key(workspace_id, "global_groups"))
        if raw:
            localized = self._localize_saved_groups(raw, default_item_names)
            if localized:
                return localized
        primary = self._primary_crypto_venue()
        groups: list[dict[str, Any]] = []
        for g in DEFAULT_GLOBAL_GROUPS:
            items: list[dict[str, Any]] = []
            for it in g["items"]:
                item_copy = {**it, "name": t(it["name"])}
                if it.get("market") == "CR" and ":" in it["symbol"]:
                    item_copy["symbol"] = f"{primary}:{it['symbol'].split(':', 1)[1]}"
                items.append(item_copy)
            groups.append({**g, "name": t(g["name"]), "items": items})
        return groups

    @staticmethod
    def _localize_saved_groups(raw: str, default_item_names: dict[str, str]) -> list[dict[str, Any]]:
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        if not isinstance(parsed, list) or not parsed:
            return []
        localized_groups: list[dict[str, Any]] = []
        for g in parsed:
            if not isinstance(g, dict):
                continue
            gname_raw = str(g.get("name") or "")
            gname_mark = KNOWN_GLOBAL_GROUP_NAMES.get(gname_raw)
            g_items: list[dict[str, Any]] = []
            for it in g.get("items") or []:
                if not isinstance(it, dict):
                    continue
                sym_u = str(it.get("symbol") or "").upper()
                def_iname = default_item_names.get(sym_u) or KNOWN_BENCHMARK_NAMES.get(sym_u)
                if def_iname and it.get("name") == def_iname:
                    g_items.append({**it, "name": t(def_iname)})
                else:
                    g_items.append(it)
            localized_groups.append({
                **g,
                "name": t(gname_mark) if gname_mark else gname_raw,
                "items": g_items,
            })
        return localized_groups

    def set_global_groups(self, groups: list[dict[str, Any]], workspace_id: str | None) -> list[dict[str, Any]]:
        self.board.market.workspace_store.set_meta(
            self.pref_key(workspace_id, "global_groups"),
            json.dumps(groups, separators=(",", ":"), ensure_ascii=False),
        )
        return groups
