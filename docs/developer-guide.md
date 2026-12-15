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

You can create, edit, reload, inspect logs, debug, and package a module directly inside an installed TALYX desktop app without cloning the TALYX repository or installing Node.js.

1. Open the **Developer** panel. A new blank Developer panel opens on the **Developer Entry Home**, showing:
   - **Build a TALYX module**: built-in templates (**Module with UI panel**, **Backend-only service module**) plus templates contributed by enabled modules (such as Market's **Market Data Source Module**).
   - **Write code & scripts for enabled modules**: authoring entries contributed dynamically by enabled modules (Chart indicators, Quant research code, Market screener scripts, and any third-party module declaring `developer.development_support`).
   - **My development projects**: local projects and `installed-modules/` development folders with quick actions (**Edit**, **VS Code**, **Reload**, **Logs**, **Package ZIP**).
2. Click a template card (or choose **New TALYX module** from the editor project menu), enter a name (and optional `id` matching `^[a-z][a-z0-9_]{0,63}$` and `author`), and create the module inside `installed-modules/<id>`.
   - **Requirement:** External modules must declare `entries.backend` (frontend-only modules without a Python backend are not supported yet).
3. Select the project and click **Use in TALYX**.
   - TALYX installs the folder in place (the folder name must match `manifest.id`) and starts the module process.
4. Edit your code, save, and click **Reload**.
   - If `python.requirements` is declared in `talyx.module.json`, TALYX prepares a versioned isolated virtual environment first.
   - TALYX regenerates `public/contract.json` and `public/python/client.py` purely in Python — **Node.js and `web/node_modules` are not required** for third-party modules.
   - Only your module restarts; every other module keeps running.
5. Inspect runtime output with **Logs** (`platform.modules.logs` — bounded, secret-redacted stdout/stderr) or click **Debug in VS Code** to write a `debugpy` attach configuration into `.vscode/launch.json`.
6. Export a distributable archive with **Package ZIP** (`developer.projects.package_module`): Developer validates unsaved buffers, manifest fields, and entry files, delegates contract generation to Host inside the module's own Python environment, excludes `__pycache__`/`.git`/`node_modules`/`.venv`/`dist`, and writes a clean `<moduleId>/...` ZIP.

---

## 2. Standalone Repository, `.zip` Packaging, and GitHub Distribution

External modules can live in their own Git repositories and be installed or upgraded in place via **Community > Installed** from:

- A **local folder** or **local `.zip` archive** (native file/folder picker in desktop mode, or manual path input);
- A **GitHub repository / Release / SemVer Tag** (`owner/repo`, `https://github.com/owner/repo`, or a Release/Tag URL).

### Optional Publishing Metadata (`talyx.module.json`)

Keep `"manifestVersion": 5` and optionally declare:

```json
{
  "author": "Your Name or Org",
  "homepage": "https://example.com/my-module",
  "repository": "https://github.com/owner/repo",
  "minPlatformVersion": "0.3.6"
}
```

- `repository`: enables Community **Check for updates** (using HTTP `ETag` / `If-None-Match`).
- `minPlatformVersion`: compared against TALYX's actual application version before installation or upgrade.

### GitHub Versioning & Safe In-Place Upgrades

- Community looks for the latest non-draft, non-prerelease **GitHub Release** (preferring a `.zip` release asset, falling back to the Release tag source archive).
- If a repository has no Releases yet, Community falls back to the latest strict **SemVer Tag** (`v?X.Y.Z`, downloaded via `codeload.github.com` and labeled `tag`). **Unversioned default-branch `HEAD` commits are never pulled.**
- All GitHub requests enforce HTTPS, official GitHub host allowlists across every redirect hop, system proxy routing, and public-IP-only checks.
- **Missing `public/contract.json`**: while committing `public/contract.json` (or packaging via **Package ZIP**) is recommended, Community automatically generates and validates a missing contract inside the module's own Python environment before activating the module.
- **Zero-network rollback**: upgrades prepare the new content-addressed virtual environment (`<id>-<req_hash>`) and contract while the old version is still running. If the new version fails to start within 30 seconds, TALYX restores the previous folder and untouched old environment offline without touching module data.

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

- Regenerate `public/contract.json` and `public/python/client.py` via **Reload** / **Package ZIP** in **Developer**, or directly with TALYX's bundled Python (no Node required):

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

When `python.requirements` is non-empty, TALYX uses its bundled `uv` to create a dedicated content-addressed virtual environment for your module, installs your packages there, and adds TALYX's shared platform site-packages after yours (so `talyx_sdk` remains importable while your module's packages take precedence). Contract generation, packaging, and runtime execution all run inside that environment.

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
| `supports` | Yes | Non-empty subset of `["search", "catalog", "history", "quotes", "live", "research", "configure"]`. |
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

### 3.3 `market.data_source` Implementation Status

