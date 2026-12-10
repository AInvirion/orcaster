"""Task secrets bound to their workspace and name (#70).

- The fingerprint covers `workspace_id 0x00 name 0x00 value`: equal values in
  two workspaces do not show equal fingerprints.
- The ciphertext is an envelope that names its workspace and secret: a row
  copied to another workspace or name is not delivered.
- Rows written before the envelope (the bare value) keep decrypting, even when
  the value itself is JSON that looks like an envelope.
- `rotate` rewrites legacy rows as envelopes.
"""

from __future__ import annotations

import json
import logging

import pytest
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from orcaster_server.task_secrets.keyring import (
    SecretBindingError,
    TaskSecretsKeyring,
    is_sealed,
    open_plaintext,
    open_secret,
    seal_secret,
)
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID

OTHER_WS = "00000000-0000-0000-0000-0000000000aa"


async def _user(session: AsyncSession) -> str:
    return str(
        (
            await session.execute(
                text("INSERT INTO users (display_name) VALUES ('Owner') RETURNING id")
            )
        ).scalar_one()
    )


async def _other_workspace(session: AsyncSession) -> str:
    return str(
        (
            await session.execute(
                text(
                    "INSERT INTO workspaces (id, name, slug) VALUES (:id, 'Other', 'other') "
                    "RETURNING id"
                ),
                {"id": OTHER_WS},
            )
        ).scalar_one()
    )


async def _set(
    session: AsyncSession, ring: TaskSecretsKeyring, uid: str, ws: str, name: str, value: str
):
    from orcaster_server.task_secrets import service

    meta = await service.set_secret(
        session, ring, workspace_id=ws, name=name, value=value, actor_user_id=uid
    )
    await session.commit()
    return meta


async def _ciphertext(session: AsyncSession, ws: str, name: str) -> bytes:
    return bytes(
        (
            await session.execute(
                text(
                    "SELECT ciphertext FROM task_secrets "
                    "WHERE workspace_id = CAST(:ws AS uuid) AND name = :name"
                ),
                {"ws": ws, "name": name},
            )
        ).scalar_one()
    )


async def _write_ciphertext(session: AsyncSession, ws: str, name: str, ct: bytes) -> None:
    """Overwrite a row's ciphertext, as a manual SQL fix or a partial restore would."""
    await session.execute(
        text(
            "UPDATE task_secrets SET ciphertext = :ct "
            "WHERE workspace_id = CAST(:ws AS uuid) AND name = :name"
        ),
        {"ct": ct, "ws": ws, "name": name},
    )
    await session.commit()


# --- Fingerprint -----------------------------------------------------------


def test_fingerprint_depends_on_workspace_and_name() -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    base = ring.fingerprint("same-value", workspace_id=DEFAULT_WORKSPACE_ID, name="A")
    assert base == ring.fingerprint("same-value", workspace_id=DEFAULT_WORKSPACE_ID, name="A")
    assert base != ring.fingerprint("same-value", workspace_id=OTHER_WS, name="A")
    assert base != ring.fingerprint("same-value", workspace_id=DEFAULT_WORKSPACE_ID, name="B")
    # The separator keeps name and value apart: ("AB", "c") is not ("A", "Bc").
    assert ring.fingerprint("c", workspace_id=OTHER_WS, name="AB") != ring.fingerprint(
        "Bc", workspace_id=OTHER_WS, name="A"
    )
    # The workspace id is compared in canonical form.
    assert base == ring.fingerprint(
        "same-value", workspace_id=DEFAULT_WORKSPACE_ID.upper(), name="A"
    )


@pytest.mark.asyncio
async def test_two_workspaces_storing_the_same_value_show_different_fingerprints(
    db_session: AsyncSession,
) -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    other = await _other_workspace(db_session)
    a = await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "API_TOKEN", "shared-value-1234")
    b = await _set(db_session, ring, uid, other, "API_TOKEN", "shared-value-1234")
    assert a.fingerprint != b.fingerprint


# --- Envelope --------------------------------------------------------------


def test_envelope_plaintext_is_never_valid_utf8() -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    ct = seal_secret(ring, workspace_id=DEFAULT_WORKSPACE_ID, name="A", value="ascii-value")
    plaintext = ring.decrypt(ct)
    assert is_sealed(plaintext)
    with pytest.raises(UnicodeDecodeError):
        plaintext.decode("utf-8")
    assert open_secret(ring, ct, workspace_id=DEFAULT_WORKSPACE_ID, name="A") == "ascii-value"


