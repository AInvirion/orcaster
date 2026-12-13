import json
import logging

import cbor2
import pytest
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig
from orcaster_server.auth.service.passkey import (
    begin_registration,
    complete_registration,
)
from tests.soft_webauthn_device import SoftWebauthnDevice

CFG = AuthConfig(rp_id="localhost", rp_name="Test", origin="https://localhost")


# Credential public keys that "none" attestation accepts but py_webauthn can
# never use to verify a login. The marker detects a leak of the key into the log.
_KEY_MARKER = b"REGISTERED-KEY-MARKER"
_P256_GX = bytes.fromhex("6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296")
_P256_GY = bytes.fromhex("4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5")
_UNUSABLE_KEYS = {
    "unknown_curve": cbor2.dumps({1: 2, 3: -7, -1: 99, -2: _KEY_MARKER.ljust(32), -3: _P256_GY}),
    "off_curve_point": cbor2.dumps(
        {1: 2, 3: -7, -1: 1, -2: _KEY_MARKER.ljust(32), -3: b"\x02" * 32}
    ),
    "ec2_with_eddsa_alg": cbor2.dumps(
        {1: 2, 3: -8, -1: 1, -2: _P256_GX, -3: _P256_GY, -4: _KEY_MARKER}
    ),
}


class _UnusableKeyDevice(SoftWebauthnDevice):
    """Authenticator whose attestation carries a fixed, unusable public key."""

    def __init__(self, cose_key: bytes) -> None:
        super().__init__()
        self._cose_key = cose_key

    def _cose_public_key(self) -> bytes:
        return self._cose_key


async def _make_user(db_session) -> str:
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Ada') RETURNING id")
    )
    uid = str(row.scalar_one())
    await db_session.commit()
    return uid


@pytest.mark.asyncio
async def test_full_registration_persists_credential(db_session):
    uid = await _make_user(db_session)
    options_json, challenge_id = await begin_registration(
        db_session, CFG, user_id=uid, user_name="Ada"
    )
    await db_session.commit()

    device = SoftWebauthnDevice()
    options = json.loads(options_json)
    attestation = device.create({"publicKey": _to_soft_create_options(options)}, CFG.origin)

    cred = await complete_registration(
        db_session,
        CFG,
        challenge_id=challenge_id,
        user_id=uid,
        response=_attestation_to_json(attestation),
        label="MacBook",
    )
    await db_session.commit()
    assert cred is not None

    count = (
        await db_session.execute(
            text("SELECT count(*) FROM passkey_credentials WHERE user_id = :u"),
            {"u": uid},
        )
    ).scalar_one()
    assert count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", sorted(_UNUSABLE_KEYS))
