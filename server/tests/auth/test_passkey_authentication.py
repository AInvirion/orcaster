import contextlib
import json
import logging

import cbor2
import pytest
import webauthn
from sqlalchemy import text
from webauthn.helpers.exceptions import InvalidBackupFlags

from orcaster_server.auth.config import AuthConfig
from orcaster_server.auth.service.passkey import (
    begin_authentication,
    begin_registration,
    complete_authentication,
    complete_registration,
)
from tests.auth.test_passkey_registration import (
    _attestation_to_json,
    _to_soft_create_options,
)
from tests.soft_webauthn_device import SoftWebauthnDevice

CFG = AuthConfig(rp_id="localhost", rp_name="Test", origin="https://localhost")


async def _register(db_session, device: SoftWebauthnDevice) -> str:
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Ada') RETURNING id")
    )
    uid = str(row.scalar_one())
    await db_session.commit()
    opts_json, cid = await begin_registration(db_session, CFG, user_id=uid, user_name="Ada")
    await db_session.commit()
    att = device.create({"publicKey": _to_soft_create_options(json.loads(opts_json))}, CFG.origin)
    await complete_registration(
        db_session,
        CFG,
        challenge_id=cid,
        user_id=uid,
        response=_attestation_to_json(att),
        label=None,
    )
    await db_session.commit()
    return uid


def _assertion_to_json(ass: dict) -> str:
    import base64

    def b(x: bytes) -> str:
        return base64.urlsafe_b64encode(x).decode().rstrip("=")

    user_handle = ass["response"]["userHandle"]
    return json.dumps(
        {
            "id": b(ass["rawId"]),
            "rawId": b(ass["rawId"]),
            "type": ass["type"],
            "response": {
                "clientDataJSON": b(ass["response"]["clientDataJSON"]),
                "authenticatorData": b(ass["response"]["authenticatorData"]),
                "signature": b(ass["response"]["signature"]),
                "userHandle": b(user_handle) if user_handle is not None else None,
            },
            "clientExtensionResults": {},
        }
    )


def _to_soft_get_options(options: dict) -> dict:
    import base64

    def b64url_to_bytes(s: str) -> bytes:
        pad = "=" * (-len(s) % 4)
        return base64.urlsafe_b64decode(s + pad)

    opts = dict(options)
    opts["challenge"] = b64url_to_bytes(options["challenge"])
    return opts


@pytest.mark.asyncio
async def test_authentication_returns_user_id(db_session):
    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)

    opts_json, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()
    assertion = device.get({"publicKey": _to_soft_get_options(json.loads(opts_json))}, CFG.origin)

    result = await complete_authentication(
        db_session, CFG, challenge_id=cid, response=_assertion_to_json(assertion)
    )
    await db_session.commit()
    assert result == uid


@pytest.mark.asyncio
async def test_authentication_bad_challenge_returns_none(db_session):
    result = await complete_authentication(
        db_session,
        CFG,
        challenge_id="00000000-0000-0000-0000-000000000000",
        response="{}",
    )
    assert result is None


async def _assertion_for(db_session, device: SoftWebauthnDevice, origin: str):
    """Start a ceremony and sign the assertion with the given origin."""
    opts_json, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()
    options = json.loads(opts_json)
    assertion = device.get({"publicKey": _to_soft_get_options(options)}, origin)
    return cid, options["challenge"], _assertion_to_json(assertion)


def _passkey_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "orcaster_server.auth.service.passkey"]


