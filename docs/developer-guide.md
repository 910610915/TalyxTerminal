# TALYX Module Development Guide

TALYX modules are self-contained packages (manifest version 5) that run in their own Python processes and communicate with TALYX and other modules exclusively through declared contracts and extension points.

You can read the companion SDK references right alongside this guide in **Developer > Help**:

- `declare.py` — declaring actions, streams, events, settings, and extension-point implementations
- `process.py` — `Context`, `Call`, and `Platform` services (storage, secrets, settings, calls)
- `linkage.tsx` — frontend context and `@talyx/sdk` UI components (optional, only if your module provides UI panels)
- `manifest_v5.schema.json` — full JSON Schema for `talyx.module.json`
- `host/public/contract.json` — platform actions available to modules

---

## 1. Developing and Hot-Reloading Inside TALYX

You can create, edit, reload, and debug a module directly inside an installed TALYX desktop app without cloning the TALYX repository or installing Node.js.

1. Open the **Developer** panel and choose **New TALYX module** from the project menu.
   - Enter a module name (and optional lowercase `id` matching `^[a-z][a-z0-9_]{0,63}$`).
   - TALYX creates the module directly inside your user data's `installed-modules/<id>` folder with a starter `talyx.module.json`, `backend/entry.py`, optional `frontend/module.js`, and generated `public/` files.
2. Select the project in **Developer** and click **Use in TALYX**.
   - TALYX installs the folder in place (no copy; the folder name must match `manifest.id`) and starts the module process.
3. Edit your code, save, and click **Reload**.
   - If `python.requirements` is declared in `talyx.module.json`, TALYX updates the module's isolated virtual environment first.
   - TALYX regenerates `public/contract.json` and `public/python/client.py` purely in Python — **Node.js and `web/node_modules` are not required** for third-party modules.
   - Only your module restarts; every other module keeps running.
4. Click **Debug in VS Code** while the module is running.
   - TALYX writes a `debugpy` attach configuration for your module's running process ID into `.vscode/launch.json` and opens the folder in VS Code (requires VS Code's `code` command on `PATH`).
   - After reloading or restarting the module, click **Debug in VS Code** again to refresh the process ID.

---

## 2. Standalone Repository / `.zip` Packaging and Installation

External modules can live in their own Git repositories and be installed via **Community > Installed > Install from file...** from either a local folder or a `.zip` archive (including a GitHub "Download ZIP" archive where `talyx.module.json` sits either at the archive root or inside a single top-level directory).

### Recommended Layout (Backend-Only Module)

```text
assetfeed/
  talyx.module.json
  backend/
    __init__.py
    entry.py
  public/
    contract.json
    python/
      client.py
  tests/
    test_assetfeed.py
```

- Omit `entries.frontend` in `talyx.module.json` if your module provides only backend capabilities (such as a `market.data_source`).
- **Include `public/contract.json` in your repository and `.zip` archive.** TALYX validates `public/contract.json` before starting any module code during **Install from file...**.
- For a module that only implements an extension point and declares no public actions, streams, events, or settings of its own, the valid `public/contract.json` is:

```json
{
 "contractVersion": 5,
 "module": "assetfeed",
 "actions": {},
 "streams": {},
 "events": {},
 "extensionPoints": {},
 "settings": {},
 "$defs": {}
}
```

- Whenever you add or change declared actions, streams, events, or settings, regenerate `public/contract.json` and `public/python/client.py` either by clicking **Reload** in **Developer** or by running TALYX's bundled Python directly (no Node required):

```bash
python -B scripts/contracts/generate.py --module-dir <path-to-your-module>
```

### Extra Python Packages (`python.requirements`)

Declare third-party dependencies in `talyx.module.json`:

```json
"python": {
  "requirements": ["httpx>=0.27"]
}
```

When `python.requirements` is non-empty, TALYX uses its bundled `uv` to create a dedicated virtual environment for your module, installs your packages there, and adds TALYX's shared platform site-packages after yours (so `talyx_sdk` remains importable while your module's packages take precedence). Both contract generation on **Reload** and the module runtime execute inside that environment.

---

## 3. Building a Backend-Only `market.data_source` Module

