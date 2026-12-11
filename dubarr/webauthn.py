"""Passkeys (WebAuthn Level 2), standard library only.

Covers what a self-hosted single-admin app needs:

* Registration with ``attestation: "none"`` (the authenticator's make is
  not checked; the credential is trusted because a signed-in user who
  re-entered their password created it).
* Discoverable credentials, so sign-in needs no username.
* User verification required (PIN, fingerprint or face), so a passkey
  stands in for both the password and the two-factor code.
* Signature algorithms ES256 (P-256), EdDSA (Ed25519) and RS256, verified
  here in pure Python because the standard library has no public-key crypto.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import struct
from dataclasses import dataclass
from typing import Any

ALG_ES256 = -7
ALG_EDDSA = -8
ALG_RS256 = -257
SUPPORTED_ALGS = (ALG_ES256, ALG_EDDSA, ALG_RS256)

FLAG_UP = 0x01   # user present
FLAG_UV = 0x04   # user verified
FLAG_BE = 0x08   # backup eligible (synced passkey)
FLAG_BS = 0x10   # backed up
FLAG_AT = 0x40   # attested credential data included
FLAG_ED = 0x80   # extensions included

TIMEOUT_MS = 120_000


class WebAuthnError(ValueError):
    """A passkey response was refused; the message is safe to show."""


# --------------------------------------------------------------------------
# base64url
# --------------------------------------------------------------------------

def b64url(data: bytes) -> str:
    """Encode bytes as unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: object) -> bytes:
    """Decode unpadded (or padded) base64url; raises WebAuthnError on bad input."""
    if not isinstance(text, str) or len(text) > 20000:
        raise WebAuthnError("malformed passkey response")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (ValueError, UnicodeEncodeError):
        raise WebAuthnError("malformed passkey response") from None


# --------------------------------------------------------------------------
# Minimal CBOR decoder (RFC 8949), enough for attestation objects and COSE keys
# --------------------------------------------------------------------------

def cbor_decode(data: bytes) -> Any:
    """Decode one CBOR item that fills ``data`` exactly."""
    value, end = _cbor_item(data, 0, 0)
    if end != len(data):
        raise WebAuthnError("trailing data after CBOR item")
    return value


def cbor_decode_prefix(data: bytes) -> tuple[Any, int]:
    """Decode one CBOR item at the start of ``data``; returns (value, bytes used)."""
    return _cbor_item(data, 0, 0)


def _cbor_item(data: bytes, pos: int, depth: int) -> tuple[Any, int]:
    if depth > 16:
        raise WebAuthnError("CBOR nested too deeply")
    if pos >= len(data):
        raise WebAuthnError("truncated CBOR")
    initial = data[pos]
    major, info = initial >> 5, initial & 0x1F
    pos += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise WebAuthnError("truncated CBOR")
        arg = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise WebAuthnError("unsupported CBOR encoding")
    if major == 0:
        return arg, pos
    if major == 1:
        return -1 - arg, pos
    if major in (2, 3):
        if pos + arg > len(data):
            raise WebAuthnError("truncated CBOR")
        raw = data[pos:pos + arg]
        pos += arg
        if major == 2:
            return bytes(raw), pos
        try:
            return raw.decode("utf-8"), pos
        except UnicodeDecodeError:
            raise WebAuthnError("bad CBOR text") from None
    if major == 4:
        if arg > 1000:
            raise WebAuthnError("CBOR array too long")
        items = []
        for _ in range(arg):
            item, pos = _cbor_item(data, pos, depth + 1)
            items.append(item)
        return items, pos
    if major == 5:
        if arg > 1000:
            raise WebAuthnError("CBOR map too long")
        out: dict[Any, Any] = {}
        for _ in range(arg):
            key, pos = _cbor_item(data, pos, depth + 1)
            if isinstance(key, (list, dict)):
                raise WebAuthnError("bad CBOR map key")
            out[key], pos = _cbor_item(data, pos, depth + 1)
        return out, pos
    if major == 6:  # tag: ignore it, keep the value
        return _cbor_item(data, pos, depth + 1)
    if major == 7:
        simple = {20: False, 21: True, 22: None}
        if info in simple:
            return simple[info], pos
        if info == 25:
            return _half_float(arg), pos
        if info == 26:
            return struct.unpack(">f", arg.to_bytes(4, "big"))[0], pos
        if info == 27:
            return struct.unpack(">d", arg.to_bytes(8, "big"))[0], pos
    raise WebAuthnError("unsupported CBOR value")


