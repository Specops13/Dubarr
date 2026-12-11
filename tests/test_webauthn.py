"""Passkey verification tests.

The vectors in fixtures/webauthn_vectors.json were signed by the separate
``cryptography`` library (ES256, EdDSA and RS256), so these tests check
Dubarr's pure-Python verifiers against an independent implementation.
"""

from __future__ import annotations

import copy
import json
import os
import unittest

from dubarr import webauthn as w
from fakes.fake_authenticator import FakeAuthenticator, cbor

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "webauthn_vectors.json")
RP, ORIGIN = "dubarr.example.com", "https://dubarr.example.com"


class CborTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        value = {1: 2, -1: b"\x00\xff", "fmt": "none", "list": [0, 23, 24, 255, 65536, -1, -500],
                 "t": True, "f": False, "n": None, "big": 2 ** 40}
        self.assertEqual(w.cbor_decode(cbor(value)), value)

    def test_known_encodings(self) -> None:
        self.assertEqual(w.cbor_decode(bytes.fromhex("1903e8")), 1000)
        self.assertEqual(w.cbor_decode(bytes.fromhex("3863")), -100)
        self.assertEqual(w.cbor_decode(bytes.fromhex("f93c00")), 1.0)
        self.assertEqual(w.cbor_decode(bytes.fromhex("c24100")), b"\x00")  # tag ignored

    def test_rejects_bad_input(self) -> None:
        for raw in (b"", b"\x5f", b"\x42\x00", b"\x01\x02", b"\x9f", b"\x81" * 40 + b"\x00"):
            with self.assertRaises(w.WebAuthnError):
                w.cbor_decode(raw)


class VectorTests(unittest.TestCase):
    """Real-library signatures for every supported algorithm."""

    @classmethod
    def setUpClass(cls) -> None:
        with open(FIXTURES, encoding="utf-8") as fh:
            cls.data = json.load(fh)

    def test_register_and_login_each_alg(self) -> None:
        for v in self.data["vectors"]:
            with self.subTest(alg=v["alg"]):
                new = w.verify_registration(v["register"], v["register_challenge"], ORIGIN, RP)
                self.assertIn(new.alg, w.SUPPORTED_ALGS)
                count = w.verify_authentication(v["login"], v["login_challenge"], ORIGIN, RP,
                                                new.public_key, new.sign_count)
                self.assertEqual(count, 1)

    def test_tampered_signature_rejected_each_alg(self) -> None:
        for v in self.data["vectors"]:
            with self.subTest(alg=v["alg"]):
                new = w.verify_registration(v["register"], v["register_challenge"], ORIGIN, RP)
                bad = copy.deepcopy(v["login"])
                sig = bytearray(w.b64url_decode(bad["response"]["signature"]))
                sig[-3] ^= 0x40
                bad["response"]["signature"] = w.b64url(bytes(sig))
                with self.assertRaises(w.WebAuthnError):
                    w.verify_authentication(bad, v["login_challenge"], ORIGIN, RP,
                                            new.public_key, 0)

    def test_signed_data_tamper_rejected(self) -> None:
        v = self.data["vectors"][0]
        new = w.verify_registration(v["register"], v["register_challenge"], ORIGIN, RP)
        bad = copy.deepcopy(v["login"])
        auth = bytearray(w.b64url_decode(bad["response"]["authenticatorData"]))
        auth[36] ^= 0x07  # change the sign counter
        bad["response"]["authenticatorData"] = w.b64url(bytes(auth))
        with self.assertRaises(w.WebAuthnError):
            w.verify_authentication(bad, v["login_challenge"], ORIGIN, RP, new.public_key, 0)


class CeremonyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dev = FakeAuthenticator()
        opts = {"publicKey": w.registration_options(RP, b"handle", "admin", "chal-1", [])}
        self.reg = self.dev.create(opts, ORIGIN)
        self.cred = w.verify_registration(self.reg, "chal-1", ORIGIN, RP)

    def login(self, challenge: str = "chal-2", origin: str = ORIGIN, **kw: object) -> dict:
        return self.dev.get({"publicKey": w.authentication_options(RP, challenge)}, origin, **kw)

    def test_registration_fields(self) -> None:
        self.assertEqual(self.cred.alg, w.ALG_ES256)
        self.assertEqual(self.cred.credential_id, w.b64url(self.dev.credential_id))
        self.assertEqual(self.cred.transports, ["internal"])
        self.assertEqual(w.challenge_of(self.reg), "chal-1")

    def test_good_login_and_counter(self) -> None:
        self.assertEqual(w.verify_authentication(self.login(), "chal-2", ORIGIN, RP,
                                                 self.cred.public_key, 0), 1)
        replay = self.login(bump=0)  # same counter as stored -> looks cloned
        with self.assertRaisesRegex(w.WebAuthnError, "counter"):
            w.verify_authentication(replay, "chal-2", ORIGIN, RP, self.cred.public_key, 1)

    def test_rejections(self) -> None:
        pk = self.cred.public_key
        cases = {
            "challenge": (self.login("other"), "chal-2", ORIGIN, RP),
            "origin": (self.login(origin="https://evil.example"), "chal-2", ORIGIN, RP),
            "rp": (self.login(rp_id="evil.example"), "chal-2", ORIGIN, RP),
            "uv": (self.login(uv=False), "chal-2", ORIGIN, RP),
        }
        for name, args in cases.items():
            with self.subTest(name), self.assertRaises(w.WebAuthnError):
                w.verify_authentication(*args, pk, 0)
        other = FakeAuthenticator()
        other.credential_id, other.user_handle = self.dev.credential_id, self.dev.user_handle
        with self.assertRaises(w.WebAuthnError):  # right id, wrong key
            w.verify_authentication(other.get({"publicKey": w.authentication_options(RP, "c")}, ORIGIN),
                                    "c", ORIGIN, RP, pk, 0)
        with self.assertRaises(w.WebAuthnError):  # create-response used for get
            w.verify_authentication(self.reg, "chal-1", ORIGIN, RP, pk, 0)

    def test_registration_rejections(self) -> None:
        opts = {"publicKey": w.registration_options(RP, b"h", "admin", "c", [])}
        with self.assertRaises(w.WebAuthnError):
            w.verify_registration(FakeAuthenticator().create(opts, ORIGIN, uv=False), "c", ORIGIN, RP)
        with self.assertRaises(w.WebAuthnError):
            w.verify_registration(FakeAuthenticator().create(opts, ORIGIN), "c", ORIGIN, "other.example")
        for junk in (None, {}, {"type": "public-key"}, {"type": "public-key", "response": {"clientDataJSON": "!!"}}):
            with self.assertRaises(w.WebAuthnError):
                w.verify_registration(junk, "c", ORIGIN, RP)

    def test_unsupported_key_type(self) -> None:
        with self.assertRaises(w.WebAuthnError):
            w.parse_cose_key(cbor({1: 2, 3: -35, -1: 2, -2: b"x" * 48, -3: b"y" * 48}))  # ES384
        with self.assertRaises(w.WebAuthnError):
            w.parse_cose_key(cbor({1: 2, 3: -7, -1: 1, -2: b"\x01" * 32, -3: b"\x02" * 32}))  # off curve


if __name__ == "__main__":
    unittest.main()