@pytest.mark.asyncio
async def test_rejected_assertion_is_logged_without_secrets(db_session, caplog):
    # An invalid assertion still returns None (the router answers the same
    # generic 401), but the reason is logged at WARNING.
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, challenge, response = await _assertion_for(db_session, device, "https://evil.example")

    with caplog.at_level(logging.WARNING, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result is None
    records = _passkey_records(caplog)
    assert len(records) == 1
    rec = records[0]
    assert rec.levelno == logging.WARNING
    assert rec.exc_info is None
    msg = rec.getMessage()
    assert "InvalidAuthenticationResponse" in msg
    assert "origin" in msg
    # Never ceremony material: neither the challenge nor the raw response.
    parsed = json.loads(response)
    for secret in (
        challenge,
        parsed["rawId"],
        parsed["response"]["clientDataJSON"],
        parsed["response"]["authenticatorData"],
        parsed["response"]["signature"],
    ):
        assert secret not in caplog.text


@pytest.mark.asyncio
async def test_unexpected_verify_error_propagates(db_session, caplog, monkeypatch):
    # An exception unrelated to py_webauthn is not mistaken for an invalid
    # assertion: it propagates (the request ends in 500) and leaves a single
    # short ERROR line, without exc_info (uvicorn records the traceback).
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    def boom(**_kwargs):
        raise RuntimeError("broken stored key")

    monkeypatch.setattr(webauthn, "verify_authentication_response", boom)
    with (
        caplog.at_level(logging.WARNING, logger="orcaster_server.auth.service.passkey"),
        pytest.raises(RuntimeError, match="broken stored key"),
    ):
        await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    records = _passkey_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.ERROR
    assert records[0].exc_info is None
    assert "broken stored key" not in records[0].getMessage()


@pytest.mark.asyncio
async def test_login_complete_unexpected_verify_error_returns_generic_500(
    app_client, db_session, monkeypatch
):
    # Over HTTP: the unexpected error comes out as a 500 with Starlette's generic
    # body, with no traceback or exception text. The challenge was already
    # consumed (own commit after the take): the request rollback does not
    # resurrect it.
    from httpx import ASGITransport, AsyncClient

    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    await _register(db_session, device)

    begin = await app_client.post("/auth/login/begin")
    assert begin.status_code == 200
    cid = begin.cookies["webauthn_challenge"]
    options = begin.json()
    assertion = device.get({"publicKey": _to_soft_get_options(options)}, CFG.origin)
    body = _assertion_to_json(assertion)

    def boom(**_kwargs):
        raise RuntimeError("SECRET-INTERNAL-DETAIL")

    monkeypatch.setattr(webauthn, "verify_authentication_response", boom)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", cookies={"webauthn_challenge": cid}
    ) as client:
        res = await client.post("/auth/login/complete", content=body)

    assert res.status_code == 500
    assert res.text == "Internal Server Error"
    assert "SECRET-INTERNAL-DETAIL" not in res.text
    assert "Traceback" not in res.text
    assert "RuntimeError" not in res.text
    assert "session=" not in res.headers.get("set-cookie", "")

    left = await db_session.execute(
        text("SELECT count(*) FROM webauthn_challenges WHERE id = :id"), {"id": cid}
    )
    assert left.scalar_one() == 0


@pytest.mark.asyncio
async def test_valid_assertion_logs_nothing(db_session, caplog):
    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result == uid
    assert not _passkey_records(caplog)


@pytest.mark.asyncio
async def test_rejected_assertion_log_is_bounded_and_single_line(db_session, caplog):
    # The py_webauthn message quotes the client origin: a huge origin with a
    # newline cannot inflate the log or forge a new line.
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    hostile = "https://evil.example/" + "a" * 100_000 + "\nCRITICAL forged line"
    cid, _, response = await _assertion_for(db_session, device, hostile)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result is None
    records = _passkey_records(caplog)
    assert len(records) == 1
    msg = records[0].getMessage()
    assert "InvalidAuthenticationResponse" in msg
    assert "\n" not in msg
    assert "forged line" not in msg
    assert len(msg) < 600


# Stored public keys that py_webauthn cannot use. The marker is in every
# variant so that a leak of the stored key into the log can be detected.
_STORED_KEY_MARKER = b"STORED-KEY-MARKER"
_UNUSABLE_STORED_KEYS = {
    # CBOR map with no key type (kty null): InvalidPublicKeyStructure.
    "no_key_type": cbor2.dumps({1: None, 3: -7, -2: _STORED_KEY_MARKER}),
    # Unknown key type; the library quotes it in its message: UnsupportedPublicKeyType.
    "unsupported_key_type": cbor2.dumps({1: _STORED_KEY_MARKER, 3: -7}),
    # EC2 key on an unknown curve; registration accepts it: UnsupportedEC2Curve.
    "unsupported_curve": cbor2.dumps(
        {1: 2, 3: -7, -1: 99, -2: _STORED_KEY_MARKER.ljust(32, b"x"), -3: b"\x02" * 32}
    ),
    # CBOR map without the kty entry at all: KeyError inside the library.
    "missing_key_type": cbor2.dumps({3: -7, -2: _STORED_KEY_MARKER}),
    # Empty column: IndexError inside the library.
    "empty": b"",
    # Bytes that are not CBOR: InvalidCBORData.
    "not_cbor": b"\xff" + _STORED_KEY_MARKER,
    # P-256 point that is not on the curve: ValueError from cryptography.
    "off_curve_point": cbor2.dumps(
        {1: 2, 3: -7, -1: 1, -2: _STORED_KEY_MARKER.ljust(32, b"x"), -3: b"\x02" * 32}
    ),
    # Valid P-256 point with the EdDSA alg: UnsupportedAlgorithm at signature time.
    "ec2_with_eddsa_alg": cbor2.dumps(
        {
            1: 2,
            3: -8,
            -1: 1,
            -2: bytes.fromhex("6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"),
            -3: bytes.fromhex("4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"),
            -4: _STORED_KEY_MARKER,
        }
    ),
    # OKP key with an ECDSA alg: UnsupportedPublicKey.
    "okp_with_ecdsa_alg": cbor2.dumps({1: 1, 3: -7, -1: 6, -2: _STORED_KEY_MARKER.ljust(32)}),
}


