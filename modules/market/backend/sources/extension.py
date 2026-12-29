"""A third-party module's data source, reached through ``market.data_source``."""

from __future__ import annotations

from collections.abc import AsyncIterator

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

from .. import bars
from ..common import SOURCE_CODES, MarketError
from .base import History, Source, Target


def _market_error(source_id: str, exc: ContractError) -> MarketError:
    code = exc.code if exc.code in SOURCE_CODES else "source_unavailable"
    details = dict(exc.details) if isinstance(exc.details, dict) else {}
    raw_status = details.pop("status", None)
    status = raw_status if type(raw_status) is int else None
    raw_retry = details.pop("retryAt", None)
    retry_at: int | None = None
    if type(raw_retry) is int and raw_retry > 0:
        retry_at = raw_retry
    elif isinstance(raw_retry, str):
        text = raw_retry.strip()
        if text.isdigit():
            parsed = int(text)
            if parsed > 0:
                retry_at = parsed
    if "remedy" in details and not isinstance(details["remedy"], dict):
        details.pop("remedy")
    return MarketError(
        code,
        exc.message,
        source_id=source_id,
        status=status,
        retry_at=retry_at,
        details=details or None,
    )


class ExtensionSource(Source):
    def __init__(self, market, item: dict):
        super().__init__(market)
        self.module_id, self.implementation = item["moduleId"], item["id"]
        self.id = f"{self.module_id}:{self.implementation}"
        self.descriptor = item["descriptor"]

    async def _call(self, source_id: str, method: str, value: dict):
        try:
            return await self.market.ctx.call_extension("data_source", self.module_id, self.implementation, method,
                                                        value)
        except ContractError as exc:
            raise _market_error(source_id, exc) from exc

    async def describe(self, source_id: str) -> dict:
        return await self._call(source_id, "describe", {"sourceId": source_id})

    async def search(self, source_id: str, query: str, scope: dict, limit: int) -> list[dict]:
        result = await self._call(source_id, "search", {"sourceId": source_id, "query": query, "scope": scope,
                                                        "limit": limit})
        return result["candidates"]

    async def catalog(self, source_id: str, scope: dict, environment: str, cursor: str | None):
        result = await self._call(source_id, "catalog", {"sourceId": source_id, "scope": scope,
                                                         "environment": environment, "cursor": cursor})
        return result["candidates"], result["nextCursor"]

    async def history(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str,
                      start: int, end: int,
                      archive: tuple[str, int] | None = None) -> History:
        value = {"sourceId": source_id, "target": target.wire(), "kind": kind, "timeframe": timeframe,
                 "start": str(start), "end": str(end)}
        if price_basis != "last":
            value["priceBasis"] = price_basis
        if archive is not None:
            value["archive"] = {"unit": archive[0], "start": str(archive[1])}
        result = await self._call(source_id, "history", value)
        columns = bars.from_wire_for_kind(kind, result.get("columns"), source_id=source_id, timeframe=timeframe)
        missing = result["emptyReason"] == "missing"
        return History(columns, None if result["next"] is None else int(result["next"]),
                       None if missing else result["emptyReason"],
                       none=[(int(item["start"]), int(item["end"])) for item in (result.get("none") or [])],
                       missing=missing)

    async def quotes(self, source_id: str, targets: list[Target], basis: str) -> dict[str, dict]:
        result = await self._call(
            source_id,
            "quotes",
            {"sourceId": source_id, "targets": [target.wire() for target in targets], "basis": basis},
        )
        items = result.get("items") if isinstance(result, dict) else None
        if not isinstance(items, list):
            raise MarketError("source_unavailable", t("Source returned an invalid quotes payload"), source_id=source_id)
        out: dict[str, dict] = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("instrumentId"), str):
                raise MarketError("source_unavailable", t("Source returned an invalid quotes item"), source_id=source_id)
            out[item["instrumentId"]] = {
                "quote": item.get("quote"),
                "problem": item.get("problem"),
            }
        return out

    async def research(self, source_id: str, target: Target, kind: str) -> list[dict]:
        from ..research import validate_research_rows

        result = await self._call(
            source_id,
            "research",
            {"sourceId": source_id, "target": target.wire(), "kind": kind},
        )
        rows = result.get("rows") if isinstance(result, dict) else None
        return validate_research_rows(kind, rows, source_id=source_id, strict_columns=True)

    def persisted_non_secret_settings(self, source_id: str) -> dict:
        """Persisted non-secret settings declared by this source, excluding secret and undeclared keys."""
        declared = self.descriptor.get("settings") or []
        non_secret = {item["name"] for item in declared if not item.get("secret")}
        saved = self.market.registry.saved.get(source_id, {}).get("settings")
        if not isinstance(saved, dict):
            return {}
        return {k: v for k, v in saved.items() if k in non_secret}

    async def load_secrets(self, source_id: str) -> None:
        if "configure" not in (self.descriptor.get("supports") or ()):
            return
        await self.configure(source_id, self.persisted_non_secret_settings(source_id))

    async def configure(self, source_id: str, values: dict) -> dict:
        result = await self._call(source_id, "configure", {"sourceId": source_id, "values": values})
        declared = self.descriptor.get("settings") or []
        secret = {item["name"] for item in declared if item.get("secret")}
        plain = {name: value for name, value in values.items() if name not in secret}
        self.settings.update(plain)
        self.key_configured = bool(result["keyConfigured"])
        if isinstance(result.get("configuredSecrets"), list):
            self.configured_secrets = {str(name) for name in result["configuredSecrets"] if name in secret}
        elif self.key_configured:
            self.configured_secrets = set(secret)
        else:
            self.configured_secrets = set()
        return result

    async def live(self, source_id: str, target: Target, kind: str, timeframe: str | None, price_basis: str = "last",
                   depth: int | None = None) -> AsyncIterator[dict]:
        from .official import from_wire_event

        params = {"sourceId": source_id, "target": target.wire(), "kind": kind, "timeframe": timeframe,
                  "priceBasis": price_basis}
        if depth:
            params["depth"] = depth
        try:
            subscription = await self.market.ctx.subscribe_extension(
                "data_source", self.module_id, self.implementation, "live", params
            )
        except ContractError as exc:
            raise _market_error(source_id, exc) from exc
        try:
            async for item in subscription:
                event = from_wire_event(item)
                if event is not None:
                    yield event
        except ContractError as exc:
            if isinstance(exc, MarketError):
                raise
            raise _market_error(source_id, exc) from exc
        finally:
            await subscription.close()