def _half_float(bits: int) -> float:
    exp, frac = (bits >> 10) & 0x1F, bits & 0x3FF
    sign = -1.0 if bits & 0x8000 else 1.0
    if exp == 0:
        return sign * frac * 2.0 ** -24
    if exp == 31:
        return sign * (float("inf") if not frac else float("nan"))
    return sign * (1 + frac / 1024) * 2.0 ** (exp - 15)


# --------------------------------------------------------------------------
# P-256 ECDSA verification
# --------------------------------------------------------------------------

P256_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
P256_A = P256_P - 3
P256_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
P256_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
P256_G = (0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
          0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5)

Point = tuple[int, int] | None  # None is the point at infinity


def p256_on_curve(pt: Point) -> bool:
    """True when ``pt`` is a valid, finite P-256 point."""
    if pt is None:
        return False
    x, y = pt
    if not (0 <= x < P256_P and 0 <= y < P256_P):
        return False
    return (y * y - (x * x * x + P256_A * x + P256_B)) % P256_P == 0


def _jac_double(x: int, y: int, z: int) -> tuple[int, int, int]:
    p = P256_P
    if y == 0 or z == 0:
        return 0, 1, 0
    yy = y * y % p
    s = 4 * x * yy % p
    zz = z * z % p
    m = 3 * (x - zz) * (x + zz) % p  # a = -3
    x3 = (m * m - 2 * s) % p
    y3 = (m * (s - x3) - 8 * yy * yy) % p
    z3 = 2 * y * z % p
    return x3, y3, z3


def _jac_add(x1: int, y1: int, z1: int, x2: int, y2: int, z2: int) -> tuple[int, int, int]:
    p = P256_P
    if z1 == 0:
        return x2, y2, z2
    if z2 == 0:
        return x1, y1, z1
    z1z1, z2z2 = z1 * z1 % p, z2 * z2 % p
    u1, u2 = x1 * z2z2 % p, x2 * z1z1 % p
    s1, s2 = y1 * z2 * z2z2 % p, y2 * z1 * z1z1 % p
    if u1 == u2:
        return _jac_double(x1, y1, z1) if s1 == s2 else (0, 1, 0)
    h, r = (u2 - u1) % p, (s2 - s1) % p
    hh = h * h % p
    hhh = h * hh % p
    v = u1 * hh % p
    x3 = (r * r - hhh - 2 * v) % p
    y3 = (r * (v - x3) - s1 * hhh) % p
    z3 = h * z1 * z2 % p
    return x3, y3, z3


def _to_affine(x: int, y: int, z: int) -> Point:
    if z == 0:
        return None
    zi = pow(z, -1, P256_P)
    zi2 = zi * zi % P256_P
    return x * zi2 % P256_P, y * zi2 * zi % P256_P


def p256_mul(k: int, pt: Point) -> Point:
    """Scalar multiplication k * pt (double-and-add, Jacobian coordinates)."""
    if pt is None or k % P256_N == 0:
        return None
    k %= P256_N
    rx, ry, rz = 0, 1, 0
    ax, ay, az = pt[0], pt[1], 1
    while k:
        if k & 1:
            rx, ry, rz = _jac_add(rx, ry, rz, ax, ay, az)
        ax, ay, az = _jac_double(ax, ay, az)
        k >>= 1
    return _to_affine(rx, ry, rz)


def p256_add(p1: Point, p2: Point) -> Point:
    """Point addition."""
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    return _to_affine(*_jac_add(p1[0], p1[1], 1, p2[0], p2[1], 1))


def der_ecdsa_signature(sig: bytes) -> tuple[int, int]:
    """Parse an ASN.1 DER ``SEQUENCE { INTEGER r, INTEGER s }``."""
    def read_len(pos: int) -> tuple[int, int]:
        if pos >= len(sig):
            raise WebAuthnError("bad signature encoding")
        first = sig[pos]
        if first < 0x80:
            return first, pos + 1
        n = first & 0x7F
        if n == 0 or n > 2 or pos + 1 + n > len(sig):
            raise WebAuthnError("bad signature encoding")
        return int.from_bytes(sig[pos + 1:pos + 1 + n], "big"), pos + 1 + n

    def read_int(pos: int) -> tuple[int, int]:
        if pos >= len(sig) or sig[pos] != 0x02:
            raise WebAuthnError("bad signature encoding")
        length, pos = read_len(pos + 1)
        if length == 0 or pos + length > len(sig):
            raise WebAuthnError("bad signature encoding")
        return int.from_bytes(sig[pos:pos + length], "big"), pos + length

    if len(sig) < 8 or sig[0] != 0x30:
        raise WebAuthnError("bad signature encoding")
    length, pos = read_len(1)
    if pos + length != len(sig):
        raise WebAuthnError("bad signature encoding")
    r, pos = read_int(pos)
    s, pos = read_int(pos)
    if pos != len(sig):
        raise WebAuthnError("bad signature encoding")
    return r, s


