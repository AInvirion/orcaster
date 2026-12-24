import json
import logging

import cbor2
import pytest
from sqlalchemy import text

from orcaster_server.auth.service.passkey import (
    begin_registration,
    complete_registration,
)
from tests.auth.passkey_helpers import CFG, attestation_to_json, to_soft_create_options
from tests.soft_webauthn_device import EDDSA, ES256, ES384, RS256, SoftWebauthnDevice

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
# Exception class `_check_public_key_usable` raises for each key above; the
# registration WARNING names it.
_UNUSABLE_KEY_ERRORS = {
    "unknown_curve": "UnsupportedEC2Curve",
    "off_curve_point": "ValueError",
    "ec2_with_eddsa_alg": "UnsupportedAlgorithm",
}


class _UnusableKeyDevice(SoftWebauthnDevice):
    """Authenticator whose attestation carries a fixed, unusable public key."""

    def __init__(self, cose_key: bytes) -> None:
        super().__init__()
        self._cose_key = cose_key

    def _cose_public_key(self) -> bytes:
        return self._cose_key


# Every algorithm the server offers in pubKeyCredParams, in the offered order.
# `test_registration_offers_only_covered_algs` fails when the offered list
# changes (a new py_webauthn default), so no offered algorithm goes without a
# registration and a login test.
COVERED_ALGS = [ES384, EDDSA, ES256, RS256]


async def _make_user(db_session) -> str:
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Ada') RETURNING id")
    )
    uid = str(row.scalar_one())
    await db_session.commit()
    return uid


@pytest.mark.asyncio
async def test_registration_offers_only_covered_algs(db_session):
    uid = await _make_user(db_session)
    options_json, _ = await begin_registration(db_session, CFG, user_id=uid, user_name="Ada")
    await db_session.commit()

    offered = [p["alg"] for p in json.loads(options_json)["pubKeyCredParams"]]
    assert offered == COVERED_ALGS


@pytest.mark.asyncio
@pytest.mark.parametrize("alg", COVERED_ALGS)
async def test_full_registration_persists_credential(db_session, caplog, alg):
    # Every algorithm offered in pubKeyCredParams (see COVERED_ALGS) must pass
    # `_check_public_key_usable`, not only ES256.
    uid = await _make_user(db_session)
    options_json, challenge_id = await begin_registration(
        db_session, CFG, user_id=uid, user_name="Ada"
    )
    await db_session.commit()

    device = SoftWebauthnDevice(alg)
    options = json.loads(options_json)
    attestation = device.create({"publicKey": to_soft_create_options(options)}, CFG.origin)

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        cred = await complete_registration(
            db_session,
            CFG,
            challenge_id=challenge_id,
            user_id=uid,
            response=attestation_to_json(attestation),
            label="MacBook",
        )
    await db_session.commit()
    assert cred is not None
    assert [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"] == []
    stored_alg = cbor2.loads(cred.public_key_cose)[3]
    assert stored_alg == alg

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
        {"publicKey": to_soft_create_options(json.loads(options_json))}, CFG.origin
    )

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        cred = await complete_registration(
            db_session,
            CFG,
            challenge_id=challenge_id,
            user_id=uid,
            response=attestation_to_json(attestation),
            label=None,
        )
    await db_session.commit()

    assert cred is None
    records = [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "cannot verify assertions" in records[0].getMessage()
    assert records[0].getMessage().endswith(f": {_UNUSABLE_KEY_ERRORS[variant]}")
    assert _KEY_MARKER.decode() not in caplog.text
    count = await db_session.execute(text("SELECT count(*) FROM passkey_credentials"))
    assert count.scalar_one() == 0


# Keys that py_webauthn's own registration step fails to decode, before
# `_check_public_key_usable` runs. py_webauthn wraps the decode error
# (`InvalidPublicKeyStructure`) in `InvalidRegistrationResponse`.
_UNDECODABLE_KEYS = {
    "missing_kty": cbor2.dumps({3: -7, -1: 1, -2: _KEY_MARKER.ljust(32), -3: _P256_GY}),
    "ec2_missing_crv": cbor2.dumps({1: 2, 3: -7, -2: _KEY_MARKER.ljust(32), -3: _P256_GY}),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", sorted(_UNDECODABLE_KEYS))
async def test_registration_rejects_undecodable_public_key(db_session, caplog, variant):
    # Rejected with the generic 400 path (None), never a 500. Older
    # py_webauthn raised a bare `KeyError` here, which used to escape
    # `verify_registration`; the WARNING now names the wrapper and its cause.
    uid = await _make_user(db_session)
    options_json, challenge_id = await begin_registration(
        db_session, CFG, user_id=uid, user_name="Ada"
    )
    await db_session.commit()
    device = _UnusableKeyDevice(_UNDECODABLE_KEYS[variant])
    attestation = device.create(
        {"publicKey": to_soft_create_options(json.loads(options_json))}, CFG.origin
    )

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        cred = await complete_registration(
            db_session,
            CFG,
            challenge_id=challenge_id,
            user_id=uid,
            response=attestation_to_json(attestation),
            label=None,
        )
    await db_session.commit()

    assert cred is None
    records = [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert (
        "attestation rejected: InvalidRegistrationResponse (InvalidPublicKeyStructure)"
        in records[0].getMessage()
    )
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
@pytest.mark.parametrize("attestation", ["invalid", "undecodable_key", "unusable_key", "valid"])
async def test_failed_register_complete_leaves_challenge_row(
    app_client, db_session, attestation, caplog
):
    # Unlike login, registration consumes its challenge inside the handler's
    # single transaction, without its own commit: a failed `register/complete`
    # rolls the consumption back and the challenge row stays until its TTL.
    # "invalid": the attestation is rejected (400). "undecodable_key": the
    # library cannot decode the credential key and rejects the attestation
    # (400, not a 500). "unusable_key": the
    # attestation passes but its public key cannot verify a login (400).
    # "valid": the attestation passes but the invitation does not exist (410),
    # after the take.
    import base64

    from httpx import ASGITransport, AsyncClient

    from orcaster_server.main import _auth, app

    # The challenge is completed through the app: begin and sign with its config.
    options_json, cid = await begin_registration(
        db_session, _auth.config, user_id="00000000-0000-0000-0000-000000000001", user_name="Ada"
    )
    await db_session.commit()
    if attestation in ("valid", "undecodable_key", "unusable_key"):
        device = {
            "valid": lambda: SoftWebauthnDevice(),
            "undecodable_key": lambda: _UnusableKeyDevice(_UNDECODABLE_KEYS["missing_kty"]),
            "unusable_key": lambda: _UnusableKeyDevice(_UNUSABLE_KEYS["unknown_curve"]),
        }[attestation]()
        att = device.create(
            {"publicKey": to_soft_create_options(json.loads(options_json))},
            _auth.config.origin,
        )
        body = attestation_to_json(att).encode()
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
    assert len(rejected) == (1 if attestation in ("invalid", "undecodable_key") else 0)
    assert all(r.levelno == logging.WARNING for r in rejected)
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
