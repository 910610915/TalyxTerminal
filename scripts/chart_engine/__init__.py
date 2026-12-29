"""Line-ending-preserving verification helpers for PyneCore wheel patches."""
from __future__ import annotations

import hashlib
from collections.abc import Mapping


def detect_eol(raw: bytes) -> str:
    """Return ``'\\r\\n'`` when ``raw`` uses CRLF line endings, otherwise ``'\\n'``."""
    return "\r\n" if b"\r\n" in raw else "\n"


def verify_and_decode(raw: bytes, expected_sha256: Mapping[str, str], label: str) -> tuple[str, str]:
    """Verify ``raw`` against exact per-EOL SHA-256 digests and return ``(lf_source, eol)``."""
    digest = hashlib.sha256(raw).hexdigest()
    for eol, expected in expected_sha256.items():
        if digest == expected:
            text = raw.decode("utf-8")
            return (text.replace("\r\n", "\n") if eol == "\r\n" else text), eol
    raise ValueError(f"The {label} identity differs")


def encode_with_eol(source: str, eol: str) -> bytes:
    """Encode an LF-normalized source string using the preserved target line ending ``eol``."""
    normalized = source.replace("\r\n", "\n")
    if eol == "\r\n":
        return normalized.replace("\n", "\r\n").encode("utf-8")
    if eol == "\n":
        return normalized.encode("utf-8")
    raise ValueError(f"Unsupported line ending: {eol!r}")