Third-party data sources implement Market's `market.data_source` extension point — the exact same interface used by official sources. Market handles scheduling, rate-limit gating, pagination, caching, aggregation, and chart/research integration; your module only answers Market's requests.

### 3.1 Manifest (`talyx.module.json`)

```json
{
  "manifestVersion": 5,
  "id": "assetfeed",
  "name": "AssetFeed",
  "version": "0.1.0",
  "description": "Custom market data source for AssetFeed instruments.",
  "entries": {
    "backend": "backend.entry"
  },
  "requires": {
    "market": {}
  },
  "python": {
    "requirements": ["httpx>=0.27"]
  },
  "provides": {
    "market.data_source": [
      {
        "id": "assetfeed",
        "descriptor": {
          "name": "AssetFeed",
          "sourceIds": ["assetfeed"],
          "kinds": ["bars"],
          "assetClasses": ["crypto"],
          "credentials": "required",
          "paid": false,
          "supports": ["catalog", "history", "configure"],
          "settings": [
            {
              "name": "apiKey",
              "label": "API key",
              "type": "string",
              "secret": true,
              "required": true
            }
          ]
        }
      }
    ]
  }
}
```

Key `SourceDescriptor` fields (`extra="forbid"` — unknown keys are rejected):

| Field | Required | Meaning |
|---|---|---|
| `name` | Yes | Display name shown in Market's data-source list. |
| `sourceIds` | Yes | Non-empty list of source IDs Market registers (passed as `sourceId` to handlers). |
| `kinds` | Yes | Non-empty list of data kinds (e.g. `["bars"]`). |
| `assetClasses` | Yes | Covered asset classes: `"crypto"`, `"equity"`, `"tokenized_equity"`, `"fund"`, `"index"`, `"fixed_income"`, `"warrant"`, `"fx"`, `"precious_metal"`, `"commodity"`, `"rate"`, or `"unknown"`. |
| `credentials` | Yes | `"none"`, `"optional"`, or `"required"`. With `"required"`, Market marks the source unconfigured until `configure` reports `keyConfigured: true`. |
| `paid` | Yes | Whether the source requires a paid plan or usage billing (`true` / `false`). |
| `supports` | Yes | Non-empty subset of `["search", "catalog", "history", "bulk", "live", "research", "configure"]`. |
| `settings` | No | Up to 20 fields shown in Market's source panel. Each item requires `name` (`^[a-z][a-zA-Z0-9_]*$`), `label`, `type` (`"string"`, `"integer"`, `"boolean"`, or `"choice"`), `secret` (`bool`), and `required` (`bool`), plus optional `choices` for `"choice"`. Fields with `secret: true` can only be entered by the user in Market's UI. |
| `attribution` | No | Attribution text shown alongside the source (max 200 chars). |
| `withKey` | No | Optional static `SourceCoverage` object shown in Market's UI before a key is configured. |

### 3.2 Implementing the Handlers (`backend/entry.py`)

Extension-point handlers receive `(value: dict, call: Call)` and return a plain `dict` validated against Market's contract:

