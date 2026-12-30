"""Unit tests for macOS KeychainVaultSecrets and platform secret store selection."""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest
from talyx_sdk.errors import ContractError

from host import secrets as secrets_mod
from host.secrets import MAX_BYTES, KeychainVaultSecrets, MemorySecrets, Secrets


class _FakeSecurityKeychain:
    """In-memory stub simulating macOS direct ``find-generic-password`` and interactive ``-i`` ``add-generic-password``."""

    def __init__(
        self,
        *,
        locked: bool = False,
        missing_keychain: bool = False,
        fail_store: bool = False,
        locale: str = "en-US",
        on_add_hook=None,
    ):
        self.locked = locked
        self.missing_keychain = missing_keychain
        self.fail_store = fail_store
        self.locale = locale
        self.on_add_hook = on_add_hook
        self.items: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[list[str], str]] = []

    def _msg(self, key: str) -> str:
        zh = self.locale == "zh-CN"
        table = {
            "not_found": (
                "security: SecKeychainSearchCopyNext: 在钥匙串中找不到所指定的项目。\n"
                if zh
                else "security: SecKeychainSearchCopyNext: The specified item could not be found in the keychain.\n"
            ),
            "no_keychain": (
                "security: SecKeychainSearchCopyNext: 找不到所指定的钥匙串。\n"
                if zh
                else "security: SecKeychainSearchCopyNext: The specified keychain could not be found.\n"
            ),
            "locked": (
                "security: SecKeychainSearchCopyNext: 不允许用户交互。\n"
                if zh
                else "security: SecKeychainSearchCopyNext: User interaction is not allowed.\n"
            ),
            "exists": (
                "security: SecKeychainItemCreateFromContent: 该指定项目已存在于钥匙串中。\n"
                if zh
                else "security: SecKeychainItemCreateFromContent: The specified item already exists in the keychain.\n"
            ),
        }
        return table[key]

    def __call__(self, argv: list[str], stdin_text: str) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(argv), stdin_text))
        if len(argv) >= 2 and argv[:2] == ["/usr/bin/security", "find-generic-password"]:
            assert stdin_text == ""
            assert "-w" in argv
            s_idx = argv.index("-s")
            a_idx = argv.index("-a")
            svc, acct = argv[s_idx + 1], argv[a_idx + 1]
            if self.locked:
                return subprocess.CompletedProcess(argv, 36, stdout="", stderr=self._msg("locked"))
            if self.missing_keychain:
                return subprocess.CompletedProcess(argv, 50, stdout="", stderr=self._msg("no_keychain"))
            val = self.items.get((svc, acct))
            if val is None:
                return subprocess.CompletedProcess(argv, 44, stdout="", stderr=self._msg("not_found"))
            return subprocess.CompletedProcess(argv, 0, stdout=f"{val}\n", stderr="")

        if argv == ["/usr/bin/security", "-i"]:
            line = stdin_text.strip()
            assert line.startswith("add-generic-password "), f"Expected add-generic-password in -i mode, got {line!r}"
            if self.locked:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr=self._msg("locked"))
            if self.missing_keychain or self.fail_store:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr=self._msg("no_keychain"))
            m_s = re.search(r"-s\s+(\S+)", line)
            m_a = re.search(r"-a\s+(\S+)", line)
            m_w = re.search(r"-w\s+(\S+)", line)
            assert m_s and m_a and m_w
            key = (m_s.group(1), m_a.group(1))
            if self.on_add_hook is not None:
                self.on_add_hook(self, key)
            if key in self.items:
                return subprocess.CompletedProcess(argv, 0, stdout="", stderr=self._msg("exists"))
            self.items[key] = m_w.group(1)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        raise AssertionError(f"Unexpected security invocation: argv={argv!r}, stdin={stdin_text!r}")