def verify_es256(pub: tuple[int, int], message: bytes, der_sig: bytes) -> bool:
    """ECDSA P-256 with SHA-256 over ``message``."""
    if not p256_on_curve(pub):
        return False
    r, s = der_ecdsa_signature(der_sig)
    if not (1 <= r < P256_N and 1 <= s < P256_N):
        return False
    e = int.from_bytes(hashlib.sha256(message).digest(), "big")
    w = pow(s, -1, P256_N)
    pt = p256_add(p256_mul(e * w % P256_N, P256_G), p256_mul(r * w % P256_N, pub))
    return pt is not None and pt[0] % P256_N == r


# --------------------------------------------------------------------------
# Ed25519 verification (RFC 8032)
# --------------------------------------------------------------------------

ED_P = 2 ** 255 - 19
ED_L = 2 ** 252 + 27742317777372353535851937790883648493
ED_D = -121665 * pow(121666, -1, ED_P) % ED_P
ED_SQRT_M1 = pow(2, (ED_P - 1) // 4, ED_P)


def _ed_add(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = (y1 - x1) * (y2 - x2) % ED_P
    b = (y1 + x1) * (y2 + x2) % ED_P
    c = 2 * t1 * t2 * ED_D % ED_P
    d = 2 * z1 * z2 % ED_P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % ED_P, g * h % ED_P, f * g % ED_P, e * h % ED_P


def _ed_mul(k: int, pt: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    q = (0, 1, 1, 0)
    while k:
        if k & 1:
            q = _ed_add(q, pt)
        pt = _ed_add(pt, pt)
        k >>= 1
    return q


def _ed_decode(raw: bytes) -> tuple[int, int, int, int] | None:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    if y >= ED_P:
        return None
    x2 = (y * y - 1) * pow(ED_D * y * y + 1, -1, ED_P) % ED_P
    if x2 == 0:
        if sign:
            return None
        x = 0
    else:
        x = pow(x2, (ED_P + 3) // 8, ED_P)
        if (x * x - x2) % ED_P:
            x = x * ED_SQRT_M1 % ED_P
        if (x * x - x2) % ED_P:
            return None
        if x & 1 != sign:
            x = ED_P - x
    return x, y, 1, x * y % ED_P


def _ed_equal(p1: tuple[int, int, int, int], p2: tuple[int, int, int, int]) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % ED_P == 0 and (y1 * z2 - y2 * z1) % ED_P == 0


ED_G = _ed_decode(bytes.fromhex(
    "5866666666666666666666666666666666666666666666666666666666666666"))


def verify_ed25519(pub: bytes, message: bytes, sig: bytes) -> bool:
    """Ed25519 signature check (cofactorless, as in RFC 8032)."""
    if len(sig) != 64:
        return False
    a = _ed_decode(pub)
    r = _ed_decode(sig[:32])
    s = int.from_bytes(sig[32:], "little")
    if a is None or r is None or s >= ED_L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + message).digest(), "little") % ED_L
    assert ED_G is not None
    return _ed_equal(_ed_mul(s, ED_G), _ed_add(r, _ed_mul(h, a)))


# --------------------------------------------------------------------------
# RSA PKCS#1 v1.5 with SHA-256
# --------------------------------------------------------------------------

_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def verify_rs256(n: int, e: int, message: bytes, sig: bytes) -> bool:
    """RSASSA-PKCS1-v1_5 SHA-256 check."""
    k = (n.bit_length() + 7) // 8
    if n.bit_length() < 2048 or len(sig) != k:
        return False
    m = pow(int.from_bytes(sig, "big"), e, n)
    em = m.to_bytes(k, "big")
    expected = (b"\x00\x01" + b"\xff" * (k - 3 - len(_SHA256_DIGEST_INFO) - 32) + b"\x00"
                + _SHA256_DIGEST_INFO + hashlib.sha256(message).digest())
    return hmac.compare_digest(em, expected)


# --------------------------------------------------------------------------
# COSE keys
# --------------------------------------------------------------------------

def parse_cose_key(cose: bytes) -> tuple[int, Any]:
    """Return (alg, key material) from a COSE_Key, refusing unsupported keys."""
    key = cbor_decode(cose)
    if not isinstance(key, dict):
        raise WebAuthnError("bad public key")
    kty, alg = key.get(1), key.get(3)
    if alg == ALG_ES256 and kty == 2 and key.get(-1) == 1:
        x, y = key.get(-2), key.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
            raise WebAuthnError("bad P-256 public key")
        pt = (int.from_bytes(x, "big"), int.from_bytes(y, "big"))
        if not p256_on_curve(pt):
            raise WebAuthnError("P-256 public key is not on the curve")
        return alg, pt
    if alg == ALG_EDDSA and kty == 1 and key.get(-1) == 6:
        x = key.get(-2)
        if not isinstance(x, bytes) or _ed_decode(x) is None:
            raise WebAuthnError("bad Ed25519 public key")
        return alg, x
    if alg == ALG_RS256 and kty == 3:
        n, e = key.get(-1), key.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes)):
            raise WebAuthnError("bad RSA public key")
        n_int, e_int = int.from_bytes(n, "big"), int.from_bytes(e, "big")
        if n_int.bit_length() < 2048 or e_int < 3 or e_int % 2 == 0:
            raise WebAuthnError("RSA key too weak")
        return alg, (n_int, e_int)
    raise WebAuthnError("this passkey uses a key type Dubarr does not support")


