"""Standard 8: settings in two layers (rules tested directly, no platform)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from talyx_sdk import i18n
from talyx_sdk.errors import ContractError

from host.settings import Settings

PLATFORM_ZH_CN = Path(__file__).resolve().parents[2] / "host/locales/zh-CN.json"

DECLARED = {
    "color": {"title": "Color", "description": "", "globalOnly": False, "schema": {"type": "string"}, "default": "A"},
    "apiKey": {"title": "Key", "description": "", "globalOnly": True, "schema": {"type": "string"}, "default": ""},
    "duration": {"title": "Sound duration (seconds)", "description": "", "globalOnly": False,
                 "schema": {"type": "integer", "minimum": 0, "maximum": 60}, "default": 0},
    "sensitivity": {"title": "Wheel zoom sensitivity", "description": "", "globalOnly": False,
                    "schema": {"type": "number", "minimum": 0.1, "maximum": 3.0}, "default": 1.0},
    "minOnly": {"title": "Min only", "description": "", "globalOnly": False,
                "schema": {"type": "integer", "minimum": 1}, "default": 1},
    "maxOnly": {"title": "Max only", "description": "", "globalOnly": False,
                "schema": {"type": "integer", "maximum": 10}, "default": 5},
    "exclusive": {"title": "Exclusive", "description": "", "globalOnly": False,
                  "schema": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 10}, "default": 1},
    "stepped": {"title": "Stepped", "description": "", "globalOnly": False,
                "schema": {"type": "integer", "minimum": 0, "maximum": 60, "multipleOf": 5}, "default": 0},
    "decimalStepped": {"title": "Decimal stepped", "description": "", "globalOnly": False,
                       "schema": {"type": "number", "minimum": 0, "maximum": 10, "multipleOf": 0.1}, "default": 0.0},
    "mode": {"title": "Mode", "description": "", "globalOnly": False,
             "schema": {"type": "string", "enum": ["green-up", "red-up"]}, "default": "green-up"},
    "label": {"title": "Label", "description": "", "globalOnly": False,
              "schema": {"type": "string", "minLength": 1, "maxLength": 5}, "default": "ok"},
    "hex": {"title": "Hex", "description": "", "globalOnly": False,
            "schema": {"anyOf": [{"type": "string", "pattern": "^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$"}, {"type": "null"}]},
            "default": None},
}


def settings(tmp_path) -> Settings:
    return Settings(tmp_path / "settings.json", lambda module: (DECLARED, {}), lambda ws: ws in {"W1", "W2"})


def run(coroutine):
    return asyncio.run(coroutine)


def value(store, workspace):
    return store.read("echo", workspace, ["color"])["values"]["color"]["value"]


def test_a_workspace_follows_global_until_it_sets_its_own(tmp_path):
    store = settings(tmp_path)
    run(store.write("echo", "global", {"color": "A"}))
    run(store.write("echo", "W2", {"color": "B"}))
    assert (value(store, "W1"), value(store, "W2")) == ("A", "B")
    run(store.write("echo", "global", {"color": "C"}))
    assert (value(store, "W1"), value(store, "W2")) == ("C", "B")
    run(store.reset("echo", "W2", ["color"]))
    assert value(store, "W2") == "C"
    assert settings(tmp_path).read("echo", "W1", ["color"])["values"]["color"]["source"] == "global"  # persisted


def test_a_global_only_setting_cannot_be_set_for_a_workspace(tmp_path):
    store = settings(tmp_path)
    with pytest.raises(ContractError) as error:
        run(store.write("echo", "W1", {"apiKey": "x"}))
    assert error.value.code == "permission_denied"
    run(store.write("echo", "global", {"apiKey": "x"}))
    assert store.read("echo", "W1", ["apiKey"])["values"]["apiKey"] == {"value": "x", "source": "global",
                                                                         "globalOnly": True}


def test_a_read_names_its_workspace_or_global(tmp_path):
    store = settings(tmp_path)
    for workspace in (None, "", "W9"):
        with pytest.raises((ContractError, TypeError)):
            store.read("echo", workspace, ["color"])


def test_values_are_checked_against_the_declaration(tmp_path):
    with pytest.raises(ContractError) as error:
        run(settings(tmp_path).write("echo", "global", {"color": 3}))
    assert error.value.code == "invalid_input"


def test_the_platform_refuses_a_settings_read_without_workspace(tmp_path):
    from pydantic import ValidationError

    from host.platform.declarations import SettingsRead
    with pytest.raises(ValidationError):
        SettingsRead.model_validate({"module": "echo", "keys": ["color"]})


def test_general_settings_are_the_platforms_declared_two_layer_settings(tmp_path):
    """Market colors follow global unless a workspace sets its own; sign-in startup and keep-awake are bound to this
    machine, so only global."""
    from talyx_sdk.contract import build

    from host.platform.declarations import module

    contract = build(module)
    store = Settings(tmp_path / "settings.json", lambda owner: (contract["settings"], contract["$defs"]),
                     lambda ws: ws in {"W1", "W2"})
    run(store.write("platform", "global", {"upColor": "red-up"}))
    run(store.write("platform", "W2", {"upColor": "green-up"}))
    colors = {ws: store.read("platform", ws, ["upColor"])["values"]["upColor"]["value"] for ws in ("W1", "W2")}
    assert colors == {"W1": "red-up", "W2": "green-up"}
    for key in ("launchOnLogin", "keepAwakeWhileWatching"):
        with pytest.raises(ContractError) as error:
            run(store.write("platform", "W1", {key: True}))
        assert error.value.code == "permission_denied"
    with pytest.raises(ContractError):
        run(store.write("platform", "global", {"upColor": "blue-up"}))


def test_numeric_setting_boundaries_accept_valid_and_reject_invalid(tmp_path):
    store = settings(tmp_path)

    # Valid inclusive and decimal boundaries persist cleanly.
    for val in (0, 60):
        run(store.write("echo", "global", {"duration": val}))
        assert store.read("echo", "global", ["duration"])["values"]["duration"]["value"] == val
    for val in (0.1, 1.25, 3.0):
        run(store.write("echo", "global", {"sensitivity": val}))
        assert store.read("echo", "global", ["sensitivity"])["values"]["sensitivity"]["value"] == val
    run(store.write("echo", "global", {"exclusive": 0.01, "stepped": 15}))
    assert store.read("echo", "global", ["exclusive"])["values"]["exclusive"]["value"] == 0.01
    assert store.read("echo", "global", ["stepped"])["values"]["stepped"]["value"] == 15
    for val in (0.1, 0.3, 1.2, 9.9):
        run(store.write("echo", "global", {"decimalStepped": val}))
        assert store.read("echo", "global", ["decimalStepped"])["values"]["decimalStepped"]["value"] == val

    # Out-of-range and type failures return user-facing messages and leave stored values untouched.
    cases = [
        ("duration", -9, "Must be a whole number between 0 and 60."),
        ("duration", 61, "Must be a whole number between 0 and 60."),
        ("duration", 1.5, "Must be a whole number."),
        ("duration", True, "Must be a whole number."),
        ("sensitivity", 0.05, "Must be between 0.1 and 3."),
        ("sensitivity", 3.1, "Must be between 0.1 and 3."),
        ("minOnly", 0, "Must be at least 1."),
        ("maxOnly", 11, "Must be at most 10."),
        ("exclusive", 0, "Must be greater than 0."),
        ("exclusive", 10, "Must be less than 10."),
        ("stepped", 7, "Must be a multiple of 5."),
        ("decimalStepped", 1.25, "Must be a multiple of 0.1."),
        ("decimalStepped", 1e-10, "Must be a multiple of 0.1."),
        ("mode", "blue-up", "Must be one of: green-up, red-up."),
        ("label", "", "Cannot be empty."),
        ("label", "abcdef", "Must be at most 5 characters."),
        ("hex", "not-a-hex", "Value does not match the required format."),
        ("color", 3, "Must be text."),
    ]
    for key, bad_value, expected_message in cases:
        with pytest.raises(ContractError) as error:
            run(store.write("echo", "global", {key: bad_value}))
        assert error.value.code == "invalid_input"
        assert error.value.details == {"key": key}
        assert error.value.message == expected_message

    assert store.read("echo", "global", ["duration"])["values"]["duration"]["value"] == 60
    assert store.read("echo", "global", ["sensitivity"])["values"]["sensitivity"]["value"] == 3.0


def test_validation_errors_are_localized_in_zh_cn(tmp_path):
    store = settings(tmp_path)
    previous_language = i18n.language()
    try:
        i18n.configure({"zh-CN": PLATFORM_ZH_CN}, "zh-CN")
        cases = [
            ("duration", -9, "须为 0 至 60 之间的整数。"),
            ("duration", 1.5, "须为整数。"),
            ("sensitivity", 0.05, "须在 0.1 至 3 之间。"),
            ("minOnly", 0, "不能小于 1。"),
            ("maxOnly", 11, "不能大于 10。"),
            ("exclusive", 0, "须大于 0。"),
            ("exclusive", 10, "须小于 10。"),
            ("stepped", 7, "须为 5 的倍数。"),
            ("mode", "blue-up", "须为以下选项之一：green-up, red-up。"),
            ("label", "", "不能为空。"),
            ("label", "abcdef", "长度不能超过 5 个字符。"),
            ("hex", "bad", "格式不符合要求。"),
        ]
        for key, bad_value, expected_message in cases:
            with pytest.raises(ContractError) as error:
                run(store.write("echo", "global", {key: bad_value}))
            assert error.value.code == "invalid_input"
            assert error.value.message == expected_message
    finally:
        i18n.set_language(previous_language)
