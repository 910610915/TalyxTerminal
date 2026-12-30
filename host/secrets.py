"""Modules' secrets (API keys) in the OS credential store, one namespace per data root and module.

Values never reach logs, errors or plaintext files. The same key name under another data root is another secret.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from talyx_sdk.errors import ContractError
from talyx_sdk.i18n import t

MAX_BYTES = 2560
NOT_FOUND = 1168
MIN_REDACT_SECRET_LEN = 6
_VAULT_MAGIC = b"TXSV\x01"
_VAULT_NONCE_BYTES = 12
_MASTER_KEY_BYTES = 32
_MASTER_KEY_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_SECURITY_BIN = "/usr/bin/security"
_SECURITY_TIMEOUT_SECONDS = 15.0
_ERR_SEC_ITEM_NOT_FOUND = 44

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


def _data_root_hash12(data_root: Path) -> str:
    return hashlib.sha256(str(data_root.resolve()).lower().encode()).hexdigest()[:12]


def _validate_secret_value(value: str) -> bytes:
    blob = value.encode("utf-8")
    if not blob or len(blob) > MAX_BYTES:
        raise ContractError("invalid_input", t("A secret is 1 to {MAX_BYTES} bytes", MAX_BYTES=MAX_BYTES))
    return blob


def _run_security_command(argv: list[str], stdin_text: str) -> subprocess.CompletedProcess[str]:
    kwargs: dict = {
        "text": True,
        "capture_output": True,
        "timeout": _SECURITY_TIMEOUT_SECONDS,
        "check": False,
    }
    if stdin_text:
        kwargs["input"] = stdin_text
    else:
        kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.run(argv, **kwargs)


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
    """For tests and platforms without a system credential store: kept in memory only."""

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
            raise ContractError("secret_store_failed", t("The system credential store could not be read"))
        try:
            item = pointer.contents
            return ctypes.string_at(item.CredentialBlob, item.CredentialBlobSize).decode("utf-8")
        finally:
            self.api.CredFree(pointer)

    def write(self, target: str, value: str | None) -> None:
        if value is None:
            if not self.api.CredDeleteW(target, 1, 0) and ctypes.get_last_error() != NOT_FOUND:
                raise ContractError("secret_store_failed", t("The system credential store could not delete the key"))
            return
        blob = _validate_secret_value(value)
        buffer = ctypes.create_string_buffer(blob)
        item = self.Credential()
        item.Type, item.TargetName, item.Persist, item.UserName = 1, target, 2, "TALYX"
        item.CredentialBlobSize = len(blob)
        item.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
        if not self.api.CredWriteW(ctypes.byref(item), 0):
            raise ContractError("secret_store_failed", t("The system credential store could not store the key"))


class KeychainVaultSecrets:
    """macOS encrypted secret vault backed by one 32-byte master key in the login keychain.

    Reads use direct ``/usr/bin/security find-generic-password`` (no secrets in argv, language-independent
    OSStatus exit codes); writes use ``/usr/bin/security -i`` over stdin so the master key never appears in
    process argv. All module secrets are encrypted with AES-256-GCM in ``<dataDir>/platform/secrets.enc``.
    """

    def __init__(
        self,
        data_root: Path,
        *,
        security_runner: Callable[[list[str], str], subprocess.CompletedProcess[str]] | None = None,
    ):
        self.data_root = data_root.resolve()
        self.hash12 = _data_root_hash12(self.data_root)
        self.service = f"TALYX.MasterKey.{self.hash12}"
        self.user_name = "TALYX"
        self.vault_path = self.data_root / "platform" / "secrets.enc"
        self._runner = security_runner or _run_security_command
        self._lock = threading.Lock()
        self._master_key: bytes | None = None

    def _invoke_security_argv(
        self,
        argv: list[str],
        stdin_text: str,
        error_message: str,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._runner(argv, stdin_text)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContractError("secret_store_failed", error_message) from exc

    def _read_master_key_from_keychain(self) -> bytes | None:
        error_msg = t("The system credential store could not be read")
        result = self._invoke_security_argv(
            [_SECURITY_BIN, "find-generic-password", "-s", self.service, "-a", self.user_name, "-w"],
            "",
            error_msg,
        )
        if result.returncode == _ERR_SEC_ITEM_NOT_FOUND:
            return None
        if result.returncode != 0:
            raise ContractError("secret_store_failed", error_msg)
        raw_hex = (result.stdout or "").strip()
        if not _MASTER_KEY_HEX_RE.fullmatch(raw_hex):
            raise ContractError("secret_store_failed", error_msg)
        return bytes.fromhex(raw_hex)

    def _store_master_key_in_keychain(self, key: bytes) -> bytes:
        error_msg = t("The system credential store could not store the key")
        key_hex = key.hex()
        result = self._invoke_security_argv(
            [_SECURITY_BIN, "-i"],
            f"add-generic-password -s {self.service} -a {self.user_name} -w {key_hex} -T {_SECURITY_BIN}\n",
            error_msg,
        )
        if result.returncode != 0 or (result.stderr or "").strip():
            existing = self._read_master_key_from_keychain()
            if existing is not None:
                return existing
            raise ContractError("secret_store_failed", error_msg)
        return key

    def _ensure_master_key(self, *, create: bool) -> bytes | None:
        if self._master_key is not None:
            return self._master_key
        existing = self._read_master_key_from_keychain()
        if existing is not None:
            self._master_key = existing
            return existing
        if not create:
            return None
        if self.vault_path.exists():
            raise ContractError("secret_store_failed", t("The system credential store could not be read"))
        created = self._store_master_key_in_keychain(secrets.token_bytes(_MASTER_KEY_BYTES))
        self._master_key = created
        return created

    def _aad(self) -> bytes:
        return self.service.encode("utf-8")

    def _load_entries(self, key: bytes) -> dict[str, str]:
        if not self.vault_path.exists():
            return {}
        error_msg = t("The system credential store could not be read")
        try:
            raw = self.vault_path.read_bytes()
        except OSError as exc:
            raise ContractError("secret_store_failed", error_msg) from exc
        header_len = len(_VAULT_MAGIC) + _VAULT_NONCE_BYTES
        if len(raw) < header_len + 16 or not raw.startswith(_VAULT_MAGIC):
            raise ContractError("secret_store_failed", error_msg)
        nonce = raw[len(_VAULT_MAGIC):header_len]
        ciphertext = raw[header_len:]
        try:
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, self._aad())
            loaded = json.loads(plaintext.decode("utf-8"))
        except (InvalidTag, UnicodeDecodeError, ValueError) as exc:
            raise ContractError("secret_store_failed", error_msg) from exc
        if not isinstance(loaded, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in loaded.items()):
            raise ContractError("secret_store_failed", error_msg)
        return loaded

    def _save_entries(self, key: bytes, entries: dict[str, str], *, delete: bool) -> None:
        error_msg = (
            t("The system credential store could not delete the key")
            if delete
            else t("The system credential store could not store the key")
        )
        plaintext = json.dumps(entries, ensure_ascii=False, sort_keys=True).encode("utf-8")
        nonce = os.urandom(_VAULT_NONCE_BYTES)
        payload = _VAULT_MAGIC + nonce + AESGCM(key).encrypt(nonce, plaintext, self._aad())
        tmp_path = self.vault_path.parent / f".{self.vault_path.name}.{secrets.token_hex(8)}.tmp"
        try:
            self.vault_path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(tmp_path, flags, 0o600)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(fd, 0o600)
                view = memoryview(payload)
                written = 0
                while written < len(view):
                    written += os.write(fd, view[written:])
                os.fsync(fd)
            except BaseException:
                os.close(fd)
                raise
            os.close(fd)
            os.replace(tmp_path, self.vault_path)
        except OSError as exc:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise ContractError("secret_store_failed", error_msg) from exc
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
            raise

    def read(self, target: str) -> str | None:
        with self._lock:
            if not self.vault_path.exists():
                return None
            key = self._ensure_master_key(create=False)
            if key is None:
                raise ContractError("secret_store_failed", t("The system credential store could not be read"))
            return self._load_entries(key).get(target)

    def write(self, target: str, value: str | None) -> None:
        if value is not None:
            _validate_secret_value(value)
        with self._lock:
            if value is None:
                if not self.vault_path.exists():
                    return
                key = self._ensure_master_key(create=False)
                if key is None:
                    raise ContractError("secret_store_failed", t("The system credential store could not delete the key"))
                entries = self._load_entries(key)
                if target in entries:
                    del entries[target]
                    self._save_entries(key, entries, delete=True)
                return
            key = self._ensure_master_key(create=True)
            if key is None:
                raise ContractError("secret_store_failed", t("The system credential store could not store the key"))
            entries = self._load_entries(key)
            entries[target] = value
            self._save_entries(key, entries, delete=False)


def _default_secret_store(data_root: Path):
    if sys.platform == "win32":
        return CredentialSecrets()
    if sys.platform == "darwin":
        return KeychainVaultSecrets(data_root)
    return MemorySecrets()


class Secrets:
    def __init__(self, data_root: Path, store=None):
        self.prefix = "TALYX/" + _data_root_hash12(data_root)
        self.store = store if store is not None else _default_secret_store(data_root)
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
