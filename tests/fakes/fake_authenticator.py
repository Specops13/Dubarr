"""A software passkey authenticator for tests (ES256 by default, any signer allowed).

It builds the same JSON a browser sends after navigator.credentials.create()
and .get(), so the server's WebAuthn code is exercised end to end.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Callable

from dubarr import webauthn as w


def cbor(value: object) -> bytes:
    """Minimal CBOR encoder (ints, bytes, text, lists, dicts, bools, None)."""
    def head(major: int, n: int) -> bytes:
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
        raise ValueError("too big")
    if value is True:
        return b"\xf5"
    if value is False:
        return b"\xf4"
    if value is None:
        return b"\xf6"
    if isinstance(value, int):
        return head(0, value) if value >= 0 else head(1, -1 - value)
    if isinstance(value, bytes):
        return head(2, len(value)) + value
    if isinstance(value, str):
        raw = value.encode()
        return head(3, len(raw)) + raw
    if isinstance(value, list):
        return head(4, len(value)) + b"".join(cbor(v) for v in value)
    if isinstance(value, dict):
        return head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


def der_sig(r: int, s: int) -> bytes:
    """DER-encode an ECDSA signature."""
    def integer(x: int) -> bytes:
        raw = x.to_bytes((x.bit_length() + 8) // 8, "big")
        return b"\x02" + bytes([len(raw)]) + raw
    body = integer(r) + integer(s)
    return b"\x30" + bytes([len(body)]) + body


class Es256Key:
    """A P-256 key pair using the server's own curve math (test-only signing)."""

    def __init__(self) -> None:
        self.d = secrets.randbelow(w.P256_N - 1) + 1
        self.pub = w.p256_mul(self.d, w.P256_G)

    def cose(self) -> bytes:
        x, y = self.pub
        return cbor({1: 2, 3: -7, -1: 1, -2: x.to_bytes(32, "big"), -3: y.to_bytes(32, "big")})

    def sign(self, message: bytes) -> bytes:
        e = int.from_bytes(hashlib.sha256(message).digest(), "big")
        while True:
            k = secrets.randbelow(w.P256_N - 1) + 1
            r = w.p256_mul(k, w.P256_G)[0] % w.P256_N
            s = pow(k, -1, w.P256_N) * (e + r * self.d) % w.P256_N
            if r and s:
                return der_sig(r, s)


class FakeAuthenticator:
    """Holds one discoverable credential, like a phone or security key."""

    def __init__(self, cose_key: bytes | None = None,
                 signer: Callable[[bytes], bytes] | None = None) -> None:
        if cose_key is None:
            key = Es256Key()
            cose_key, signer = key.cose(), key.sign
        self.cose_key = cose_key
        self.signer = signer
        self.credential_id = secrets.token_bytes(16)
        self.user_handle = b""
        self.rp_id = ""
        self.count = 0

    def _auth_data(self, rp_id: str, flags: int, attested: bool) -> bytes:
        data = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        if attested:
            data += b"\x00" * 16 + len(self.credential_id).to_bytes(2, "big") + self.credential_id + self.cose_key
        return data

    @staticmethod
    def _client(kind: str, challenge: str, origin: str) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin,
                           "crossOrigin": False}).encode()

    def create(self, options: dict, origin: str, uv: bool = True) -> dict:
        """Answer PublicKeyCredentialCreationOptions (JSON form)."""
        pk = options["publicKey"]
        self.rp_id = pk["rp"]["id"]
        self.user_handle = w.b64url_decode(pk["user"]["id"])
        flags = w.FLAG_UP | w.FLAG_AT | (w.FLAG_UV if uv else 0)
        att = cbor({"fmt": "none", "attStmt": {}, "authData": self._auth_data(self.rp_id, flags, True)})
        cid = w.b64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key",
                "response": {"clientDataJSON": w.b64url(self._client("webauthn.create", pk["challenge"], origin)),
                             "attestationObject": w.b64url(att), "transports": ["internal"]}}

    def get(self, options: dict, origin: str, uv: bool = True, rp_id: str | None = None,
            bump: int = 1) -> dict:
        """Answer PublicKeyCredentialRequestOptions (JSON form)."""
        pk = options["publicKey"]
        self.count += bump
        flags = w.FLAG_UP | (w.FLAG_UV if uv else 0)
        auth = self._auth_data(rp_id or pk["rpId"], flags, False)
        client = self._client("webauthn.get", pk["challenge"], origin)
        sig = self.signer(auth + hashlib.sha256(client).digest())
        cid = w.b64url(self.credential_id)
        return {"id": cid, "rawId": cid, "type": "public-key",
                "response": {"clientDataJSON": w.b64url(client), "authenticatorData": w.b64url(auth),
                             "signature": w.b64url(sig), "userHandle": w.b64url(self.user_handle)}}