def test_keychain_vault_aes256_gcm_round_trip_stdin_only_and_no_plaintext(tmp_path: Path, monkeypatch):
    kc = _FakeSecurityKeychain()
    open_modes: list[int] = []
    real_open = os.open

    def spy_open(path, flags, mode=0o777, *args, **kwargs):
        if "secrets.enc" in str(path):
            open_modes.append(mode)
            assert flags & os.O_EXCL
            assert flags & os.O_CREAT
        return real_open(path, flags, mode, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)

    vault = KeychainVaultSecrets(tmp_path, security_runner=kc)
    assert vault.service == f"TALYX.MasterKey.{vault.hash12}"
    assert len(vault.hash12) == 12
    assert vault.vault_path == tmp_path.resolve() / "platform" / "secrets.enc"

    # Empty vault read does not spawn security and returns None.
    assert vault.read("TALYX/demo/api_key") is None
    assert kc.calls == []

    secret_val = "demo-vault-secret-value-99887766"
    vault.write("TALYX/demo/api_key", secret_val)
    vault.write("TALYX/demo/unicode", "密钥-αβγ-🔐")

    # Initial read used direct find-generic-password (no -i, no secrets in argv);
    # initial add used /usr/bin/security -i with the 64-hex master key on stdin only.
    assert len(kc.calls) == 2
    assert kc.calls[0][0] == [
        "/usr/bin/security",
        "find-generic-password",
        "-s",
        vault.service,
        "-a",
        "TALYX",
        "-w",
    ]
    assert kc.calls[1][0] == ["/usr/bin/security", "-i"]
    stored_hex = kc.items[(vault.service, "TALYX")]
    assert re.fullmatch(r"[0-9a-f]{64}", stored_hex) is not None
    for argv, _stdin in kc.calls:
        joined = " ".join(argv)
        assert secret_val not in joined
        assert stored_hex not in joined

    # Vault file exists, was created with mode 0o600, has no plaintext secret or target names, and leaves no .tmp files.
    assert vault.vault_path.is_file()
    assert open_modes and all(m == 0o600 for m in open_modes)
    if os.name != "nt":
        assert stat.S_IMODE(vault.vault_path.stat().st_mode) == 0o600
    raw_bytes = vault.vault_path.read_bytes()
    assert secret_val.encode("utf-8") not in raw_bytes
    assert b"api_key" not in raw_bytes
    assert "密钥".encode() not in raw_bytes
    assert list(vault.vault_path.parent.glob("*.tmp")) == []

    # Fresh instance reads back decrypted entries via direct find-generic-password.
    vault2 = KeychainVaultSecrets(tmp_path, security_runner=kc)
    assert vault2.read("TALYX/demo/api_key") == secret_val
    assert vault2.read("TALYX/demo/unicode") == "密钥-αβγ-🔐"
    assert vault2.read("TALYX/demo/missing") is None

    # Delete removes entry and leaves sibling entry intact.
    vault2.write("TALYX/demo/api_key", None)
    vault3 = KeychainVaultSecrets(tmp_path, security_runner=kc)
    assert vault3.read("TALYX/demo/api_key") is None
    assert vault3.read("TALYX/demo/unicode") == "密钥-αβγ-🔐"


def test_keychain_vault_distinguishes_exit_44_vs_50_vs_36_and_handles_zh_cn_and_race(tmp_path: Path):
    # 1. zh-CN macOS: direct find-generic-password returns exit 44 with Chinese stderr -> treated as not found,
    # creates master key cleanly and round-trips secrets.
    zh_kc = _FakeSecurityKeychain(locale="zh-CN")
    zh_vault = KeychainVaultSecrets(tmp_path / "zh", security_runner=zh_kc)
    zh_vault.write("k", "zh-secret-value")
    assert KeychainVaultSecrets(tmp_path / "zh", security_runner=zh_kc).read("k") == "zh-secret-value"

    # 2. Missing keychain (exit 50) MUST raise secret_store_failed (never conflated with item-not-found exit 44).
    missing_kc = _FakeSecurityKeychain(missing_keychain=True, locale="zh-CN")
    v_missing = KeychainVaultSecrets(tmp_path / "missing-kc", security_runner=missing_kc)
    with pytest.raises(ContractError) as exc_50:
        v_missing.write("k", "secret")
    assert exc_50.value.code == "secret_store_failed"
    assert len(missing_kc.calls) == 1  # aborted on read exit 50, never tried add-generic-password

    # 3. Locked keychain (exit 36) MUST raise secret_store_failed.
    locked_kc = _FakeSecurityKeychain(locked=True, locale="zh-CN")
    v_locked = KeychainVaultSecrets(tmp_path / "locked-kc", security_runner=locked_kc)
    with pytest.raises(ContractError) as exc_36:
        v_locked.write("k", "secret")
    assert exc_36.value.code == "secret_store_failed"

    # 4. Concurrent create race on zh-CN macOS: peer inserts master key right before our add-generic-password.
    winner_hex = "a" * 64

    def inject_peer_key(stub: _FakeSecurityKeychain, key: tuple[str, str]) -> None:
        stub.items[key] = winner_hex

    race_kc = _FakeSecurityKeychain(locale="zh-CN", on_add_hook=inject_peer_key)
    race_vault = KeychainVaultSecrets(tmp_path / "race", security_runner=race_kc)
    race_vault.write("k", "race-secret")
    assert race_kc.items[(race_vault.service, "TALYX")] == winner_hex
    # Another reader using the winner's key decrypts the vault cleanly.
    race_kc.on_add_hook = None
    assert KeychainVaultSecrets(tmp_path / "race", security_runner=race_kc).read("k") == "race-secret"

    # 5. add-generic-password error when item still does not exist (exit 44 on re-read) fails closed.
    fail_add_kc = _FakeSecurityKeychain(fail_store=True, locale="zh-CN")
    v_fail_add = KeychainVaultSecrets(tmp_path / "fail-add", security_runner=fail_add_kc)
    with pytest.raises(ContractError) as exc_add:
        v_fail_add.write("k", "secret")
    assert exc_add.value.code == "secret_store_failed"