| Capability / Extension Surface | Third-Party Status | Notes |
|---|---|---|
| `bars` (OHLCV) | **Supported** | History (`history`), live stream (`live`), aggregation, storage, Chart, Screener, Quant. |
| `quotes` (live/snapshot quotes) | **Supported** | Implement `quotes` action (`supports: ["quotes"]`) returning `{"items": [{"instrumentId", "quote", "problem"}]}`. Each `quote` must include all `Quote` fields (`price`, `last`, `bid`, `ask`, `mark`, `index`, `change`, `changePercent`, `changeBasis`, `asOf`, `fieldAsOf`, `delayed`; use `None` / `{}` when unavailable). |
| `derived_value` (custom numeric series) | **Supported** | End-to-end across Market storage/routing/live/Library/export, Chart subcharts/alerts/PyneCore, and AI. See Section 7. |
| `trades`, `order_book`, `funding_rate`, `open_interest`, `long_short_account_ratio`, `top_trader_account_ratio`, `top_trader_position_ratio`, `taker_volume` | **Supported** | History deserialization dispatches by `kind`; live stream supports `bars`, `trades`, `quotes`, `ticker`, `order_book`, `funding_rate`, `open_interest`, `derived_value`, `observations`. |
| `research` (`actions`, `factors`, `members`, `classification`, `shares`, `financials`, `earnings_dates`, `market_cap`, `categories`, `st`, `dragon_tiger`, `margin`, `weights`) | **Supported** | Implement `research` action (`supports: ["research"]`); rows are strictly validated against `COLUMNS[kind]` and `knownAt`. |
| `liquidations` | **Not yet open** | Reserved in schema only; not wired for third-party ingestion yet. |
| `option_metrics` | **Not yet open** | Reserved in schema only; not wired for third-party ingestion yet. |
| `bulk` | **Not yet open** | Bulk daily file ingestion is not exposed to third-party sources yet. |
| Market `Events` (economic calendar, announcements, news) | **Not yet open** | No third-party extension point yet. |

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

## 7. Publishing Custom Numeric Series (`derived_value`)

`derived_value` is wired end-to-end across Market (storage, routing, live sessions, Library, export, `read_data`, `read_derived_catalog`), Chart (zero-code subchart overlays, alerts, PyneCore scripts), and AI tools.

### 7.1 Data Model & No-Lookahead Time Semantics

- Each metric is a single-value numeric series with two columns: `time` (strictly increasing Unix epoch nanoseconds as decimal strings) and `value` (finite decimal strings; `NaN` and `Infinity` are rejected). Split multi-metric feeds into separate keys `(provider, key)`.
- Both `provider` (your `sourceId`) and `key` must match `^[a-z][a-z0-9_-]{0,63}$`.
- **`time` means observation / `knownAt` time**: Chart and PyneCore align each K-line strictly backward (`point.time <= bar.closeTime`, step-hold without lookahead). Never stamp a point with an earlier timestamp than when the value was actually observable.

### 7.2 Three Attachment Tiers (`binding`)

Declare your metrics inside a `derived_value` coverage row in `describe()`:

```python
{
    "scope": {"assetClasses": ["crypto"]},
    "kind": "derived_value",
    "periods": [{"timeframe": "1d", "depth": "P365D", "requestRows": 365}],
    "live": "none",  # "none" (history-only stable state), "realtime", or "delayed"
    "metrics": [
        {
            "key": "sentiment",
            "label": "Social Sentiment",
            "unit": "score",
            "binding": "asset",  # "instrument" | "asset" | "global"
            "assetClasses": ["crypto"],
            "assets": ["BTC", "ETH"],
            "baseAliases": {"XBT": "BTC"},  # optional override; 1000/10000/1000000/1M prefixes normalize automatically
            "defaultStyle": "line",  # "line" | "histogram" | "area"
            "live": "none",
            "description": "Daily normalized sentiment score (0-100).",
        },
        {
            "key": "fear_greed",
            "label": "Crypto Fear & Greed",
            "unit": "index",
            "binding": "global",
            "defaultStyle": "histogram",
            "live": "none",
        },
    ],
}
```

- **`"instrument"`**: matches exact `instrumentId` (default for equities, ETFs, indices, or single-venue contracts).
- **`"asset"`**: attaches to normalized underlying assets across venues (focused on `crypto`; never matches FX currency pairs or same-code equities). All contracts sharing the underlying (e.g. `binance:BTC/USDT:USDT` and `okx:BTC/USDT`) share one local storage series and one upstream subscription.
- **`"global"`**: market-wide or macro series not tied to any single instrument; selectable on any Chart.

### 7.3 Consuming `derived_value` in Chart, PyneCore, and Code