async def _corrupt_stored_key(db_session, key: bytes) -> None:
    await db_session.execute(
        text("UPDATE passkey_credentials SET public_key_cose = :k"), {"k": key}
    )
    await db_session.commit()


def _assert_single_stored_key_error(records, exc_name: str) -> None:
    assert len(records) == 1
    rec = records[0]
    assert rec.levelno == logging.ERROR
    assert rec.exc_info is None
    msg = rec.getMessage()
    assert exc_name in msg
    assert _STORED_KEY_MARKER.decode() not in msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "exc_name"),
    [
        ("no_key_type", "InvalidPublicKeyStructure"),
        ("unsupported_key_type", "UnsupportedPublicKeyType"),
        ("unsupported_curve", "UnsupportedEC2Curve"),
        ("missing_key_type", "KeyError"),
        ("empty", "IndexError"),
        ("not_cbor", "InvalidCBORData"),
        ("off_curve_point", "ValueError"),
        ("ec2_with_eddsa_alg", "UnsupportedAlgorithm"),
        ("okp_with_ecdsa_alg", "UnsupportedPublicKey"),
    ],
)
async def test_unusable_stored_key_logs_error_with_db_ids(db_session, caplog, variant, exc_name):
    # A stored key the library cannot use is a server data problem, not a
    # client failure: one ERROR with the DB ids and the class name only (the
    # library text may quote the stored key). The login still fails closed.
    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)
    await _corrupt_stored_key(db_session, _UNUSABLE_STORED_KEYS[variant])
    cred_id = (await db_session.execute(text("SELECT id FROM passkey_credentials"))).scalar_one()

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result is None
    records = _passkey_records(caplog)
    _assert_single_stored_key_error(records, exc_name)
    msg = records[0].getMessage()
    assert str(cred_id) in msg
    assert uid in msg
    assert _STORED_KEY_MARKER.decode() not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "exc_name"),
    [
        ("no_key_type", "InvalidPublicKeyStructure"),
        # These raised outside WebAuthnException and ended in a 500.
        ("missing_key_type", "KeyError"),
        ("empty", "IndexError"),
        ("off_curve_point", "ValueError"),
    ],
)
async def test_login_complete_unusable_stored_key_is_401(
    app_client, db_session, caplog, variant, exc_name
):
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    await _corrupt_stored_key(db_session, _UNUSABLE_STORED_KEYS[variant])

    begin = await app_client.post("/auth/login/begin")
    assert begin.status_code == 200
    cid = begin.cookies["webauthn_challenge"]
    from orcaster_server.config import settings
    from orcaster_server.main import app

    # Signed with the origin of the app config, so that only the stored key fails.
    assertion = device.get(
        {"publicKey": _to_soft_get_options(begin.json())}, settings.webauthn_origin
    )

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        res = await _post_complete(app, cid, _assertion_to_json(assertion).encode())

    assert res.status_code == 401
    assert res.json() == {"ok": False}
    assert "session=" not in res.headers.get("set-cookie", "")
    _assert_single_stored_key_error(_passkey_records(caplog), exc_name)


@pytest.mark.asyncio
async def test_invalid_backup_flags_is_a_client_warning(db_session, caplog, monkeypatch):
    # The backup flags come from the signed authenticator data the client
    # sent: a client failure, WARNING as any other rejected assertion.
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    def bad_flags(**_kwargs):
        raise InvalidBackupFlags("backup state set without backup eligibility")

    monkeypatch.setattr(webauthn, "verify_authentication_response", bad_flags)
    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result is None
    records = _passkey_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert "assertion rejected" in records[0].getMessage()
    assert "InvalidBackupFlags" in records[0].getMessage()


