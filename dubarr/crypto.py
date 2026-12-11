"""Secret encryption at rest, standard library only.

Construction (encrypt-then-MAC):

* Two subkeys are derived from the master key with HKDF-SHA256
  (``dubarr enc v1`` and ``dubarr mac v1``).
* A fresh random 16-byte nonce per message.
* Keystream block i = SHA-256(enc_key || nonce || i as 8-byte big-endian);
  ciphertext = plaintext XOR keystream.
* Tag = HMAC-SHA256(mac_key, version || nonce || ciphertext).
* Stored form: ``v1:`` + urlsafe base64 of nonce || ciphertext || tag.

The tag is checked in constant time before anything is decrypted.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets

log = logging.getLogger("dubarr.crypto")

VERSION = b"v1"
PREFIX = "v1:"
NONCE_LEN = 16
TAG_LEN = 32
KEY_LEN = 32
KEY_FILE = "secret.key"


class DecryptError(ValueError):
    """The ciphertext is malformed, tampered with, or made with another key."""


def hkdf_sha256(key: bytes, info: bytes, length: int = KEY_LEN,
                salt: bytes = b"") -> bytes:
    """RFC 5869 HKDF with SHA-256."""
    prk = hmac.new(salt or b"\x00" * 32, key, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    blocks = []
    for i in range((length + 31) // 32):
        blocks.append(hashlib.sha256(enc_key + nonce + i.to_bytes(8, "big")).digest())
    return b"".join(blocks)[:length]


def _xor(a: bytes, b: bytes) -> bytes:
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")


class SecretBox:
    """Encrypts and decrypts short secrets with one master key."""

    def __init__(self, master_key: bytes) -> None:
        if len(master_key) < 16:
            raise ValueError("master key must be at least 16 bytes")
        self._enc = hkdf_sha256(master_key, b"dubarr enc v1")
        self._mac = hkdf_sha256(master_key, b"dubarr mac v1")

    def encrypt(self, plaintext: str) -> str:
        """Encrypt text; returns the ``v1:...`` stored form."""
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(NONCE_LEN)
        ct = _xor(data, _keystream(self._enc, nonce, len(data))) if data else b""
        tag = hmac.new(self._mac, VERSION + nonce + ct, hashlib.sha256).digest()
        return PREFIX + base64.urlsafe_b64encode(nonce + ct + tag).decode("ascii")

    def decrypt(self, stored: str) -> str:
        """Check the tag and decrypt; raises DecryptError on any problem."""
        if not isinstance(stored, str) or not stored.startswith(PREFIX):
            raise DecryptError("unknown secret format")
        try:
            raw = base64.urlsafe_b64decode(stored[len(PREFIX):].encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            raise DecryptError("bad encoding") from None
        if len(raw) < NONCE_LEN + TAG_LEN:
            raise DecryptError("too short")
        nonce, ct, tag = raw[:NONCE_LEN], raw[NONCE_LEN:-TAG_LEN], raw[-TAG_LEN:]
        expected = hmac.new(self._mac, VERSION + nonce + ct, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected):
            raise DecryptError("authentication failed (wrong key or tampered data)")
        data = _xor(ct, _keystream(self._enc, nonce, len(ct))) if ct else b""
        return data.decode("utf-8")


def load_master_key(data_dir: str, env_key: str = "") -> bytes:
    """Return the master key.

    ``DUBARR_SECRET_KEY`` wins when set (any string; it is stretched with
    HKDF). Otherwise a random 32-byte key is read from, or created in,
    ``<data_dir>/secret.key`` with mode 600.
    """
    if env_key:
        return hkdf_sha256(env_key.encode("utf-8"), b"dubarr master from env")
    path = os.path.join(data_dir, KEY_FILE)
    try:
        with open(path, "rb") as fh:
            key = fh.read()
        if len(key) != KEY_LEN:
            raise ValueError(f"{path} must hold exactly {KEY_LEN} bytes")
        return key
    except FileNotFoundError:
        pass
    key = secrets.token_bytes(KEY_LEN)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(key)
    log.info("created new encryption key at %s", path)
    return key