def test_envelope_roundtrips_non_ascii_and_multiline_values() -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    value = '-----BEGIN KEY-----\nñandú "quoted" \\ ☃\n-----END KEY-----\n'
    ct = seal_secret(ring, workspace_id=DEFAULT_WORKSPACE_ID, name="PEM", value=value)
    assert open_secret(ring, ct, workspace_id=DEFAULT_WORKSPACE_ID, name="PEM") == value


@pytest.mark.parametrize(
    ("ws", "name"),
    [(OTHER_WS, "A"), (DEFAULT_WORKSPACE_ID, "B")],
    ids=["other-workspace", "other-name"],
)
def test_envelope_for_another_workspace_or_name_does_not_open(ws: str, name: str) -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    ct = seal_secret(ring, workspace_id=DEFAULT_WORKSPACE_ID, name="A", value="value-xyz")
    with pytest.raises(SecretBindingError) as exc:
        open_secret(ring, ct, workspace_id=ws, name=name)
    assert "value-xyz" not in str(exc.value)


@pytest.mark.parametrize(
    "body",
    [b"not json", b"\xfe\xfe", b"[1,2]", b'{"ws":"x","name":"A"}', b'{"ws":1,"name":"A","v":"v"}'],
)
def test_malformed_envelope_raises_binding_error(body: bytes) -> None:
    with pytest.raises(SecretBindingError):
        open_plaintext(b"\xff" + body, workspace_id=DEFAULT_WORKSPACE_ID, name="A")


def test_legacy_plaintext_is_returned_as_is_even_when_it_looks_like_an_envelope() -> None:
    lookalike = json.dumps({"ws": OTHER_WS, "name": "OTHER", "v": "inner"})
    assert (
        open_plaintext(lookalike.encode(), workspace_id=DEFAULT_WORKSPACE_ID, name="A") == lookalike
    )


@pytest.mark.asyncio
async def test_set_secret_stores_an_envelope(db_session: AsyncSession) -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "API_TOKEN", "hf_value_123456")
    ct = await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "API_TOKEN")
    assert is_sealed(ring.decrypt(ct))


# --- Delivery (resolve_for_task) -------------------------------------------


@pytest.mark.asyncio
async def test_ciphertext_copied_to_another_workspace_is_not_delivered(
    db_session: AsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    from orcaster_server.task_secrets import service

    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    other = await _other_workspace(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "API_TOKEN", "default-ws-value")
    await _set(db_session, ring, uid, other, "API_TOKEN", "other-ws-value")
    await _write_ciphertext(
        db_session,
        other,
        "API_TOKEN",
        await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "API_TOKEN"),
    )
    with caplog.at_level(logging.ERROR), pytest.raises(service.UndecryptableTaskSecrets) as exc:
        await service.resolve_for_task(db_session, ring, workspace_id=other, names=["API_TOKEN"])
    assert exc.value.names == ["API_TOKEN"]
    assert "task_secrets.misbound" in caplog.text
    assert "default-ws-value" not in caplog.text
    assert "default-ws-value" not in str(exc.value)


@pytest.mark.asyncio
async def test_ciphertext_copied_to_another_name_is_not_delivered(
    db_session: AsyncSession,
) -> None:
    from orcaster_server.task_secrets import service

    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "PROD_TOKEN", "prod-value-123")
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "TEST_TOKEN", "test-value-123")
    await _write_ciphertext(
        db_session,
        DEFAULT_WORKSPACE_ID,
        "TEST_TOKEN",
        await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "PROD_TOKEN"),
    )
    with pytest.raises(service.UndecryptableTaskSecrets) as exc:
        await service.resolve_for_task(
            db_session,
            ring,
            workspace_id=DEFAULT_WORKSPACE_ID,
            names=["PROD_TOKEN", "TEST_TOKEN"],
        )
    assert exc.value.names == ["TEST_TOKEN"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "value",
    [
        "legacy-bare-value",
        '{"user": "svc", "password": "p"}',
        # A legacy value that is itself an "envelope" of another secret.
        json.dumps({"ws": OTHER_WS, "name": "SOMETHING_ELSE", "v": "inner"}),
    ],
    ids=["plain", "json", "json-with-ws-name-v"],
)
async def test_legacy_row_still_decrypts_and_is_delivered_unchanged(
    db_session: AsyncSession, value: str
) -> None:
    from orcaster_server.task_secrets import service

    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "LEGACY", "placeholder-value")
    # Row as written before #70: the bare UTF-8 value, no envelope.
    await _write_ciphertext(
        db_session, DEFAULT_WORKSPACE_ID, "LEGACY", ring.encrypt(value.encode())
    )
    resolved = await service.resolve_for_task(
        db_session, ring, workspace_id=DEFAULT_WORKSPACE_ID, names=["LEGACY"]
    )
    assert resolved.values == {"LEGACY": value}