def verify_signature(cose: bytes, message: bytes, sig: bytes) -> bool:
    """Verify ``sig`` over ``message`` with a stored COSE public key."""
    alg, key = parse_cose_key(cose)
    if alg == ALG_ES256:
        return verify_es256(key, message, sig)
    if alg == ALG_EDDSA:
        return verify_ed25519(key, message, sig)
    return verify_rs256(key[0], key[1], message, sig)


# --------------------------------------------------------------------------
# Authenticator data and client data
# --------------------------------------------------------------------------

@dataclass
class AuthData:
    """Parsed authenticatorData."""

    rp_id_hash: bytes
    flags: int
    sign_count: int
    credential_id: bytes | None = None
    public_key: bytes | None = None   # raw COSE bytes


def parse_auth_data(raw: bytes) -> AuthData:
    """Parse authenticatorData, including attested credential data when present."""
    if len(raw) < 37:
        raise WebAuthnError("authenticator data too short")
    out = AuthData(raw[:32], raw[32], int.from_bytes(raw[33:37], "big"))
    pos = 37
    if out.flags & FLAG_AT:
        if len(raw) < pos + 18:
            raise WebAuthnError("authenticator data too short")
        pos += 16  # AAGUID (authenticator model), not used
        id_len = int.from_bytes(raw[pos:pos + 2], "big")
        pos += 2
        if id_len == 0 or id_len > 1023 or len(raw) < pos + id_len:
            raise WebAuthnError("bad credential id")
        out.credential_id = raw[pos:pos + id_len]
        pos += id_len
        _, used = cbor_decode_prefix(raw[pos:])
        out.public_key = raw[pos:pos + used]
        pos += used
    if out.flags & FLAG_ED:
        _, used = cbor_decode_prefix(raw[pos:])
        pos += used
    if pos != len(raw):
        raise WebAuthnError("trailing data in authenticator data")
    return out


def parse_client_data(b64: object) -> tuple[dict[str, Any], bytes]:
    """Decode clientDataJSON; returns (parsed dict, raw bytes)."""
    raw = b64url_decode(b64)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise WebAuthnError("malformed client data") from None
    if not isinstance(data, dict):
        raise WebAuthnError("malformed client data")
    return data, raw


def challenge_of(credential: object) -> str:
    """The challenge string a response claims to answer (look it up, then verify)."""
    if not isinstance(credential, dict) or not isinstance(credential.get("response"), dict):
        raise WebAuthnError("malformed passkey response")
    data, _ = parse_client_data(credential["response"].get("clientDataJSON"))
    challenge = data.get("challenge")
    if not isinstance(challenge, str) or not challenge:
        raise WebAuthnError("malformed client data")
    return challenge


def _check_client_data(data: dict[str, Any], kind: str, challenge: str, origin: str) -> None:
    if data.get("type") != kind:
        raise WebAuthnError("wrong passkey operation")
    if not hmac.compare_digest(str(data.get("challenge", "")), challenge):
        raise WebAuthnError("passkey challenge does not match; try again")
    if data.get("origin") != origin:
        raise WebAuthnError(f"passkey was made for {data.get('origin')!r}, not {origin!r}")
    if data.get("crossOrigin"):
        raise WebAuthnError("cross-origin passkey use is not allowed")