async def _count_challenges(db_session) -> int:
    await db_session.rollback()
    res = await db_session.execute(text("SELECT count(*) FROM webauthn_challenges"))
    return res.scalar_one()


@pytest.mark.asyncio
async def test_concurrent_take_challenge_has_single_winner(db_session):
    # An unchecked SELECT + DELETE let two requests with the same challenge both
    # receive it. With DELETE ... RETURNING only one wins.
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from orcaster_server.auth.service.passkey import _take_challenge

    _, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)

    async def take() -> bytes | None:
        async with maker() as s:
            got = await _take_challenge(s, cid, "authentication")
            await asyncio.sleep(0.2)  # keeps the tx open: the other waits for the lock
            await s.commit()
            return got

    results = await asyncio.gather(take(), take())
    assert sum(r is not None for r in results) == 1


@pytest.mark.asyncio
async def test_take_challenge_expired_is_consumed_and_rejected(db_session):
    _, cid = await begin_authentication(db_session, CFG)
    await db_session.execute(
        text("UPDATE webauthn_challenges SET expires_at = now() - interval '1 second'")
    )
    await db_session.commit()

    from orcaster_server.auth.service.passkey import _take_challenge

    assert await _take_challenge(db_session, cid, "authentication") is None
    await db_session.commit()
    assert await _count_challenges(db_session) == 0


async def _post_complete(app, cid: str, content: bytes):
    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", cookies={"webauthn_challenge": cid}
    ) as client:
        return await client.post("/auth/login/complete", content=content)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"not json",
        b"[]",
        b'{"id": 1}',
        b'{"id": "x", "rawId": "x", "type": "public-key", "response": {}}',
        b"\xff\xfe\x00 not utf-8",
        b"[" * 200_000,
    ],
)
async def test_login_complete_malformed_body_is_401_and_consumes_challenge(
    app_client, db_session, caplog, body
):
    # A malformed body must give the same 401 as any rejected login, with a
    # single bounded WARNING and no traceback; the challenge is left consumed.
    from orcaster_server.main import app

    _, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()

    with caplog.at_level(logging.WARNING):
        res = await _post_complete(app, cid, body)

    assert res.status_code == 401
    assert res.json() == {"ok": False}
    assert "session=" not in res.headers.get("set-cookie", "")
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1
    assert records[0].name == "orcaster_server.auth.service.passkey"
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    assert len(records[0].getMessage()) < 600
    assert await _count_challenges(db_session) == 0


@pytest.mark.asyncio
async def test_login_complete_huge_malformed_body_log_is_bounded(app_client, db_session, caplog):
    from orcaster_server.main import app

    _, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()
    with caplog.at_level(logging.WARNING):
        res = await _post_complete(app, cid, b"{" + b"a" * 100_000 + b"\nCRITICAL forged")

    assert res.status_code == 401
    msgs = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(msgs) == 1
    assert "\n" not in msgs[0]
    assert len(msgs[0]) < 600


@pytest.mark.asyncio
async def test_begin_purges_expired_challenges(db_session):
    # Table bound: begin purges the expired ones on insert.
    for _ in range(3):
        await begin_authentication(db_session, CFG)
    await db_session.execute(
        text("UPDATE webauthn_challenges SET expires_at = now() - interval '1 second'")
    )
    await db_session.commit()

    await begin_authentication(db_session, CFG)
    await db_session.commit()
    assert await _count_challenges(db_session) == 1


@pytest.mark.asyncio
async def test_begin_caps_pending_challenges_evicting_oldest(db_session):
    cfg = AuthConfig(
        rp_id="localhost", rp_name="Test", origin="https://localhost", challenge_max_pending=5
    )
    ids = []
    for _ in range(12):
        _, cid = await begin_authentication(db_session, cfg)
        await db_session.commit()
        ids.append(cid)

    assert await _count_challenges(db_session) == 5
    rows = await db_session.execute(text("SELECT id::text FROM webauthn_challenges"))
    assert {r[0] for r in rows} == set(ids[-5:])


# --- non-canonical challenge ids (client-controlled cookie) -------------------