async def test_registration_rejects_unusable_public_key(db_session, caplog, variant):
    # The attestation itself is valid; only the key it carries cannot verify
    # a signature. Registration is rejected before any write, with one WARNING
    # that names the class and not the key.
    uid = await _make_user(db_session)
    options_json, challenge_id = await begin_registration(
        db_session, CFG, user_id=uid, user_name="Ada"
    )
    await db_session.commit()
    device = _UnusableKeyDevice(_UNUSABLE_KEYS[variant])
    attestation = device.create(
        {"publicKey": _to_soft_create_options(json.loads(options_json))}, CFG.origin
    )

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        cred = await complete_registration(
            db_session,
            CFG,
            challenge_id=challenge_id,
            user_id=uid,
            response=_attestation_to_json(attestation),
            label=None,
        )
    await db_session.commit()

    assert cred is None
    records = [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "cannot verify assertions" in records[0].getMessage()
    assert _KEY_MARKER.decode() not in caplog.text
    count = await db_session.execute(text("SELECT count(*) FROM passkey_credentials"))
    assert count.scalar_one() == 0


# Keys that py_webauthn's own registration step fails to decode with a bare
# `KeyError`, before `_check_public_key_usable` runs.
_UNDECODABLE_KEYS = {
    "missing_kty": cbor2.dumps({3: -7, -1: 1, -2: _KEY_MARKER.ljust(32), -3: _P256_GY}),
    "ec2_missing_crv": cbor2.dumps({1: 2, 3: -7, -2: _KEY_MARKER.ljust(32), -3: _P256_GY}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", sorted(_UNDECODABLE_KEYS))
async def test_registration_rejects_undecodable_public_key(db_session, caplog, variant):
    # Before the fix these escaped `verify_registration` as `KeyError` (500).
    uid = await _make_user(db_session)
    options_json, challenge_id = await begin_registration(
        db_session, CFG, user_id=uid, user_name="Ada"
    )
    await db_session.commit()
    device = _UnusableKeyDevice(_UNDECODABLE_KEYS[variant])
    attestation = device.create(
        {"publicKey": _to_soft_create_options(json.loads(options_json))}, CFG.origin
    )

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        cred = await complete_registration(
            db_session,
            CFG,
            challenge_id=challenge_id,
            user_id=uid,
            response=_attestation_to_json(attestation),
            label=None,
        )
    await db_session.commit()

    assert cred is None
    records = [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "attestation rejected: KeyError" in records[0].getMessage()
    assert _KEY_MARKER.decode() not in caplog.text
    count = await db_session.execute(text("SELECT count(*) FROM passkey_credentials"))
    assert count.scalar_one() == 0


@pytest.mark.asyncio
async def test_registration_options_require_discoverable_credential(db_session):
    """Login is usernameless, so the credential must be discoverable."""
    uid = await _make_user(db_session)
    options_json, _ = await begin_registration(db_session, CFG, user_id=uid, user_name="Ada")
    await db_session.commit()

    selection = json.loads(options_json)["authenticatorSelection"]
    assert selection["residentKey"] == "required"
    assert selection["requireResidentKey"] is True
    # user_verification is unchanged: it is the py_webauthn default.
    assert selection["userVerification"] == "preferred"


@pytest.mark.asyncio
@pytest.mark.parametrize("attestation", ["invalid", "unusable_key", "valid"])
async def test_failed_register_complete_leaves_challenge_row(
    app_client, db_session, attestation, caplog
):
    # Unlike login, registration consumes its challenge inside the handler's
    # single transaction, without its own commit: a failed `register/complete`
    # rolls the consumption back and the challenge row stays until its TTL.
    # "invalid": the attestation is rejected (400). "unusable_key": the
    # attestation passes but its public key cannot verify a login (400).
    # "valid": the attestation passes but the invitation does not exist (410),
    # after the take.
    import base64

    from httpx import ASGITransport, AsyncClient

    from orcaster_server.config import settings
    from orcaster_server.main import app

    options_json, cid = await begin_registration(
        db_session, CFG, user_id="00000000-0000-0000-0000-000000000001", user_name="Ada"
    )
    await db_session.commit()
    if attestation in ("valid", "unusable_key"):
        device = (
            SoftWebauthnDevice()
            if attestation == "valid"
            else _UnusableKeyDevice(_UNUSABLE_KEYS["unknown_curve"])
        )
        att = device.create(
            {"publicKey": _to_soft_create_options(json.loads(options_json))},
            settings.webauthn_origin,
        )
        body = _attestation_to_json(att).encode()
        expected_status = 410 if attestation == "valid" else 400
    else:
        body = b"{}"
        expected_status = 400
    cookie = base64.urlsafe_b64encode(json.dumps({"cid": cid, "name": "Ada"}).encode()).decode()

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    caplog.set_level(logging.INFO, logger="orcaster_server.auth.service.passkey")
    async with AsyncClient(
        transport=transport, base_url="http://test", cookies={"webauthn_challenge": cookie}
    ) as client:
        res = await client.post("/auth/accept/no-such-token/register/complete", content=body)

    assert res.status_code == expected_status
    # The 400 must come from the attestation check, after the take; the cookie
    # parse or a malformed cid would also give 400 without consuming anything.
    rejected = [r for r in caplog.records if "attestation rejected" in r.getMessage()]
    assert len(rejected) == (1 if attestation == "invalid" else 0)
    unusable = [r for r in caplog.records if "cannot verify assertions" in r.getMessage()]
    assert len(unusable) == (1 if attestation == "unusable_key" else 0)
    assert "session=" not in res.headers.get("set-cookie", "")
    await db_session.rollback()
    left = await db_session.execute(
        text("SELECT count(*) FROM webauthn_challenges WHERE id = :id"), {"id": cid}
    )
    assert left.scalar_one() == 1
    for table in ("users", "passkey_credentials", "sessions"):
        rows = await db_session.execute(text(f"SELECT count(*) FROM {table}"))
        assert rows.scalar_one() == 0, table


def _to_soft_create_options(options: dict) -> dict:
    """Adapt the py_webauthn JSON to the shape SoftWebauthnDevice consumes."""
    import base64

    def b64url_to_bytes(s: str) -> bytes:
        pad = "=" * (-len(s) % 4)
        return base64.urlsafe_b64decode(s + pad)

    opts = dict(options)
    opts["challenge"] = b64url_to_bytes(options["challenge"])
    opts["user"] = dict(options["user"])
    opts["user"]["id"] = b64url_to_bytes(options["user"]["id"])
    return opts


def _attestation_to_json(att: dict) -> str:
    """Serialize the SoftWebauthnDevice attestation to the JSON py_webauthn expects."""
    import base64

    def b(x: bytes) -> str:
        return base64.urlsafe_b64encode(x).decode().rstrip("=")

    return json.dumps(
        {
            "id": b(att["rawId"]),
            "rawId": b(att["rawId"]),
            "type": att["type"],
            "response": {
                "clientDataJSON": b(att["response"]["clientDataJSON"]),
                "attestationObject": b(att["response"]["attestationObject"]),
            },
            "clientExtensionResults": {},
        }
    )