```python
from __future__ import annotations

import httpx
from talyx_sdk import ContractError
from talyx_sdk.declare import Module
from talyx_sdk.process import Call

module = Module("assetfeed")

SOURCE_ID = "assetfeed"
SECRET_KEY = "apiKey"
NS_PER_SECOND = 1_000_000_000


async def describe(value: dict, call: Call) -> dict:
    return {
        "rows": [
            {
                "scope": {
                    "venues": [SOURCE_ID],
                    "assetClasses": ["crypto"],
                    "marketTypes": ["spot"],
                },
                "kind": "bars",
                "periods": [
                    {"timeframe": "1d", "depth": "2020-01-01", "requestRows": 1000},
                    {"timeframe": "1h", "depth": "P365D", "requestRows": 1000},
                ],
                "live": "none",
            }
        ],
        "concurrency": 2,
        "requestsPerMinute": 60,
        "plan": "Standard",
        "requestsPerDay": None,
        "subscriptionsPerConnection": None,
    }


async def configure(value: dict, call: Call) -> dict:
    platform = call.process.ctx.platform
    values = value.get("values") or {}
    if SECRET_KEY in values:
        raw = values[SECRET_KEY]
        cleaned = raw.strip() if isinstance(raw, str) else None
        await platform.set_secret(SECRET_KEY, cleaned or None)
    configured = await platform.secret_configured(SECRET_KEY)
    return {"keyConfigured": configured}


async def catalog(value: dict, call: Call) -> dict:
    return {
        "candidates": [
            {
                "type": "contract",
                "instrument": {
                    "venueId": SOURCE_ID,
                    "venueName": "AssetFeed",
                    "symbol": "BTC",
                    "displaySymbol": "BTC",
                    "nativeId": "btc-spot",
                    "name": "Bitcoin (AssetFeed)",
                    "marketType": "spot",
                    "assetClass": "crypto",
                    "base": "BTC",
                    "quote": "USD",
                    "currency": "USD",
                    "contractOrientation": "none",
                    "calendarId": "24_7",
                    "adjustmentEligible": False,
                    "active": True,
                },
            }
        ],
        "nextCursor": None,
    }


async def history(value: dict, call: Call) -> dict:
    api_key = await call.process.ctx.platform.secret(SECRET_KEY)
    if not api_key:
        raise ContractError("unauthorized", "Configure an AssetFeed API key in Market first.")

    instrument = value["target"]["instrument"]
    native_id = instrument.get("nativeId") or instrument["symbol"]
    timeframe = value["timeframe"]
    start_ns = int(value["start"])
    end_ns = int(value["end"])

    rows = await _fetch_upstream_bars(api_key, native_id, timeframe, start_ns, end_ns)
    if not rows:
        return {"columns": {}, "next": None, "emptyReason": "source_has_none"}

    return {
        "columns": {
            "time": [str(row["open_ns"]) for row in rows],
            "closeTime": [str(row["close_ns"]) for row in rows],
            "open": [str(row["open"]) for row in rows],
            "high": [str(row["high"]) for row in rows],
            "low": [str(row["low"]) for row in rows],
            "close": [str(row["close"]) for row in rows],
            "volume": [None if row["volume"] is None else str(row["volume"]) for row in rows],
        },
        "next": None,
        "emptyReason": None,
    }


async def _fetch_upstream_bars(
    api_key: str, native_id: str, timeframe: str, start_ns: int, end_ns: int
) -> list[dict]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        response = await client.get(
            "https://api.example.com/v1/bars",
            params={
                "asset": native_id,
                "timeframe": timeframe,
                "start": start_ns // NS_PER_SECOND,
                "end": end_ns // NS_PER_SECOND,
            },
            headers={"Authorization": f"Bearer {api_key}"},
        )
    if response.status_code == 401:
        raise ContractError("unauthorized", "AssetFeed rejected the API key.", {"status": 401})
    if response.status_code == 404:
        raise ContractError("not_found", f"Unknown AssetFeed instrument: {native_id}", {"status": 404})
    if response.status_code == 429:
        raise ContractError("rate_limited", "AssetFeed rate limit reached.", {"status": 429})
    if response.status_code >= 500:
        raise ContractError("source_unavailable", "AssetFeed is temporarily unavailable.", {"status": response.status_code})
    response.raise_for_status()
    return response.json().get("bars", [])


module.implement(
    "market.data_source",
    SOURCE_ID,
    actions={
        "describe": describe,
        "configure": configure,
        "catalog": catalog,
        "history": history,
    },
)
```

### Schema Details to Watch

- **`describe` (`SourceCoverage`)**: all six top-level keys are required (`rows`, `concurrency`, `requestsPerMinute`, `plan`, `requestsPerDay`, `subscriptionsPerConnection`). Include nullable keys explicitly as `None` when unused. Each `period.depth` accepts either an ISO start date (`"2020-01-01"`) or an ISO-8601 duration back from now (`"P365D"`).
- **`history` (`SourceHistoryInput` / `SourceHistoryOutput`)**:
  - `start` and `end` arrive as decimal Unix epoch-nanosecond strings representing the half-open interval `[start, end)`.
  - Return all three keys: `columns`, `next` (next epoch-nanosecond string if paginating inside `[start, end)`, or `None` when done), and `emptyReason` (`None` when rows are returned, or `"source_has_none"`, `"before_listing"`, `"after_delisting"`, or `"missing"`).
  - Bar columns are `time`, `closeTime`, `open`, `high`, `low`, `close`, and `volume` — timestamps as nanosecond strings, prices and volume as decimal strings (or `None` for missing volume; never `NaN` or `Infinity`).
