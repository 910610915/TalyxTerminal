"""Market's contribution to Developer's ``developer.development_support`` extension point:
a creation entry for full-market Python screener scripts and a starter template for external
``market.data_source`` modules (with bars, quotes, derived_value, secret handling, and offline tests)."""
from __future__ import annotations

import json
import re

from talyx_sdk import ContractError
from talyx_sdk.i18n import t

MODULE_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


def _safe_py_doc(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"').replace("\r", " ").replace("\n", " ")


def render_market_data_source(identifier: str, name: str, *, author: str | None = None) -> dict:
    """Render a runnable, schema-valid external ``market.data_source`` module skeleton."""
    clean_name = (name or identifier).strip()
    if not MODULE_ID_RE.fullmatch(identifier):
        raise ContractError("invalid_input", t("Use lowercase letters, numbers and underscores; start with a letter."))
    py_doc = _safe_py_doc(clean_name)
    id_json = json.dumps(identifier)
    name_json = json.dumps(clean_name)

    manifest: dict[str, object] = {
        "manifestVersion": 5,
        "id": identifier,
        "name": clean_name,
        "version": "0.1.0",
        "description": f"{clean_name}: external Market data source module.",
        **({"author": author.strip()} if author and author.strip() else {}),
        "entries": {"backend": "backend.entry"},
        "requires": {"market": {}},
        "provides": {
            "market.data_source": [
                {
                    "id": identifier,
                    "descriptor": {
                        "name": clean_name,
                        "sourceIds": [identifier],
                        "kinds": ["bars", "quotes", "derived_value"],
                        "assetClasses": ["crypto"],
                        "credentials": "optional",
                        "paid": False,
                        "supports": ["catalog", "history", "quotes", "configure"],
                        "settings": [
                            {
                                "name": "apiKey",
                                "label": "API key",  # i18n: ignore
                                "type": "string",
                                "secret": True,
                                "multiline": False,
                                "required": False,
                            }
                        ],
                    },
                }
            ]
        },
    }

    backend_entry = f'''"""{py_doc}: external market.data_source module implementing bars, quotes, and derived_value."""
from __future__ import annotations

import time
from talyx_sdk import ContractError
from talyx_sdk.declare import Module
from talyx_sdk.process import Call

module = Module({id_json})

SOURCE_ID = {id_json}
SOURCE_NAME = {name_json}
SECRET_KEY = "apiKey"
DAY_NS = 86_400 * 1_000_000_000


async def describe(value: dict, call: Call) -> dict:
    return {{
        "rows": [
            {{
                "scope": {{
                    "venues": [SOURCE_ID],
                    "assetClasses": ["crypto"],
                    "marketTypes": ["spot"],
                }},
                "kind": "bars",
                "periods": [
                    {{"timeframe": "1d", "depth": "P365D", "requestRows": 365}},
                ],
                "live": "none",
            }},
            {{
                "scope": {{
                    "venues": [SOURCE_ID],
                    "assetClasses": ["crypto"],
                    "marketTypes": ["spot"],
                }},
                "kind": "quotes",
                "live": "none",
            }},
            {{
                "scope": {{
                    "assetClasses": ["crypto"],
                }},
                "kind": "derived_value",
                "periods": [
                    {{"timeframe": "1d", "depth": "P365D", "requestRows": 365}},
                ],
                "live": "none",
                "metrics": [
                    {{
                        "key": "signal_score",
                        "label": f"{{SOURCE_NAME}} Signal Score",
                        "unit": "score",
                        "binding": "asset",
                        "assetClasses": ["crypto"],
                        "assets": ["BTC", "ETH"],
                        "defaultStyle": "line",
                        "live": "none",
                        "description": "Sample asset-level derived_value score (replace with your API feed).",
                    }},
                ],
            }},
        ],
        "concurrency": 2,
        "requestsPerMinute": 60,
        "plan": "Standard",
        "requestsPerDay": None,
        "subscriptionsPerConnection": None,
    }}


async def configure(value: dict, call: Call) -> dict:
    platform = call.process.ctx.platform
    values = value.get("values") or {{}}
    # Only touch the secret store when the secret field is actually present in values;
    # startup/reload probes pass empty values and must preserve any saved API key.
    if SECRET_KEY in values:
        raw = values[SECRET_KEY]
        cleaned = raw.strip() if isinstance(raw, str) else None
        await platform.set_secret(SECRET_KEY, cleaned or None)
    configured = await platform.secret_configured(SECRET_KEY)
    return {{"keyConfigured": configured}}


async def catalog(value: dict, call: Call) -> dict:
    return {{
        "candidates": [
            {{
                "type": "contract",
                "instrument": {{
                    "venueId": SOURCE_ID,
                    "venueName": SOURCE_NAME,
                    "symbol": "BTC",
                    "displaySymbol": "BTC",
                    "nativeId": "btc-spot",
                    "name": f"Bitcoin ({{SOURCE_NAME}})",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "base": "BTC",
                    "quote": "USD",
                    "currency": "USD",
                    "contractOrientation": "none",
                    "calendarId": "24_7",
                    "adjustmentEligible": False,
                    "active": True,
                }},
            }},
        ],
        "nextCursor": None,
    }}


async def history(value: dict, call: Call) -> dict:
    kind = value.get("kind")
    target = value.get("target") or {{}}
    inst = target.get("instrument") or {{}}
    symbol = str(inst.get("symbol") or "").upper()
    base_asset = str(target.get("sourceKey") or inst.get("base") or symbol.split("/", 1)[0]).upper()
    start_ns = int(value["start"])
    end_ns = int(value["end"])
    first_day = (start_ns // DAY_NS) * DAY_NS
    if first_day < start_ns:
        first_day += DAY_NS

    if kind == "derived_value":
        metric_key = target.get("key")
        if metric_key != "signal_score" or base_asset not in ("BTC", "ETH"):
            return {{"columns": {{}}, "next": None, "emptyReason": "source_has_none"}}
        times: list[str] = []
        values: list[str] = []
        cursor = first_day
        idx = 0
        while cursor < end_ns and idx < 365:
            # time is the observation / knownAt timestamp; consumers align with time <= bar close (no lookahead).
            times.append(str(cursor))
            values.append(f"{{50.0 + ((idx % 10) - 5) * 2.5:.4f}}")
            cursor += DAY_NS
            idx += 1
        if not times:
            return {{"columns": {{}}, "next": None, "emptyReason": "source_has_none"}}
        return {{"columns": {{"time": times, "value": values}}, "next": None, "emptyReason": None}}

    if kind == "bars":
        if symbol != "BTC":
            return {{"columns": {{}}, "next": None, "emptyReason": "source_has_none"}}
        times, closes_at, opens, highs, lows, closes, volumes = [], [], [], [], [], [], []
        cursor = first_day
        idx = 0
        while cursor < end_ns and idx < 365:
            base = 60000.0 + (idx % 15) * 250.0
            times.append(str(cursor))
            closes_at.append(str(cursor + DAY_NS))
            opens.append(f"{{base:.2f}}")
            highs.append(f"{{base + 400.0:.2f}}")
            lows.append(f"{{base - 300.0:.2f}}")
            closes.append(f"{{base + 120.0:.2f}}")
            volumes.append("100.0")
            cursor += DAY_NS
            idx += 1
        if not times:
            return {{"columns": {{}}, "next": None, "emptyReason": "source_has_none"}}
        return {{
            "columns": {{
                "time": times,
                "closeTime": closes_at,
                "open": opens,
                "high": highs,
                "low": lows,
                "close": closes,
                "volume": volumes,
            }},
            "next": None,
            "emptyReason": None,
        }}

    raise ContractError("unsupported", f"Unsupported history kind: {{kind}}")


async def quotes(value: dict, call: Call) -> dict:
    now_ns = str(time.time_ns())
    items = []
    for target in value.get("targets") or []:
        inst = target.get("instrument") or {{}}
        inst_id = inst.get("instrumentId") or ""
        sym = str(inst.get("symbol") or "").upper()
        if sym != "BTC":
            items.append({{
                "instrumentId": inst_id,
                "quote": None,
                "problem": {{"code": "not_found", "message": f"Unknown symbol: {{sym}}"}},
            }})
            continue
        items.append({{
            "instrumentId": inst_id,
            "quote": {{
                "price": "60120.00",
                "last": "60120.00",
                "bid": None,
                "ask": None,
                "mark": None,
                "index": None,
                "change": None,
                "changePercent": None,
                "changeBasis": None,
                "asOf": now_ns,
                "fieldAsOf": {{}},
                "delayed": False,
            }},
            "problem": None,
        }})
    return {{"items": items}}


module.implement(
    "market.data_source",
    SOURCE_ID,
    actions={{
        "describe": describe,
        "configure": configure,
        "catalog": catalog,
        "history": history,
        "quotes": quotes,
    }},
)
'''

    unit_test = f'''"""Offline unit tests for {py_doc} (no TALYX host or network required)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from {identifier}.backend import entry


class FakePlatform:
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {{}}

    async def set_secret(self, key: str, value: str | None) -> None:
        if value is None:
            self._secrets.pop(key, None)
        else:
            assert value != "", "Pass None instead of empty string to delete a secret"
            self._secrets[key] = value

    async def secret(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def secret_configured(self, key: str) -> bool:
        return key in self._secrets


def _fake_call(platform: FakePlatform):
    return SimpleNamespace(process=SimpleNamespace(ctx=SimpleNamespace(platform=platform)))


def test_configure_preserves_and_clears_secret() -> None:
    async def scenario() -> None:
        platform = FakePlatform()
        call = _fake_call(platform)
        assert await entry.configure({{"sourceId": entry.SOURCE_ID, "values": {{}}}}, call) == {{"keyConfigured": False}}
        assert await entry.configure({{"sourceId": entry.SOURCE_ID, "values": {{"apiKey": "sk-demo-123456"}}}}, call) == {{
            "keyConfigured": True
        }}
        assert await entry.configure({{"sourceId": entry.SOURCE_ID, "values": {{}}}}, call) == {{"keyConfigured": True}}
        assert await entry.configure({{"sourceId": entry.SOURCE_ID, "values": {{"apiKey": "   "}}}}, call) == {{
            "keyConfigured": False
        }}

    asyncio.run(scenario())


def test_describe_catalog_history_and_quotes() -> None:
    async def scenario() -> None:
        call = _fake_call(FakePlatform())
        cov = await entry.describe({{"sourceId": entry.SOURCE_ID}}, call)
        assert {{"rows", "concurrency", "requestsPerMinute", "plan", "requestsPerDay", "subscriptionsPerConnection"}} <= set(cov)
        cat = await entry.catalog(
            {{"sourceId": entry.SOURCE_ID, "scope": {{"venues": [entry.SOURCE_ID]}}, "environment": "production", "cursor": None}},
            call,
        )
        assert cat["candidates"][0]["instrument"]["venueId"] == entry.SOURCE_ID
        start = 1_704_067_200 * 1_000_000_000
        end = start + 5 * entry.DAY_NS
        bars = await entry.history(
            {{"sourceId": entry.SOURCE_ID, "target": {{"instrument": {{"symbol": "BTC"}}, "codes": [], "sourceKey": None}},
              "kind": "bars", "timeframe": "1d", "start": str(start), "end": str(end)}},
            call,
        )
        assert len(bars["columns"]["time"]) == 5
        unknown_bars = await entry.history(
            {{"sourceId": entry.SOURCE_ID, "target": {{"instrument": {{"symbol": "ZZZZQ.NOSUCH"}}, "codes": [], "sourceKey": None}},
              "kind": "bars", "timeframe": "1d", "start": str(start), "end": str(end)}},
            call,
        )
        assert not unknown_bars["columns"]
        dv = await entry.history(
            {{"sourceId": entry.SOURCE_ID, "target": {{"instrument": {{"symbol": "BTC"}}, "codes": [], "sourceKey": None, "key": "signal_score"}},
              "kind": "derived_value", "timeframe": "1d", "start": str(start), "end": str(end)}},
            call,
        )
        assert len(dv["columns"]["time"]) == 5
        q = await entry.quotes(
            {{"sourceId": entry.SOURCE_ID, "targets": [{{"instrument": {{"instrumentId": "vi1_demo", "symbol": "BTC"}}, "codes": [], "sourceKey": None}}], "basis": "rolling_24h"}},
            call,
        )
        assert len(q["items"]) == 1 and q["items"][0]["quote"]["price"] == "60120.00"

    asyncio.run(scenario())
'''

    agents_md = f"""# {clean_name}

An external TALYX `market.data_source` module (manifest version 5).

## Files
- `talyx.module.json`: manifest declaring `entries.backend`, `requires.market`, `provides["market.data_source"]`,
  optional `python.requirements`, and publishing metadata (`author`, `homepage`, `repository`, `minPlatformVersion`).
- `backend/entry.py`: implements `describe`, `configure`, `catalog`, `history` (`bars` + `derived_value`), and `quotes`.
- `tests/test_source.py`: offline unit tests runnable directly with `pytest`.

## Important Conventions
- **Venue alignment**: keep the exact same lowercase `{identifier}` across `sourceIds`, `describe()` `scope.venues`,
  and `catalog()` contract `venueId`.
- **Secrets**: read and store API keys via `call.process.ctx.platform` (`set_secret`, `secret`, `secret_configured`).
  Never overwrite saved keys when `configure` receives empty `values`; pass `None` (never `""`) to delete.
- **`derived_value` time semantics**: each point's `time` is the observation / `knownAt` epoch-nanosecond timestamp.
  Chart and PyneCore align strictly with `time <= bar close` (no lookahead).
- **Packaging & GitHub updates**: use **Package ZIP** (`developer.projects.package_module`) to validate, regenerate
  `public/contract.json` in this module's venv, and export a clean `{identifier}/...` ZIP. To enable GitHub update
  checks, set `repository` to `https://github.com/<owner>/<repo>` and publish a GitHub Release or SemVer tag (`vX.Y.Z`).
"""

    return {
        "files": {
            "talyx.module.json": json.dumps(manifest, indent=2) + "\n",
            "backend/__init__.py": "",
            "backend/entry.py": backend_entry,
            "tests/test_source.py": unit_test,
            "AGENTS.md": agents_md,
            ".gitignore": "__pycache__/\n*.pyc\ndist/\n.pytest_cache/\n",
        },
        "openFile": "backend/entry.py",
    }


async def invoke(request: dict, call) -> dict:
    """Handle Developer's ``developer.development_support`` invocations for Market."""
    capability = request.get("capability")
    command = request.get("command")
    target = request.get("target") or {}

    if capability == "entry" and command == "open":
        entry_id = target.get("entryId")
        if entry_id != "screener_script":
            raise ContractError("not_found", t("Unknown Market creation entry."))
        return {"openTarget": {"module": "market", "panelType": "main", "objectId": "screen:script"}}

    if capability == "template" and command == "render":
        template_id = target.get("templateId")
        if template_id != "market_data_source":
            raise ContractError("not_found", t("Unknown Market module template."))
        identifier = str(target.get("moduleId") or "").strip()
        name = str(target.get("name") or identifier).strip()
        author = target.get("author") if isinstance(target.get("author"), str) else None
        return render_market_data_source(identifier, name, author=author)

    raise ContractError("unknown_capability", t("Market provides screener script entry and data source module template."))