- **Zero-code in Chart**: open the Indicators dialog -> **External Data** tab to add any metric matching the current chart's instrument (plus global metrics) as a line/histogram/area subchart, or attach Chart alerts directly to it.
- **PyneCore indicator scripts**:
  - Instrument / asset-bound metric: `request.security(syminfo.tickerid + "@<provider>/<key>", "1D", close)`
  - Global metric: `request.security("@<provider>/<key>", "1D", close)`
- **Public Market actions (Quant notebooks, Screener scripts, AI)**:
  - Discover available metrics: `market.read_derived_catalog {symbol?, instrumentId?, query?, binding?}`
  - Read points: `market.read_data {data: "derived_value", provider: "<provider>", key: "<key>", symbols: [...], timeframe: "1d"}` (`symbols` is optional for `"global"` metrics).

---

## 8. Building a Module with a Frontend Panel (`@talyx/sdk`)

Add `"frontend": "frontend/module.js"` under `entries` and declare one or more panels under `"panels"` in `talyx.module.json`. TALYX loads `frontend/module.js` directly as a plain browser ES module — **no bundler or Node.js required** (`react`, `react-dom/client`, and `@talyx/sdk` are provided by the host window).

### 8.1 Manifest (`talyx.module.json`)

```json
{
  "manifestVersion": 5,
  "id": "my_panel",
  "name": "My Panel",
  "version": "0.1.0",
  "entries": {
    "backend": "backend.entry",
    "frontend": "frontend/module.js"
  },
  "panels": {
    "main": {
      "title": "My Panel",
      "icon": "blocks",
      "launcher": true,
      "description": "Custom interactive panel."
    }
  }
}
```

### 8.2 Plain JS Panel Entry (`frontend/module.js`)

```javascript
import React, { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { TxAlert, TxButton, TxField, TxIcon, TxInput, TxRoot, TxRow } from "@talyx/sdk";

const h = React.createElement;

function MainPanel({ ctx }) {
  const [name, setName] = useState("World");
  const [reply, setReply] = useState("");
  const [error, setError] = useState("");

  const runGreet = async () => {
    setError("");
    try {
      const res = await ctx.actions.call("my_panel.greet", { name });
      setReply(res.message);
    } catch (err) {
      setError(err?.message || String(err));
    }
  };

  const pickExportFolder = async () => {
    try {
      const folder = await ctx.platform.files.pickPath({ mode: "folder", title: "Choose export folder" });
      if (folder) setReply(`Selected: ${folder}`);
    } catch (err) {
      if (err?.code === "unsupported") setError("Native folder picker requires the desktop app.");
      else setError(err?.message || String(err));
    }
  };

  return h(
    "div",
    { style: { padding: "var(--tx-space-4)", display: "flex", flexDirection: "column", gap: "var(--tx-space-3)" } },
    error ? h(TxAlert, { title: "Action failed" }, error) : null,
    h(TxField, { label: "Name" }, h(TxInput, { value: name, onChange: e => setName(e.target.value) })),
    h(
      "div",
      { style: { display: "flex", gap: "var(--tx-space-2)" } },
      h(TxButton, { variant: "primary", onClick: () => void runGreet() }, h(TxIcon, { name: "play" }), "Run"),
      h(TxButton, { onClick: () => void pickExportFolder() }, h(TxIcon, { name: "folder" }), "Pick folder"),
    ),
    reply ? h(TxRow, { title: reply }) : null,
  );
}

export function activate(ctx) {
  ctx.panels.provide("main", (element, panel) => {
    element.style.height = "100%";
    const root = createRoot(element);
    root.render(h(TxRoot, { overlay: panel.overlayRoot, style: { height: "100%" } }, h(MainPanel, { ctx: panel })));
    return {
      captureState: () => ({}),
      dispose: () => root.unmount(),
    };
  });
}
```

- Always wrap panel content in `<TxRoot overlay={panel.overlayRoot}>` so dialogs, menus, tooltips, and popovers render inside the proper portal.
- Style using TALYX CSS tokens (`--tx-bg`, `--tx-panel`, `--tx-card`, `--tx-raised`, `--tx-line`, `--tx-line-2`, `--tx-text`, `--tx-text-2`, `--tx-text-3`, `--tx-ember`, `--tx-space-1`..`--tx-space-6`, `--tx-radius-sm`, `--tx-radius`, `--tx-size-xs`, `--tx-size-sm`, `--tx-size`) so your panel adapts seamlessly to dark/light themes.

### 8.3 `@talyx/sdk` UI Component Quick Reference