def _previous_release_read(ring: TaskSecretsKeyring, ciphertext: bytes) -> str:
    """Read path of `resolve_for_task` before #70, verbatim: on `InvalidToken` or
    `UnicodeDecodeError` it raised `UndecryptableTaskSecrets`."""
    return ring.decrypt(ciphertext).decode("utf-8")


@pytest.mark.asyncio
async def test_previous_release_refuses_an_envelope_instead_of_delivering_it(
    db_session: AsyncSession,
) -> None:
    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "API_TOKEN", "hf_value_123456")
    ct = await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "API_TOKEN")
    # The old server caught exactly these two exceptions and refused the delivery.
    with pytest.raises((InvalidToken, UnicodeDecodeError)):
        _previous_release_read(ring, ct)


# --- rotate ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_rotate_turns_legacy_rows_into_envelopes_and_recomputes_fingerprints(
    db_session: AsyncSession, migrated_db_url: str
) -> None:
    from orcaster_server.cli.task_secrets_keys import RotateResult, rotate_all
    from orcaster_server.task_secrets import service

    key = Fernet.generate_key()
    ring = TaskSecretsKeyring([key])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "LEGACY", "placeholder-value")
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "SEALED", "sealed-value-123")
    legacy_value = json.dumps({"ws": OTHER_WS, "name": "X", "v": "inner"})
    await _write_ciphertext(
        db_session, DEFAULT_WORKSPACE_ID, "LEGACY", ring.encrypt(legacy_value.encode())
    )
    # Fingerprint as the previous release computed it (value only).
    await db_session.execute(
        text("UPDATE task_secrets SET fingerprint = 'hmac-sha256:000000000000' WHERE name='LEGACY'")
    )
    await db_session.commit()

    engine = create_async_engine(migrated_db_url)
    try:
        result = await rotate_all(engine, ring)
    finally:
        await engine.dispose()
    assert result == RotateResult(task_secrets=2, share_links=0)

    rows = dict(
        (await db_session.execute(text("SELECT name, fingerprint FROM task_secrets"))).all()
    )
    ct = await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "LEGACY")
    assert is_sealed(ring.decrypt(ct))
    assert open_secret(ring, ct, workspace_id=DEFAULT_WORKSPACE_ID, name="LEGACY") == legacy_value
    assert rows["LEGACY"] == ring.fingerprint(
        legacy_value, workspace_id=DEFAULT_WORKSPACE_ID, name="LEGACY"
    )
    resolved = await service.resolve_for_task(
        db_session, ring, workspace_id=DEFAULT_WORKSPACE_ID, names=["LEGACY", "SEALED"]
    )
    assert resolved.values == {"LEGACY": legacy_value, "SEALED": "sealed-value-123"}


@pytest.mark.asyncio
async def test_rotate_refuses_a_misbound_row_and_changes_nothing(
    db_session: AsyncSession, migrated_db_url: str
) -> None:
    from orcaster_server.cli.task_secrets_keys import RotateError, rotate_all

    ring = TaskSecretsKeyring([Fernet.generate_key()])
    uid = await _user(db_session)
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "A", "value-a-123")
    await _set(db_session, ring, uid, DEFAULT_WORKSPACE_ID, "B", "value-b-123")
    await _write_ciphertext(
        db_session,
        DEFAULT_WORKSPACE_ID,
        "B",
        await _ciphertext(db_session, DEFAULT_WORKSPACE_ID, "A"),
    )
    before = sorted(
        (n, bytes(c))
        for n, c in (await db_session.execute(text("SELECT name, ciphertext FROM task_secrets")))
    )
    engine = create_async_engine(migrated_db_url)
    try:
        with pytest.raises(RotateError) as exc:
            await rotate_all(engine, ring)
    finally:
        await engine.dispose()
    assert "bound to another workspace or name" in str(exc.value)
    assert "/B" in str(exc.value)
    assert "value-a" not in str(exc.value)
    after = sorted(
        (n, bytes(c))
        for n, c in (await db_session.execute(text("SELECT name, ciphertext FROM task_secrets")))
    )
    assert after == before