def _cookie_variants(cid: str) -> dict[str, str]:
    """Forms that `uuid.UUID()` accepts (or not) but the server never emits."""
    return {
        "braces": "{" + cid + "}",
        "urn": "urn:uuid:" + cid,
        "uppercase": cid.upper(),
        "no_hyphens": cid.replace("-", ""),
        "not_a_uuid": "abc",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["braces", "urn", "uppercase", "no_hyphens", "not_a_uuid"])
async def test_login_complete_non_canonical_challenge_id_is_401(
    app_client, db_session, caplog, variant
):
    # `{<uuid>}` and `urn:uuid:<uuid>` would pass the `uuid.UUID()` guard and
    # asyncpg would reject them (anonymous 500). Only the form we emit is valid:
    # lowercase hyphenated UUID. The rejection is the generic 401, with a single
    # bounded WARNING that does not quote the cookie, and it leaves the real
    # challenge untouched.
    from orcaster_server.main import app

    _, cid = await begin_authentication(db_session, CFG)
    await db_session.commit()
    raw = _cookie_variants(cid)[variant]

    with caplog.at_level(logging.WARNING):
        res = await _post_complete(app, raw, b"{}")

    assert res.status_code == 401
    assert res.json() == {"ok": False}
    assert "session=" not in res.headers.get("set-cookie", "")
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1
    assert records[0].name == "orcaster_server.auth.service.passkey"
    assert records[0].levelno == logging.WARNING
    assert records[0].exc_info is None
    assert "malformed challenge id" in records[0].getMessage()
    assert len(records[0].getMessage()) < 200
    assert raw not in caplog.text
    assert await _count_challenges(db_session) == 1


@pytest.mark.asyncio
async def test_login_complete_empty_challenge_cookie_is_400_like_missing(app_client, caplog):
    # An empty cookie is the same as a missing one: the earlier branch (400),
    # before touching the DB and without a log.
    from orcaster_server.main import app

    with caplog.at_level(logging.WARNING):
        res = await _post_complete(app, "", b"{}")

    assert res.status_code == 400
    assert res.json() == {"ok": False}
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def _registration_cookie(cid) -> str:
    import base64

    raw = json.dumps({"cid": cid, "name": "Ada"}).encode()
    return base64.urlsafe_b64encode(raw).decode()


async def _post_register_complete(app, cookie: str):
    from httpx import ASGITransport, AsyncClient

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(
        transport=transport, base_url="http://test", cookies={"webauthn_challenge": cookie}
    ) as client:
        return await client.post("/auth/accept/no-such-token/register/complete", content=b"{}")


@pytest.mark.asyncio
async def test_register_complete_unknown_challenge_is_400(app_client, db_session):
    # Baseline: a canonical UUID challenge that does not exist gives 400 and
    # leaves no user (the single transaction is rolled back).
    import uuid

    from orcaster_server.main import app

    res = await _post_register_complete(app, _registration_cookie(str(uuid.uuid4())))

    assert res.status_code == 400
    assert res.json() == {"ok": False}
    users = await db_session.execute(text("SELECT count(*) FROM users"))
    assert users.scalar_one() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cid",
    [None, 123, ["x"], {"a": 1}, True, "abc", "{12345678-1234-1234-1234-123456789abc}"],
    ids=["null", "int", "list", "dict", "bool", "not_a_uuid", "braces"],
)
async def test_register_complete_malformed_cid_is_400_like_unknown(
    app_client, db_session, caplog, cid
):
    # `cid: null` would give 400 and the `uuid.UUID(None)` guard turned it into
    # a 500 (TypeError); the other non-str values and `{<uuid>}` gave 500 from a
    # DB error. All are an unknown challenge: the same 400, with a single bounded
    # WARNING, no 500 and no user left behind.
    from orcaster_server.main import app

    with caplog.at_level(logging.WARNING):
        res = await _post_register_complete(app, _registration_cookie(cid))

    assert res.status_code == 400
    assert res.json() == {"ok": False}
    records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(records) == 1
    assert records[0].name == "orcaster_server.auth.service.passkey"
    assert records[0].getMessage() == "passkey registration: malformed challenge id"
    users = await db_session.execute(text("SELECT count(*) FROM users"))
    assert users.scalar_one() == 0


# --- challenge_max_pending ----------------------------------------------------


@pytest.mark.parametrize("bad", [0, -5, True, 2.5, "5", None])
def test_challenge_max_pending_must_be_a_positive_int(bad):
    with pytest.raises(ValueError, match="challenge_max_pending"):
        AuthConfig(
            rp_id="localhost", rp_name="Test", origin="https://localhost", challenge_max_pending=bad
        )


