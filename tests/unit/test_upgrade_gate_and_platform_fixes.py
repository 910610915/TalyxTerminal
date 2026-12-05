"""Unit tests for vocabulary BarColumns spread and Desktop.request_exit null-window guard."""

from __future__ import annotations

import json
import threading
from pathlib import Path

from jsonschema import Draft202012Validator

from host.desktop.app import Desktop
from vocabulary.python.types import BarColumns


def test_vocabulary_bar_columns_includes_spread():
    """vocabulary schema and pydantic BarColumns must accept spread in sync with market/models.py."""
    schema = json.loads((Path(__file__).resolve().parents[2] / "vocabulary" / "schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator({"$ref": "#/$defs/BarColumns", "$defs": schema["$defs"]})
    sample = {
        "time": ["1704153600000000000"],
        "closeTime": ["1704240000000000000"],
        "open": ["1.1000"],
        "high": ["1.1050"],
        "low": ["1.0950"],
        "close": ["1.1020"],
        "volume": ["100"],
        "spread": ["12"],
    }
    validator.validate(sample)
    parsed = BarColumns.model_validate(sample)
    assert parsed.spread is not None and len(parsed.spread) == 1
    assert parsed.spread[0].root == "12"

    # Optional/omitted spread remains valid for older payloads.
    sample_no_spread = {k: v for k, v in sample.items() if k != "spread"}
    validator.validate(sample_no_spread)
    assert BarColumns.model_validate(sample_no_spread).spread is None


def test_desktop_request_exit_handles_no_open_windows():
    """Desktop.request_exit must not raise AttributeError when open_interface() returns None."""
    desktop = object.__new__(Desktop)
    desktop.lock = threading.Lock()
    desktop.quitting = False
    desktop.previewing = False
    desktop.pending_exit = None
    desktop.start_in_tray = True
    desktop.pending_activate = False
    desktop.windows = []
    desktop.last_active = None
    desktop.exit_preview = lambda: {"workspaces": []}

    # Must complete cleanly without AttributeError on None.listening.
    desktop.request_exit()
    assert desktop.pending_exit is not None
    assert desktop.pending_activate is True
    assert desktop.previewing is False
