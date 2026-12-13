"""Third-party module contract generation without Node, Developer Help guide registration, and installer packaging."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from installer import build as installer_build
from modules.developer.backend import sdk_sources, templates
from scripts.contracts import generate as contract_generate

ROOT = Path(__file__).resolve().parents[3]
GENERATE_SCRIPT = ROOT / "scripts" / "contracts" / "generate.py"


def _env_without_node() -> dict[str, str]:
    """Environment stripped of PATH so `node` cannot be resolved."""
    env = {k: v for k, v in os.environ.items() if k.upper() != "PATH"}
    env["PATH"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def test_third_party_module_generates_contract_without_node(tmp_path: Path) -> None:
    module_dir = tmp_path / "sample_third_party"
    for relative, content in templates.files("sample_third_party", "Sample Third Party").items():
        target = module_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")

    done = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(GENERATE_SCRIPT), "--module-dir", str(module_dir)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=_env_without_node(),
    )
    assert done.returncode == 0, done.stdout + done.stderr

    contract_path = module_dir / "public" / "contract.json"
    client_path = module_dir / "public" / "python" / "client.py"
    ts_path = module_dir / "public" / "ts" / "types.tsx"

    assert contract_path.is_file()
    assert client_path.is_file()
    assert not ts_path.exists()

    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    assert contract["contractVersion"] == 5
    assert contract["module"] == "sample_third_party"
    assert "greet" in contract["actions"]
    compile(client_path.read_text(encoding="utf-8"), str(client_path), "exec")

    check = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(GENERATE_SCRIPT), "--check", "--module-dir", str(module_dir)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=_env_without_node(),
    )
    assert check.returncode == 0, check.stdout + check.stderr

    # Hand-editing contract.json still fails --check without invoking Node.
    contract["actions"]["greet"]["description"] = "stale"
    contract_path.write_text(json.dumps(contract, indent=1) + "\n", encoding="utf-8")
    stale = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(GENERATE_SCRIPT), "--check", "--module-dir", str(module_dir)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env=_env_without_node(),
    )
    assert stale.returncode == 1
    assert "contract.json" in stale.stdout


def test_backend_only_data_source_generates_without_node_or_ts_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module_dir = tmp_path / "custom_feed"
    (module_dir / "backend").mkdir(parents=True)
    (module_dir / "backend" / "__init__.py").write_text("", encoding="utf-8")
    (module_dir / "talyx.module.json").write_text(
        json.dumps(
            {
                "manifestVersion": 5,
                "id": "custom_feed",
                "name": "Custom Feed",
                "version": "0.1.0",
                "entries": {"backend": "backend.entry"},
                "requires": {"market": {}},
                "provides": {
                    "market.data_source": [
                        {
                            "id": "custom_feed",
                            "descriptor": {
                                "name": "Custom Feed",
                                "sourceIds": ["custom_feed"],
                                "kinds": ["bars"],
                                "assetClasses": ["crypto"],
                                "credentials": "required",
                                "paid": False,
                                "supports": ["catalog", "history", "configure"],
                            },
                        }
                    ]
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (module_dir / "backend" / "entry.py").write_text(
        'from talyx_sdk.declare import Module\nmodule = Module("custom_feed")\n',
        encoding="utf-8",
    )

    def _forbid_typescript(*args, **kwargs):
        raise AssertionError("TypeScript/Node generation must not run for third-party modules")

    monkeypatch.setattr(contract_generate, "typescript", _forbid_typescript)
    monkeypatch.setattr(sys, "path", list(sys.path))
    try:
        generated = contract_generate.outputs(directories=[module_dir])
    finally:
        for name in list(sys.modules):
            if name == "custom_feed" or name.startswith("custom_feed."):
                sys.modules.pop(name, None)

    assert set(generated) == {
        module_dir.resolve() / "public" / "contract.json",
        module_dir.resolve() / "public" / "python" / "client.py",
    }
    contract = json.loads(generated[module_dir.resolve() / "public" / "contract.json"])
    assert contract["module"] == "custom_feed"
    assert contract["actions"] == {}


def test_sdk_sources_lists_and_reads_developer_guide_first() -> None:
    docs = sdk_sources.documentation()
    assert docs[0] == {
        "name": "Module development guide",
        "source": {"kind": "contribution", "providerId": "developer:talyx-sdk", "sourceKey": "guide"},
    }

    loaded = asyncio.run(sdk_sources.read({"sourceKey": "guide"}))
    assert loaded["sourceKey"] == "guide"
    assert loaded["name"] == "developer-guide.md"
    assert loaded["language"] == "markdown"
    assert loaded["readOnly"] is True
    assert loaded["content"].startswith("# TALYX Module Development Guide")

    # Public-safety invariants for docs/developer-guide.md.
    text = loaded["content"]
    assert not re.search(r"[\u4e00-\u9fff]", text), "developer-guide.md must be English-only"
    for forbidden in ("docs/process/", "docs/work/", "AGENTS.md"):
        assert forbidden not in text, f"developer-guide.md must not reference internal artifact {forbidden!r}"
    assert not re.search(r"(?i)\b[a-z]:\\", text), "developer-guide.md must not include local drive paths"


def test_template_instructions_cover_data_source_secrets_and_node_free_reload() -> None:
    generated = templates.files("my_feed", "My Feed")
    agents_md = generated["AGENTS.md"]
    assert agents_md.index("Use in TALYX") < agents_md.index("Reload")
    assert "Node.js" in agents_md
    assert "market.data_source" in agents_md
    assert "catalog" in agents_md
    assert "set_secret" in agents_md
    assert "secret_configured" in agents_md


def test_guide_market_data_source_shapes_validate_against_market_models() -> None:
    from modules.market.backend.models.actions import (
        SourceCatalogOutput,
        SourceConfigureOutput,
        SourceDescriptor,
    )
    from modules.market.backend.models.operations import SourceCoverage
    from modules.market.backend.models.sources import SourceHistoryOutput
    from vocabulary.instruments import MarketInstrument

    descriptor = SourceDescriptor.model_validate(
        {
            "name": "AssetFeed",
            "sourceIds": ["assetfeed"],
            "kinds": ["bars"],
            "assetClasses": ["crypto"],
            "credentials": "required",
            "paid": False,
            "supports": ["catalog", "history", "configure"],
            "settings": [
                {
                    "name": "apiKey",
                    "label": "API key",
                    "type": "string",
                    "secret": True,
                    "required": True,
                }
            ],
        }
    )
    assert descriptor.sourceIds == ["assetfeed"]

    coverage = SourceCoverage.model_validate(
        {
            "rows": [
                {
                    "scope": {
                        "venues": ["assetfeed"],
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
    )
    assert coverage.concurrency == 2

    contract_fields = {
        "venueId": "assetfeed",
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
    }
    catalog = SourceCatalogOutput.model_validate(
        {"candidates": [{"type": "contract", "instrument": contract_fields}], "nextCursor": None}
    )
    assert len(catalog.candidates) == 1
    instrument = MarketInstrument.from_wire({**contract_fields, "identityVersion": 1, "instrumentId": None})
    assert instrument.venueId == "assetfeed"
    assert instrument.symbol == "BTC"
    assert instrument.instrumentId is not None and instrument.instrumentId.startswith("vi1_")

    history = SourceHistoryOutput.model_validate(
        {
            "columns": {
                "time": ["1704067200000000000"],
                "closeTime": ["1704153600000000000"],
                "open": ["42280"],
                "high": ["44180"],
                "low": ["42180"],
                "close": ["44167"],
                "volume": ["1234.5"],
            },
            "next": None,
            "emptyReason": None,
        }
    )
    assert history.emptyReason is None
    assert SourceConfigureOutput.model_validate({"keyConfigured": True}).keyConfigured is True


def test_installer_update_payload_includes_developer_guide(tmp_path: Path) -> None:
    app = tmp_path / "app"
    files = {
        ".venv/Lib/site-packages/host/app.py": "host",
        ".venv/Lib/site-packages/talyx_sdk/__init__.py": "sdk",
        ".venv/Lib/site-packages/talyx-0.3.5.dist-info/RECORD": "host/app.py,sha256=x,4\ntalyx_sdk/__init__.py,sha256=y,3\n",
        "docs/developer-guide.md": "# TALYX Module Development Guide\n",
        "dependencies.json": "{}",
    }
    for rel, content in files.items():
        target = app / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    update = tmp_path / "update"
    installer_build.program(app, update)
    assert (update / "docs" / "developer-guide.md").is_file()