@pytest.mark.asyncio
async def test_challenge_cap_of_one_keeps_only_the_newest_row_per_kind(db_session):
    cfg = AuthConfig(
        rp_id="localhost", rp_name="Test", origin="https://localhost", challenge_max_pending=1
    )
    _, reg_id = await begin_registration(db_session, cfg, user_id="u1", user_name="Ada")
    await db_session.commit()
    _, first = await begin_authentication(db_session, cfg)
    await db_session.commit()
    _, second = await begin_authentication(db_session, cfg)
    await db_session.commit()

    rows = await db_session.execute(text("SELECT id::text, kind FROM webauthn_challenges"))
    got = {(r[0], r[1]) for r in rows}
    # Only one pending per kind: the newest of each; kinds do not evict each other.
    assert got == {(reg_id, "registration"), (second, "authentication")}
    assert first not in {r[0] for r in got}


# --- sign_count: the stored counter never decreases ---------------------------


class _ZeroCounterDevice(SoftWebauthnDevice):
    """Synced passkey: signs every assertion with the counter at 0."""

    def get(self, options: dict, origin: str) -> dict:
        # `SoftWebauthnDevice.get` increments before packing the counter;
        # leaving it at -1 makes the assertion carry 0, like a synced
        # credential that keeps no count.
        self.sign_count = -1
        return super().get(options, origin)


async def _credential_row(db_session):
    await db_session.rollback()
    res = await db_session.execute(text("SELECT sign_count, last_used_at FROM passkey_credentials"))
    return res.one()