- **Errors**: raise `ContractError(code, message, details)` using codes Market understands: `"unauthorized"`, `"forbidden"`, `"rate_limited"` (optionally include `"retryAt": str(epoch_ns)` in `details`), `"not_found"`, `"no_data"`, `"unsupported"`, `"source_unavailable"`, `"network_unreachable"`, `"local_program_off"`, or `"payment_required"`.

---

## 4. Custom Venues (`VENUE:SYMBOL`) via `catalog`

If your source defines its own tickers — such as `ASSETFEED:BTC` or `ASSETFEED:ETH` — expose them through `catalog` as `"contract"` candidates.

**Important:** Market resolves custom `VENUE:SYMBOL` tickers from **`catalog`**, not `search`.

- `search` discovery only ingests `"listing"` candidates (standard market listings such as equities).
- When a user or module asks for `ASSETFEED:BTC` in Chart, Market, or `read_data`, Market lowercases the venue prefix (`"assetfeed"`), uppercases the symbol (`"BTC"`), loads the venue's contract directory via `catalog`, and matches against ingested `"contract"` instruments.

### Venue Alignment Rule

Use the **exact same lowercase identifier** (e.g. `"assetfeed"`) in all three places:

1. `descriptor.sourceIds` in `talyx.module.json` (`["assetfeed"]`)
2. `scope.venues` in `describe()` (`["assetfeed"]`)
3. `instrument.venueId` in each `catalog` candidate (`"assetfeed"`)

Also make sure each contract's `assetClass` and `marketType` match any `assetClasses` and `marketTypes` filters in your `describe()` coverage row's `scope`.

### Contract Candidate Fields (`type: "contract"`)

Each entry in `catalog`'s `candidates` list has the shape `{"type": "contract", "instrument": {...}}`. Do not set `instrumentId` — Market assigns `identityVersion: 1` and hashes the canonical contract fields into a deterministic `vi1_...` ID.

| Field | Requirement | Notes |
|---|---|---|
| `venueId` | Required | Lowercase venue identifier matching `sourceIds` and `scope.venues`. |
| `symbol` | Required | Contract symbol (uppercased by Market, e.g. `"BTC"` or `"BTC/USD"`). |
| `displaySymbol` | Required | Symbol label shown in Chart and Market search. |
| `marketType` | Required | `"spot"`, `"swap"`, `"future"`, `"option"`, `"cfd"`, or `"unknown"`. |
| `assetClass` | Strongly recommended | Defaults to `"unknown"` if omitted; set explicitly to match `scope.assetClasses`. |
| `contractOrientation` | Strongly recommended | Must be `"none"` when `marketType` is `"spot"`. Derivatives may use `"linear"`, `"inverse"`, `"quanto"`, or `"unknown"`. |
| `calendarId` | Strongly recommended | Defaults to `"24_7"`. Use `"24_7"` for continuous feeds, `"FX_24_5"` for FX, or an exchange MIC such as `"XNYS"`. |
| `adjustmentEligible` | Strongly recommended | `False` for custom contracts without corporate actions. |
| `nativeId` | Optional | Your upstream API's internal asset ID (passed back to `history` in `value["target"]["instrument"]["nativeId"]`). |
| `name` | Optional | Human-readable title indexed for Market and Chart search. |
| `venueName` | Optional | Human-readable venue label (e.g. `"AssetFeed"`). |
| `base`, `quote`, `currency` | Optional | Currency/asset codes (uppercased by Market). |
| `active` | Optional | `True` for active instruments, `False` for inactive/delisted ones. |

---

## 5. Storing Secrets and Handling `configure({})`

Never store API keys in plain files, `talyx.module.json`, or logs. Use the platform secret store via `call.process.ctx.platform` (or `ctx.platform` inside `@module.on_start`):

```python
await call.process.ctx.platform.set_secret(key: str, value: str | None) -> None
await call.process.ctx.platform.secret(key: str) -> str | None
await call.process.ctx.platform.secret_configured(key: str) -> bool
```

Secrets are stored in Windows Credential Manager scoped to the current TALYX data root and your module ID.

### Two Rules for `configure`