| Group | Exported Components / Helpers |
|---|---|
| **Root & Layout** | `TxRoot`, `TxPanel`, `TxToolbar`, `TxToolbarDivider`, `TxSplit`, `TxInspector`, `TxSection`, `TxRow`, `TxField`, `TxFieldLayout` |
| **Overlays & Navigation** | `TxDialog`, `TxSheet`, `TxPopover`, `TxMenu`, `TxContextMenu`, `TxTooltip`, `TxTooltipProvider`, `TxTabs`, `TxSegmented`, `TxDisclosure`, `TxDetails` |
| **Buttons & Inputs** | `TxButton` (`variant`: `"default" \| "primary" \| "quiet" \| "danger"`), `TxIconButton`, `TxInput`, `TxTextarea`, `TxSearch`, `TxSelect`, `TxCheckbox`, `TxSwitch`, `TxSlider`, `TxColorInput` |
| **Data & Feedback** | `TxTable`, `TxTh`, `TxTd`, `TxKeyNumbers`, `txDelta`, `TxAlert`, `TxEmpty`, `TxFailure`, `TxStatus`, `TxStateWord`, `TxTag`, `TxProgress`, `TxSkeleton`, `TxToastProvider`, `useTxToast` |
| **Platform & Theme** | `TxIcon`, `txIconNames`, `ModuleContextProvider`, `Platform`, `ContractError`, `failure`, `translator`, `language`, `tokenValue`, `watchTheme`, `useThemeVersion` |

### 8.4 `TxIcon` Name Quick Reference

Common verified icon names accepted by `<TxIcon name="..." />`:

- **Navigation & UI**: `search`, `plus`, `minus`, `close`, `more`, `chevron`, `chevron-down`, `arrow-left`, `arrow-right`, `arrow-up`, `arrow-down`, `arrow-up-right`, `external`, `sidebar`, `columns`, `grid`, `maximize`, `restore`, `settings`, `sliders`, `filter`, `sort`, `refresh`, `undo`, `redo`
- **Development & Files**: `code`, `code-slash`, `terminal`, `file`, `file-search`, `folder`, `package`, `box`, `blocks`, `plug`, `wrench`, `workflow`, `book`, `copy`, `edit`, `compose`, `trash`, `archive`, `download`, `download-box`, `paperclip`, `history`, `clock`
- **Market & Chart**: `chart`, `line-chart`, `bars`, `layers`, `flask`, `sigma`, `function`, `trend`, `crosshair`, `pointer`, `ruler`, `magnet`, `text`, `calendar`, `bell`, `bolt`, `globe`, `list`, `star`, `bookmark`, `fork`, `routes`, `camera`
- **Status & Security**: `play`, `pause`, `stop`, `loader`, `check`, `check-circle`, `x-circle`, `alert`, `info`, `eye`, `eye-off`, `lock`, `keyhole`, `shield`, `shield-check`, `verified`, `cloud-off`, `user`, `message`, `messages`, `send`

---

## 9. Contributing Entries or Templates to Developer (`developer.development_support`)

Any module (official or third-party) can add cards to **Developer's Entry Home** without modifying Developer itself:

1. Declare `"developer": {"optional": true}` under `requires` in `talyx.module.json`.
2. Add a `developer.development_support` entry under `provides` with `"capabilities": ["entry"]` and/or `"template"`:
   - `entries`: list of `{ id, title, help, category, icon? }` — Developer invokes `invoke({ capability: "entry", command: "open", target: { entryId } })` and opens the returned `{ openTarget }` or `{ documentSource }`.
   - `templates`: list of `{ templateId, title, help, category, icon? }` — Developer invokes `invoke({ capability: "template", command: "render", target: { templateId, moduleId, name, author? } })` and writes the returned `{ files, openFile? }` into `installed-modules/<moduleId>`, then delegates contract generation to Host.
3. Always put user-facing descriptor strings in `title` and `help` (the keys tracked by TALYX's localization checker).

---

## 10. Participating in Whole-Profile Configuration Migration (`module.on_migration`)

Official and third-party modules participate in **Settings > General > Configuration migration** through the same declarative hook in `talyx_sdk`:

```python
module.on_migration(
    inspect_export=...,      # Return included items, optional extras, and byte estimates
    export_bundle=...,       # Write sanitized config files (zero secrets!) into staging_dir
    inspect_import=...,      # Validate archive metadata and report warnings / data_too_new
    post_import=...,         # Rebind IDs/paths after Host swaps files & restarts (requires-ordered)
    replace_paths=[...],     # Module-data paths replaced on import (relative to modules/<id>/)
    preserve_paths=[...],    # Local cache subpaths preserved on target machine
    extra_replace_paths={...}, # Additional paths replaced only when an optional extra is selected
    workspace_light_paths=[...], # Lightweight workspace subpaths included even without full workspace files
)
```

- Never export Credential Manager secrets; instead, report keys that need re-entry via `PostImportReportPart.missingSecrets` in `post_import`.
- Host validates `contract["migration"]` at startup, swaps declared paths atomically before an in-process Host reboot, and invokes `post_import` strictly in manifest `requires` topological order.
- A failing third-party module during `post_import` is disabled with a warning rather than rolling back core modules.