def test_keychain_vault_enforces_byte_length_bounds(tmp_path: Path):
    kc = _FakeSecurityKeychain()
    vault = KeychainVaultSecrets(tmp_path, security_runner=kc)

    with pytest.raises(ContractError) as empty_exc:
        vault.write("k", "")
    assert empty_exc.value.code == "invalid_input"

    # Exactly MAX_BYTES UTF-8 bytes succeeds.
    vault.write("max", "a" * MAX_BYTES)
    assert vault.read("max") == "a" * MAX_BYTES

    # MAX_BYTES + 1 bytes fails (both ASCII and multi-byte UTF-8).
    with pytest.raises(ContractError) as over_ascii:
        vault.write("over", "a" * (MAX_BYTES + 1))
    assert over_ascii.value.code == "invalid_input"

    # Each Chinese character is 3 UTF-8 bytes -> 854 * 3 = 2562 > 2560.
    with pytest.raises(ContractError) as over_utf8:
        vault.write("over_utf8", "密" * 854)
    assert over_utf8.value.code == "invalid_input"


def test_keychain_vault_locked_corrupted_and_missing_master_key_fail_closed(tmp_path: Path):
    # 1. Locked keychain on write -> ContractError("secret_store_failed")
    locked_kc = _FakeSecurityKeychain(locked=True)
    vault_locked = KeychainVaultSecrets(tmp_path / "locked", security_runner=locked_kc)
    with pytest.raises(ContractError) as exc:
        vault_locked.write("k", "secret-value")
    assert exc.value.code == "secret_store_failed"

    # 2. Subprocess OSError / TimeoutExpired -> ContractError("secret_store_failed")
    def os_error_runner(_argv, _stdin):
        raise OSError("security binary missing")

    vault_err = KeychainVaultSecrets(tmp_path / "err", security_runner=os_error_runner)
    with pytest.raises(ContractError) as exc_os:
        vault_err.write("k", "secret-value")
    assert exc_os.value.code == "secret_store_failed"

    def timeout_runner(argv, _stdin):
        raise subprocess.TimeoutExpired(argv, 15.0)

    vault_timeout = KeychainVaultSecrets(tmp_path / "timeout", security_runner=timeout_runner)
    with pytest.raises(ContractError) as exc_to:
        vault_timeout.write("k", "secret-value")
    assert exc_to.value.code == "secret_store_failed"

    # 3. Existing vault with locked keychain on read -> secret_store_failed
    kc = _FakeSecurityKeychain()
    root = tmp_path / "existing"
    v = KeychainVaultSecrets(root, security_runner=kc)
    v.write("k", "persisted-value")

    kc.locked = True
    v_locked_read = KeychainVaultSecrets(root, security_runner=kc)
    with pytest.raises(ContractError) as exc_read:
        v_locked_read.read("k")
    assert exc_read.value.code == "secret_store_failed"

    # 4. Existing vault with missing master key refuses to silently wipe/overwrite on write
    empty_kc = _FakeSecurityKeychain()
    v_missing_key = KeychainVaultSecrets(root, security_runner=empty_kc)
    with pytest.raises(ContractError) as exc_missing:
        v_missing_key.write("k2", "should-not-wipe")
    assert exc_missing.value.code == "secret_store_failed"
    assert empty_kc.items == {}

    # 5. Tampered ciphertext fails AES-GCM authentication with secret_store_failed
    kc.locked = False
    raw = bytearray(v.vault_path.read_bytes())
    raw[-1] ^= 0xFF
    v.vault_path.write_bytes(bytes(raw))
    v_tampered = KeychainVaultSecrets(root, security_runner=kc)
    with pytest.raises(ContractError) as exc_tampered:
        v_tampered.read("k")
    assert exc_tampered.value.code == "secret_store_failed"


def test_default_secret_store_selects_keychain_vault_on_darwin(tmp_path: Path, monkeypatch):
    real_factory = getattr(secrets_mod, "_real_default_secret_store", secrets_mod._default_secret_store)
    monkeypatch.setattr(secrets_mod.sys, "platform", "darwin")
    store = real_factory(tmp_path)
    assert isinstance(store, KeychainVaultSecrets)
    assert store.vault_path == tmp_path.resolve() / "platform" / "secrets.enc"

    monkeypatch.setattr(secrets_mod.sys, "platform", "linux")
    assert isinstance(real_factory(tmp_path), MemorySecrets)


def test_secrets_wrapper_tracks_known_values_with_keychain_vault(tmp_path: Path):
    kc = _FakeSecurityKeychain()
    vault = KeychainVaultSecrets(tmp_path, security_runner=kc)
    sec = Secrets(tmp_path, store=vault)
    sec.write("demo", "api_key", "secret-token-123456")
    assert sec.read("demo", "api_key") == "secret-token-123456"
    assert "secret-token-123456" in sec.known_values("demo")
    sec.write("demo", "api_key", None)
    assert sec.read("demo", "api_key") is None
    assert sec.known_values("demo") == []
