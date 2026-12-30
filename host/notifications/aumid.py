"""Windows AppUserModelID registration for TALYX desktop and toast notifications."""

from __future__ import annotations

import sys
from pathlib import Path

if sys.platform == "win32":
    import winreg
else:
    winreg = None

APP_USER_MODEL_ID = "TALYX-Fork.Desktop"
APP_DISPLAY_NAME = "TALYX-Fork"
ICON_BACKGROUND_COLOR = "FF050506"
DEFAULT_ICON_PATH = Path(__file__).resolve().parents[2] / "desktop" / "assets" / "talyx.ico"
AUMID_REGISTRY_ROOT = r"Software\Classes\AppUserModelId"

__all__ = [
    "APP_DISPLAY_NAME",
    "APP_USER_MODEL_ID",
    "AUMID_REGISTRY_ROOT",
    "DEFAULT_ICON_PATH",
    "ICON_BACKGROUND_COLOR",
    "aumid_registry_subkey",
    "ensure_aumid_registered",
    "unregister_aumid",
]


def aumid_registry_subkey(aumid: str = APP_USER_MODEL_ID) -> str:
    return rf"{AUMID_REGISTRY_ROOT}\{aumid}"


def ensure_aumid_registered(
    icon_path: Path | None = None,
    *,
    aumid: str = APP_USER_MODEL_ID,
    display_name: str = APP_DISPLAY_NAME,
) -> bool:
    """Register the per-user AppUserModelId key in HKCU so Windows shows TALYX's identity and activates toast clicks."""
    if sys.platform != "win32" or winreg is None:
        return False
    resolved_icon = (icon_path if icon_path is not None else DEFAULT_ICON_PATH).resolve()
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, aumid_registry_subkey(aumid)) as key:
        winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, display_name)
        winreg.SetValueEx(key, "IconBackgroundColor", 0, winreg.REG_SZ, ICON_BACKGROUND_COLOR)
        if resolved_icon.is_file():
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(resolved_icon))
    return True


def unregister_aumid(*, aumid: str = APP_USER_MODEL_ID) -> bool:
    """Remove the per-user AppUserModelId key from HKCU (idempotent when already absent)."""
    if sys.platform != "win32" or winreg is None:
        return False
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, aumid_registry_subkey(aumid))
    except FileNotFoundError:
        return False
    return True