async def _wait_for_lock_waiter(db_session, holder_pid: int, task, timeout: float = 10.0) -> None:
    """Wait until a backend is blocked by a lock that `holder_pid` holds.

    Polls `pg_blocking_pids` instead of sleeping a fixed time: the check is
    ready as soon as the blocked UPDATE reaches the row lock, however slow
    the machine. Only waits on `holder_pid` (the backend with the open
    transaction) count, so a lock wait of another connection or test run on
    the same database cannot end the wait early. The waiter is not matched by
    its own pid: the session under test commits early and can change its
    pooled connection. Fails with a clear message on timeout or if `task`
    ends first.
    """
    import asyncio

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        # A new transaction per poll: pg_stat_activity is a per-transaction snapshot.
        await db_session.rollback()
        waiting = await db_session.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE :holder = ANY(pg_blocking_pids(pid))"
            ),
            {"holder": holder_pid},
        )
        if waiting.scalar_one() > 0:
            await db_session.rollback()
            return
        if task.done():
            pytest.fail(f"the second login finished without waiting on the row lock: {task!r}")
        if loop.time() >= deadline:
            pytest.fail(f"no backend waited on a lock of backend {holder_pid} within {timeout}s")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_concurrent_logins_never_move_sign_count_backwards(db_session):
    # A plain `SET sign_count = <new>` let the login that commits last write its
    # counter even if lower, and a stored count that goes backwards accepts an
    # already-seen assertion again.
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)
    # An authenticator with a real counter (a security key) sitting at 5.
    await db_session.execute(text("UPDATE passkey_credentials SET sign_count = 5"))
    await db_session.commit()
    device.sign_count = 5

    # Two ceremonies: the first assertion carries 6 and the second 7. Both
    # verify against 5, the stored count both of them see.
    opts_low, cid_low = await begin_authentication(db_session, CFG)
    opts_high, cid_high = await begin_authentication(db_session, CFG)
    await db_session.commit()
    resp_low = _assertion_to_json(
        device.get({"publicKey": _to_soft_get_options(json.loads(opts_low))}, CFG.origin)
    )
    resp_high = _assertion_to_json(
        device.get({"publicKey": _to_soft_get_options(json.loads(opts_high))}, CFG.origin)
    )

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as s_high, maker() as s_low:
        # The 7 verifies and leaves its UPDATE uncommitted: it holds the row lock.
        assert (
            await complete_authentication(s_high, CFG, challenge_id=cid_high, response=resp_high)
            == uid
        )
        # The backend that holds the row lock (its transaction stays open).
        high_pid = (await s_high.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        # The 6 reads the old count (nobody has committed yet), verifies, and its
        # UPDATE waits for that lock.
        low = asyncio.create_task(
            complete_authentication(s_low, CFG, challenge_id=cid_low, response=resp_low)
        )
        try:
            await _wait_for_lock_waiter(db_session, high_pid, low)
            assert not low.done()  # the mechanism: it is blocked on the lock, not finished
            await s_high.commit()  # the 7 is stored
            assert await low == uid  # the 6 login is still valid
            await s_low.commit()  # and its UPDATE lands afterwards
        finally:
            if not low.done():
                # A failed wait must not leave the login pending on the lock.
                await s_high.rollback()
                low.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await low

    sign_count, last_used_at = await _credential_row(db_session)
    assert sign_count == 7
    assert last_used_at is not None


@pytest.mark.asyncio
async def test_zero_sign_count_login_succeeds_and_always_writes_last_used_at(db_session):
    # A synced passkey leaves the counter at 0 on every login: the login must
    # keep succeeding and `last_used_at` must advance all the same, so the
    # UPDATE cannot be conditioned on the counter increasing.
    device = _ZeroCounterDevice()
    uid = await _register(db_session, device)

    cid, _, response = await _assertion_for(db_session, device, CFG.origin)
    assert (
        await complete_authentication(db_session, CFG, challenge_id=cid, response=response) == uid
    )
    await db_session.commit()
    first_count, first_used = await _credential_row(db_session)
    assert first_count == 0
    assert first_used is not None

    cid, _, response = await _assertion_for(db_session, device, CFG.origin)
    assert (
        await complete_authentication(db_session, CFG, challenge_id=cid, response=response) == uid
    )
    await db_session.commit()
    second_count, second_used = await _credential_row(db_session)
    assert second_count == 0
    assert second_used > first_used


# --- every rejected login leaves a line in the log ----------------------------


def _client_values(response: str, cid: str) -> list[str]:
    parsed = json.loads(response)
    return [cid, parsed["rawId"], parsed["id"]]


@pytest.mark.asyncio
async def test_login_disabled_user_logs_warning_with_db_ids(app_client, db_session, caplog):
    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)
    cred_row = await db_session.execute(
        text("SELECT id::text FROM passkey_credentials WHERE user_id = :u"), {"u": uid}
    )
    cred_id = cred_row.scalar_one()
    await db_session.execute(text("UPDATE users SET disabled_at = now() WHERE id = :u"), {"u": uid})
    await db_session.commit()
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        res = await _post_complete(app, cid, response.encode())

    assert res.status_code == 401
    assert res.json() == {"ok": False}
    records = _passkey_records(caplog)
    assert len(records) == 1
    rec = records[0]
    assert rec.levelno == logging.WARNING
    msg = rec.getMessage()
    assert cred_id in msg
    assert uid in msg
    for value in _client_values(response, cid):
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_login_unknown_credential_logs_info_without_client_values(db_session, caplog):
    device = SoftWebauthnDevice()
    await _register(db_session, device)
    await db_session.execute(text("DELETE FROM passkey_credentials"))
    await db_session.commit()
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        result = await complete_authentication(db_session, CFG, challenge_id=cid, response=response)

    assert result is None
    records = _passkey_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "unknown credential" in records[0].getMessage()
    for value in _client_values(response, cid):
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_login_expired_challenge_logs_info(app_client, db_session, caplog):
    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)
    await db_session.execute(
        text("UPDATE webauthn_challenges SET expires_at = now() - interval '1 second'")
    )
    await db_session.commit()

    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.service.passkey"):
        res = await _post_complete(app, cid, response.encode())

    assert res.status_code == 401
    assert res.json() == {"ok": False}
    records = _passkey_records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.INFO
    assert "challenge" in records[0].getMessage()
    for value in _client_values(response, cid):
        assert value not in caplog.text


@pytest.mark.asyncio
async def test_login_complete_without_cookie_logs_info(app_client, caplog):
    from httpx import ASGITransport, AsyncClient

    from orcaster_server.main import app

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    with caplog.at_level(logging.INFO, logger="orcaster_server.auth.router"):
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post("/auth/login/complete", content=b"{}")

    assert res.status_code == 400
    assert res.json() == {"ok": False}
    records = [r for r in caplog.records if r.name == "orcaster_server.auth.router"]
    assert len(records) == 1
    assert records[0].levelno == logging.INFO


# --- login over HTTP: challenge consumption and its own commit (#39) ----------


async def _http_login_assertion(app_client, device: SoftWebauthnDevice) -> tuple[str, str]:
    """`/auth/login/begin` over HTTP; returns the cookie and a signed assertion."""
    from orcaster_server.config import settings

    begin = await app_client.post("/auth/login/begin")
    assert begin.status_code == 200
    cid = begin.cookies["webauthn_challenge"]
    assertion = device.get(
        {"publicKey": _to_soft_get_options(begin.json())}, settings.webauthn_origin
    )
    return cid, _assertion_to_json(assertion)


