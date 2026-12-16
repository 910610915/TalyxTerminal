"""Modules' secrets (API keys) in Windows Credential Manager, one namespace per data root and module.

Values never reach logs, errors or files. The same key name under another data root is another secret.
"""

from __future__ import annotations

import ctypes
import hashlib
import re
import sys
import threading
from collections.abc import Iterable
from pathlib import Path

from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

MAX_BYTES = 2560
NOT_FOUND = 1168
MIN_REDACT_SECRET_LEN = 6

_AUTH_HEADER_RE = re.compile(
    r"(Authorization[\"']?\s*:\s*[\"']?(?:Bearer|Basic|Token)\s+)[^\s'\",;}{]+",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(\bBearer\s+)[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE)
_URL_CREDENTIALS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@")
_KEY_VALUE_SECRET_RE = re.compile(
    r"((?:api[_-]?key|secret[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|"
    r"client[_-]?secret|password|passwd|token)[\"']?\s*[:=]\s*[\"']?)([^\s\"',;}{&]{6,})([\"']?)",
    re.IGNORECASE,
)
_KNOWN_TOKEN_PREFIX_RE = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")


def redact_text(text: str, secret_values: Iterable[str] = ()) -> str:
    """Mask known stored secrets (length >= 6) and common auth/token/proxy credential patterns."""
    result = text
    candidates = sorted(
        {value for value in secret_values if isinstance(value, str) and len(value) >= MIN_REDACT_SECRET_LEN},
        key=len,
        reverse=True,
    )
    for secret in candidates:
        if secret in result:
            result = result.replace(secret, "[REDACTED]")
    result = _URL_CREDENTIALS_RE.sub(r"\1[REDACTED]:[REDACTED]@", result)
    result = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", result)
    result = _BEARER_RE.sub(r"\1[REDACTED]", result)
    result = _KEY_VALUE_SECRET_RE.sub(r"\1[REDACTED]\3", result)
    result = _KNOWN_TOKEN_PREFIX_RE.sub("[REDACTED]", result)
    return result


class MemorySecrets:
    """For tests and machines without Credential Manager: kept in memory only."""

    def __init__(self):
        self.values: dict[str, str] = {}

    def read(self, target: str) -> str | None:
        return self.values.get(target)

    def write(self, target: str, value: str | None) -> None:
        if value is None:
            self.values.pop(target, None)
        else:
            self.values[target] = value


class CredentialSecrets:
    def __init__(self):
        from ctypes import wintypes

        class Credential(ctypes.Structure):
            _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                        ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                        ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                        ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD),
                        ("Attributes", ctypes.c_void_p), ("TargetAlias", wintypes.LPWSTR),
                        ("UserName", wintypes.LPWSTR)]

        self.Credential = Credential
        self.api = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        self.api.CredWriteW.argtypes = (ctypes.POINTER(Credential), wintypes.DWORD)
        self.api.CredReadW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                       ctypes.POINTER(ctypes.POINTER(Credential)))
        self.api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
        self.api.CredFree.argtypes = (ctypes.c_void_p,)

    def read(self, target: str) -> str | None:
        pointer = ctypes.POINTER(self.Credential)()
        if not self.api.CredReadW(target, 1, 0, ctypes.byref(pointer)):
            if ctypes.get_last_error() == NOT_FOUND:
                return None
            raise ContractError("secret_store_failed", t("Windows Credential Manager could not be read"))
        try:
            item = pointer.contents
            return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8")
        finally:
            self.api.CredFree(pointer)

    def write(self, target: str, value: str | None) -> None:
        if value is None:
            if not self.api.CredDeleteW(target, 1, 0) and ctypes.get_last_error() != NOT_FOUND:
                raise ContractError("secret_store_failed", t("Windows Credential Manager could not delete the key"))
            return
        blob = value.encode("utf-8")
        if not blob or len(blob) > MAX_BYTES:
            raise ContractError("invalid_input", t("A secret is 1 to {MAX_BYTES} bytes", MAX_BYTES=MAX_BYTES))
        buffer = ctypes.create_string_buffer(blob)
        item = self.Credential()
        item.Type, item.TargetName, item.Persist, item.UserName = 1, target, 2, "TALYX"
        item.CredentialBlobSize = len(blob)
        item.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        if not self.api.CredWriteW(ctypes.byref(item), 0):
            raise ContractError("secret_store_failed", t("Windows Credential Manager could not store the key"))


class Secrets:
    def __init__(self, data_root: Path, store=None):
        self.prefix = "TALYX/" + hashlib.sha256(str(data_root.resolve()).lower().encode()).hexdigest()[:12]
        self.store = store if store is not None else CredentialSecrets() if sys.platform == "win32" \
            else MemorySecrets()
        self._lock = threading.Lock()
        self._known: dict[str, dict[str, str]] = {}

    def target(self, module: str, key: str) -> str:
        return f"{self.prefix}/{module}/{key}"

    def _remember(self, module: str, key: str, value: str | None) -> None:
        with self._lock:
            bucket = self._known.setdefault(module, {})
            if value is None or not value:
                bucket.pop(key, None)
            else:
                bucket[key] = value

    def known_values(self, *modules: str, min_length: int = MIN_REDACT_SECRET_LEN) -> list[str]:
        with self._lock:
            values = [
                value
                for module in modules
                for value in self._known.get(module, {}).values()
                if len(value) >= min_length
            ]
        return sorted(set(values), key=len, reverse=True)

    def read(self, module: str, key: str) -> str | None:
        value = self.store.read(self.target(module, key))
        self._remember(module, key, value)
        return value

    def write(self, module: str, key: str, value: str | None) -> None:
        self.store.write(self.target(module, key), value)
        self._remember(module, key, value)