1. **Handle startup/reload `configure` calls without wiping saved keys.**
   When Market starts or reloads your module, it calls `configure({"sourceId": ..., "values": ...})` with only saved non-secret settings (or `{}` when there are none) to ask whether credentials are already configured. Only call `set_secret` when your secret key is actually present in `values` (`if SECRET_KEY in values:`), and always return `{"keyConfigured": await platform.secret_configured(SECRET_KEY)}`.
2. **Pass `None` (never `""`) to delete a secret.**
   Windows Credential Manager rejects zero-byte secrets with `invalid_input`. Trim whitespace and coerce empty strings to `None`:

```python
if SECRET_KEY in values:
    raw = values[SECRET_KEY]
    cleaned = raw.strip() if isinstance(raw, str) else None
    await platform.set_secret(SECRET_KEY, cleaned or None)
```

---

## 6. Offline Unit Testing

You can test your module's handlers with plain `pytest` without starting TALYX, opening a window, or calling external APIs. Pass a minimal fake `Call` exposing `process.ctx.platform`:

```python
import asyncio
from types import SimpleNamespace

import pytest
from assetfeed.backend import entry


class FakePlatform:
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    async def set_secret(self, key: str, value: str | None) -> None:
        if value is None:
            self._secrets.pop(key, None)
        else:
            assert value != "", "Pass None rather than empty string to delete a secret"
            self._secrets[key] = value

    async def secret(self, key: str) -> str | None:
        return self._secrets.get(key)

    async def secret_configured(self, key: str) -> bool:
        return key in self._secrets


def fake_call(platform: FakePlatform):
    return SimpleNamespace(process=SimpleNamespace(ctx=SimpleNamespace(platform=platform)))


def test_configure_preserves_saved_secret_on_empty_probe():
    async def scenario():
        platform = FakePlatform()
        call = fake_call(platform)

        assert await entry.configure({"sourceId": "assetfeed", "values": {}}, call) == {"keyConfigured": False}
        assert await entry.configure({"sourceId": "assetfeed", "values": {"apiKey": "sk-test"}}, call) == {
            "keyConfigured": True
        }
        # Startup/reload probe with empty values must keep the saved key intact.
        assert await entry.configure({"sourceId": "assetfeed", "values": {}}, call) == {"keyConfigured": True}
        assert await platform.secret("apiKey") == "sk-test"
        # Clearing with whitespace deletes via None.
        assert await entry.configure({"sourceId": "assetfeed", "values": {"apiKey": "   "}}, call) == {
            "keyConfigured": False
        }

    asyncio.run(scenario())


def test_catalog_and_describe_shapes():
    async def scenario():
        call = fake_call(FakePlatform())
        cov = await entry.describe({"sourceId": "assetfeed"}, call)
        assert {"rows", "concurrency", "requestsPerMinute", "plan", "requestsPerDay", "subscriptionsPerConnection"} <= set(cov)
        cat = await entry.catalog(
            {"sourceId": "assetfeed", "scope": {"venues": ["assetfeed"]}, "environment": "production", "cursor": None},
            call,
        )
        assert cat["nextCursor"] is None
        first = cat["candidates"][0]
        assert first["type"] == "contract"
        assert first["instrument"]["venueId"] == "assetfeed"
        assert first["instrument"]["symbol"] == "BTC"

    asyncio.run(scenario())
```

---

## 7. Status of `derived_value` (Non-OHLCV Time Series)

You may see `"derived_value"` listed in Market's contract schemas (`SeriesId.capability`, `SourceDescriptor.kinds`, `SourceTarget.key`, and `"derived"` catalog candidates).

**Current status:** `derived_value` is declared in Market's contract types only; it is **not yet wired end-to-end** through Market storage, reads, or Chart rendering.

- **Recommended workaround today:** if your module delivers custom time-series indicators, signals, macro scores, or sentiment indices, publish them as custom-venue **`bars`** (OHLCV) — for example, register a contract such as `MYFEED:BTC_SENTIMENT` via `catalog`, set `open = high = low = close = value` (or use `high`/`low`/`close` if your metric has a range) and `volume = None`, and serve it through `history` with `kind: "bars"`. These series work immediately across Market `read_data`, `fetch`, Chart, and Quant.
- Native end-to-end `derived_value` support across Market and Chart is planned for an upcoming release.