async def _count_sessions(db_session) -> int:
    await db_session.rollback()
    return (await db_session.execute(text("SELECT count(*) FROM sessions"))).scalar_one()


@pytest.mark.asyncio
async def test_login_full_http_flow_sets_session_cookie(app_client, db_session):
    # begin -> complete with a valid assertion -> session cookie; the challenge
    # is consumed and its cookie cleared.
    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, body = await _http_login_assertion(app_client, device)

    res = await _post_complete(app, cid, body.encode())

    assert res.status_code == 200
    assert res.json() == {"ok": True, "redirect": "/"}
    assert res.cookies.get("session")
    set_cookie = res.headers.get_list("set-cookie")
    assert any(c.startswith("webauthn_challenge=") and "Max-Age=0" in c for c in set_cookie)
    assert await _count_challenges(db_session) == 0
    assert await _count_sessions(db_session) == 1


@pytest.mark.asyncio
async def test_concurrent_http_login_complete_has_single_winner(
    app_client, db_session, monkeypatch
):
    # Two simultaneous `POST /auth/login/complete` with the same cookie and the
    # same valid assertion: exactly one passes the challenge check. The take is
    # held open for a moment so that both requests really overlap: the second
    # waits on the row lock of the first DELETE and then finds no row.
    import asyncio

    from orcaster_server.auth.service import passkey as passkey_service
    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, body = await _http_login_assertion(app_client, device)

    real_take = passkey_service._take_challenge
    taken: list[bool] = []
    entered = 0
    entered_while_winner_held: list[int] = []

    async def slow_take(db, challenge_id, kind):
        nonlocal entered
        entered += 1
        got = await real_take(db, challenge_id, kind)
        taken.append(got is not None)
        await asyncio.sleep(0.2)  # keeps the tx open until the service commit
        if got is not None:
            entered_while_winner_held.append(entered)
        return got

    monkeypatch.setattr(passkey_service, "_take_challenge", slow_take)
    results = await asyncio.gather(
        _post_complete(app, cid, body.encode()), _post_complete(app, cid, body.encode())
    )

    assert sorted(taken) == [False, True]
    # The loser entered the take while the winner still held the row: the
    # requests overlapped, they did not run one after the other.
    assert entered_while_winner_held == [2]
    assert sorted(r.status_code for r in results) == [200, 401]
    assert sum(bool(r.cookies.get("session")) for r in results) == 1
    assert await _count_sessions(db_session) == 1
    assert await _count_challenges(db_session) == 0


@pytest.mark.asyncio
async def test_login_complete_value_error_is_500_and_retry_with_same_cookie_is_401(
    app_client, db_session, monkeypatch, caplog
):
    # A ValueError raised by verification is not a client error: it takes the
    # generic 500. The challenge was committed as consumed before verifying, so
    # the request rollback does not bring it back: a second request with the
    # same cookie gets the plain 401.
    from orcaster_server.main import app

    device = SoftWebauthnDevice()
    await _register(db_session, device)
    cid, body = await _http_login_assertion(app_client, device)

    real_verify = webauthn.verify_authentication_response

    def boom(**_kwargs):
        raise ValueError("SECRET-INTERNAL-DETAIL")

    monkeypatch.setattr(webauthn, "verify_authentication_response", boom)
    first = await _post_complete(app, cid, body.encode())

    assert first.status_code == 500
    assert first.text == "Internal Server Error"
    assert "SECRET-INTERNAL-DETAIL" not in first.text
    assert "session=" not in first.headers.get("set-cookie", "")
    assert await _count_challenges(db_session) == 0

    # The retry verifies for real: only the missing challenge can reject it.
    monkeypatch.setattr(webauthn, "verify_authentication_response", real_verify)
    caplog.clear()
    caplog.set_level(logging.INFO, logger="orcaster_server.auth.service.passkey")
    second = await _post_complete(app, cid, body.encode())

    assert second.status_code == 401
    assert any(
        "challenge missing, expired or of another kind" in r.getMessage() for r in caplog.records
    )
    assert second.json() == {"ok": False}
    assert "session=" not in second.headers.get("set-cookie", "")
    assert await _count_sessions(db_session) == 0
