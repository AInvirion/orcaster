"""Software WebAuthn authenticator for the passkey tests.

Replaces the ``soft-webauthn`` package: that one requires ``fido2<2.0`` and
``fido2`` 1.x caps ``cryptography<45``, which pinned the lock to versions with
security advisories. It keeps the same interface (``create`` / ``get``) and
depends only on ``cryptography`` and ``cbor2``.

It holds a single credential with ``none`` attestation. The key type is
chosen at construction: ES256 (P-256, the default), ES384 (P-384), EdDSA
(Ed25519) or RS256 (RSA 2048 with PKCS#1 v1.5). ``assertion_flags`` sets the flags byte of the
authenticator data that ``get`` signs, so a test can send a correctly signed
assertion with flags the relying party must refuse.
"""

import hashlib
import json
import os
from base64 import urlsafe_b64encode
from struct import pack

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

ES256 = -7
EDDSA = -8
ES384 = -35
RS256 = -257
_SUPPORTED_ALGS = (ES256, ES384, EDDSA, RS256)
# COSE EC2 curve id, curve and hash for each ECDSA algorithm (RFC 9053).
_EC2_PARAMS = {
    ES256: (1, ec.SECP256R1, hashes.SHA256),
    ES384: (2, ec.SECP384R1, hashes.SHA384),
}
FLAG_USER_PRESENT = 0x01
FLAG_BACKUP_STATE = 0x10
_FLAG_ATTESTED_DATA = 0x40


def _sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _b64url(data: bytes) -> str:
    return urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _client_data_json(client_data: dict) -> bytes:
    # Compact serialization, like the browser's (WebAuthn §5.8.1.1).
    return json.dumps(client_data, separators=(",", ":")).encode("utf-8")


class SoftWebauthnDevice:
    """Simulate the browser WebAuthn API with an attached authenticator."""

    def __init__(self, alg: int = ES256) -> None:
        if alg not in _SUPPORTED_ALGS:
            raise ValueError(f"unsupported COSE algorithm {alg}")
        self.alg = alg
        self.assertion_flags = FLAG_USER_PRESENT
        self.credential_id: bytes | None = None
        self.private_key: (
            ec.EllipticCurvePrivateKey | ed25519.Ed25519PrivateKey | rsa.RSAPrivateKey | None
        ) = None
        self.aaguid = b"\x00" * 16
        self.rp_id: str | None = None
        self.user_handle: bytes | None = None
        self.sign_count = 0

    def _generate_private_key(self):
        if self.alg == EDDSA:
            return ed25519.Ed25519PrivateKey.generate()
        if self.alg == RS256:
            return rsa.generate_private_key(public_exponent=65537, key_size=2048)
        return ec.generate_private_key(_EC2_PARAMS[self.alg][1]())

    def _cose_public_key(self) -> bytes:
        public_key = self.private_key.public_key()
        if self.alg == EDDSA:
            # COSE OKP key (RFC 9053): kty=OKP, alg=EdDSA, crv=Ed25519, x.
            cose = {1: 1, 3: EDDSA, -1: 6, -2: public_key.public_bytes_raw()}
        elif self.alg == RS256:
            # COSE RSA key (RFC 8230): kty=RSA, alg=RS256, n, e.
            numbers = public_key.public_numbers()
            cose = {
                1: 3,
                3: RS256,
                -1: numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big"),
                -2: numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big"),
            }
        else:
            # COSE EC2 key (RFC 9053): kty=EC2, alg=ES256 or ES384,
            # crv=P-256 or P-384, x, y.
            crv, curve, _ = _EC2_PARAMS[self.alg]
            size = (curve.key_size + 7) // 8
            numbers = public_key.public_numbers()
            cose = {
                1: 2,
                3: self.alg,
                -1: crv,
                -2: numbers.x.to_bytes(size, "big"),
                -3: numbers.y.to_bytes(size, "big"),
            }
        return cbor2.dumps(cose, canonical=True)

    def _sign(self, data: bytes) -> bytes:
        if self.alg == EDDSA:
            return self.private_key.sign(data)
        if self.alg == RS256:
            return self.private_key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        return self.private_key.sign(data, ec.ECDSA(_EC2_PARAMS[self.alg][2]()))

    def create(self, options: dict, origin: str) -> dict:
        """Create a credential and return the PublicKeyCredential (attestation)."""
        public_key = options["publicKey"]
        if {"alg": self.alg, "type": "public-key"} not in public_key["pubKeyCredParams"]:
            raise ValueError(f"pubKeyCredParams does not include algorithm {self.alg}")
        if public_key.get("attestation") not in (None, "none"):
            raise ValueError("only 'none' attestation is supported")

        self.credential_id = os.urandom(32)
        self.private_key = self._generate_private_key()
        self.rp_id = public_key["rp"]["id"]
        self.user_handle = public_key["user"]["id"]

        client_data = {
            "type": "webauthn.create",
            "challenge": _b64url(public_key["challenge"]),
            "origin": origin,
            "crossOrigin": False,
        }
        auth_data = (
            _sha256(self.rp_id.encode("ascii"))
            + bytes([FLAG_USER_PRESENT | _FLAG_ATTESTED_DATA])
            + pack(">I", self.sign_count)
            + self.aaguid
            + pack(">H", len(self.credential_id))
            + self.credential_id
            + self._cose_public_key()
        )
        attestation_object = {"fmt": "none", "attStmt": {}, "authData": auth_data}

        return {
            "id": urlsafe_b64encode(self.credential_id),
            "rawId": self.credential_id,
            "response": {
                "clientDataJSON": _client_data_json(client_data),
                "attestationObject": cbor2.dumps(attestation_object, canonical=True),
            },
            "type": "public-key",
        }

    def get(self, options: dict, origin: str) -> dict:
        """Sign a challenge and return the PublicKeyCredential (assertion)."""
        public_key = options["publicKey"]
        if self.rp_id != public_key["rpId"]:
            raise ValueError("requested rpId does not match the stored credential")

        self.sign_count += 1
        client_data = _client_data_json(
            {
                "type": "webauthn.get",
                "challenge": _b64url(public_key["challenge"]),
                "origin": origin,
                "crossOrigin": False,
            }
        )
        authenticator_data = (
            _sha256(self.rp_id.encode("ascii"))
            + bytes([self.assertion_flags])
            + pack(">I", self.sign_count)
        )
        signature = self._sign(authenticator_data + _sha256(client_data))

        return {
            "id": urlsafe_b64encode(self.credential_id),
            "rawId": self.credential_id,
            "response": {
                "authenticatorData": authenticator_data,
                "clientDataJSON": client_data,
                "signature": signature,
                "userHandle": self.user_handle,
            },
            "type": "public-key",
        }