def _check_flags(auth: AuthData, rp_id: str) -> None:
    if not hmac.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("passkey belongs to a different site")
    if not auth.flags & FLAG_UP:
        raise WebAuthnError("passkey did not confirm you were present")
    if not auth.flags & FLAG_UV:
        raise WebAuthnError("passkey did not verify you (PIN, fingerprint or face is required)")


# --------------------------------------------------------------------------
# Ceremonies
# --------------------------------------------------------------------------

def registration_options(rp_id: str, user_handle: bytes, username: str, challenge: str,
                         exclude_ids: list[str], rp_name: str = "Dubarr") -> dict[str, Any]:
    """PublicKeyCredentialCreationOptions as JSON (binary fields base64url)."""
    return {
        "challenge": challenge,
        "rp": {"id": rp_id, "name": rp_name},
        "user": {"id": b64url(user_handle), "name": username, "displayName": username},
        "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in SUPPORTED_ALGS],
        "timeout": TIMEOUT_MS,
        "attestation": "none",
        "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True,
                                   "userVerification": "required"},
        "excludeCredentials": [{"type": "public-key", "id": cid} for cid in exclude_ids],
    }


def authentication_options(rp_id: str, challenge: str) -> dict[str, Any]:
    """PublicKeyCredentialRequestOptions for a username-less sign-in."""
    return {"challenge": challenge, "rpId": rp_id, "timeout": TIMEOUT_MS,
            "userVerification": "required", "allowCredentials": []}


@dataclass
class NewCredential:
    """A verified registration, ready to store."""

    credential_id: str     # base64url
    public_key: str        # base64url COSE key
    alg: int
    sign_count: int
    transports: list[str]
    backed_up: bool


def verify_registration(credential: dict[str, Any], challenge: str, origin: str,
                        rp_id: str) -> NewCredential:
    """Check a navigator.credentials.create() response."""
    if not isinstance(credential, dict) or credential.get("type") != "public-key":
        raise WebAuthnError("malformed passkey response")
    resp = credential.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("malformed passkey response")
    data, _ = parse_client_data(resp.get("clientDataJSON"))
    _check_client_data(data, "webauthn.create", challenge, origin)
    att = cbor_decode(b64url_decode(resp.get("attestationObject")))
    if not isinstance(att, dict) or not isinstance(att.get("authData"), bytes):
        raise WebAuthnError("malformed attestation")
    auth = parse_auth_data(att["authData"])
    _check_flags(auth, rp_id)
    if auth.credential_id is None or auth.public_key is None:
        raise WebAuthnError("passkey response has no credential")
    raw_id = b64url_decode(credential.get("rawId") or credential.get("id"))
    if not hmac.compare_digest(raw_id, auth.credential_id):
        raise WebAuthnError("credential id mismatch")
    alg, _ = parse_cose_key(auth.public_key)
    transports = resp.get("transports") or []
    if not isinstance(transports, list):
        transports = []
    return NewCredential(
        credential_id=b64url(auth.credential_id), public_key=b64url(auth.public_key),
        alg=alg, sign_count=auth.sign_count,
        transports=[t for t in transports if isinstance(t, str)][:8],
        backed_up=bool(auth.flags & FLAG_BS))


def verify_authentication(credential: dict[str, Any], challenge: str, origin: str,
                          rp_id: str, public_key: str, stored_count: int) -> int:
    """Check a navigator.credentials.get() response; returns the new sign count."""
    if not isinstance(credential, dict) or credential.get("type") != "public-key":
        raise WebAuthnError("malformed passkey response")
    resp = credential.get("response")
    if not isinstance(resp, dict):
        raise WebAuthnError("malformed passkey response")
    data, client_raw = parse_client_data(resp.get("clientDataJSON"))
    _check_client_data(data, "webauthn.get", challenge, origin)
    auth_raw = b64url_decode(resp.get("authenticatorData"))
    auth = parse_auth_data(auth_raw)
    _check_flags(auth, rp_id)
    sig = b64url_decode(resp.get("signature"))
    message = auth_raw + hashlib.sha256(client_raw).digest()
    if not verify_signature(b64url_decode(public_key), message, sig):
        raise WebAuthnError("passkey signature is not valid")
    if (auth.sign_count or stored_count) and auth.sign_count <= stored_count:
        raise WebAuthnError("passkey sign counter went backwards (possible cloned key)")
    return auth.sign_count
