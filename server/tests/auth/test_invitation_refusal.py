"""Invitation to a disabled workspace and the ordering of `register/complete`.

- Accepting (join with a session, or registering a new user) an invitation
  whose workspace is disabled gives the same 410 as an expired/revoked/used
  one, without consuming it or creating a user or membership.
- `register/complete` inserts no row in `users` if the challenge is invalid
  or the invitation is not acceptable.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import event, text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.models import Invitation
from orcaster_server.auth.service.invitation import create_invitation, peek_invitation
from orcaster_server.workspaces import service
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from orcaster_server.workspaces.seam import is_invitation_refused
from tests.conftest import _mint_session_for_workspace
from tests.soft_webauthn_device import SoftWebauthnDevice
from tests.test_workspaces_seam import _attestation_to_json, _to_soft_create_options

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def _scalar(sql: str, **params):
    async with _sm()() as s:
        return (await s.execute(text(sql), params)).scalar_one_or_none()


async def _workspace(*, disabled: bool = False) -> str:
    async with _sm()() as s:
        ws_id = await service.create_workspace(
            s, name="Acme", slug=f"ws-{uuid.uuid4().hex[:8]}", created_by_user_id=None
        )
        if disabled:
            await s.execute(
                text("UPDATE workspaces SET disabled_at = now() WHERE id = :w"), {"w": ws_id}
            )
        await s.commit()
        return ws_id


async def _disable(ws_id: str) -> None:
    async with _sm()() as s:
        await s.execute(
            text("UPDATE workspaces SET disabled_at = now() WHERE id = :w"), {"w": ws_id}
        )
        await s.commit()


async def _invite(payload: dict) -> str:
    async with _sm()() as s:
        token = await create_invitation(
            s, CFG, payload=payload, label="x@example.com", created_by_user_id=None
        )
        await s.commit()
        return token


async def _accepted_at(token: str):
    return await _scalar(
        "SELECT accepted_at FROM invitations WHERE token_hash = :h", h=hash_token(token)
    )


async def _count(table: str) -> int:
    return int(await _scalar(f"SELECT count(*) FROM {table}"))  # noqa: S608 - tabla fija


def _cookie(challenge_id: str, name: str = "Ada") -> str:
    import base64

    raw = json.dumps({"cid": challenge_id, "name": name}).encode()
    return base64.urlsafe_b64encode(raw).decode()


async def _begin(client, token: str):
    res = await client.post(f"/auth/accept/{token}/register/begin")
    assert res.status_code == 200, res.text
    return res


async def _attest(client, begin_res) -> tuple[str, str]:
    """Valid attestation for the `begin_res` challenge; returns (body, cookie)."""
    from orcaster_server.config import settings

    device = SoftWebauthnDevice()
    att = device.create(
        {"publicKey": _to_soft_create_options(begin_res.json())}, settings.webauthn_origin
    )
    return _attestation_to_json(att), client.cookies["webauthn_challenge"]


class _UserInsertSpy:
    """Count the INSERTs into `users` that reach the DB (even if later rolled back)."""

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, conn, cursor, statement, *args):  # noqa: ARG002
        if statement.lstrip().upper().startswith("INSERT INTO USERS"):
            self.count += 1


@pytest.fixture
def user_inserts(app_client):
    from orcaster_server import db as app_db

    spy = _UserInsertSpy()
    engine = app_db.get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", spy)
    yield spy
    event.remove(engine, "before_cursor_execute", spy)


# --- host hook -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_hook_refuses_only_invitations_of_a_disabled_workspace(app_client):
    live = await _workspace()
    dead = await _workspace(disabled=True)
    async with _sm()() as s:

        def inv(payload):
            return Invitation(payload=payload)

        assert await is_invitation_refused(s, inv({"workspace_id": dead, "role": "member"})) is True
        # UUID aliases (braces, urn, no hyphens): the same workspace.
        for alias in ("{" + dead + "}", "urn:uuid:" + dead, dead.replace("-", ""), dead.upper()):
            assert await is_invitation_refused(s, inv({"workspace_id": alias})) is True
        assert (
            await is_invitation_refused(s, inv({"workspace_id": live, "role": "member"})) is False
        )
        # Payloads that do not describe a workspace are neither rejected here nor raise.
        for payload in ({}, None, [], "x", 3, {"workspace_id": 5}, {"workspace_id": "no-uuid"}):
            assert await is_invitation_refused(s, inv(payload)) is False


# --- join with a session --------------------------------------------------------


async def _post_join(client, token: str, sess: str):
    from orcaster_server.config import settings

    return await client.post(
        f"/auth/accept/{token}/join",
        headers={
            "HX-Request": "false",
            "Origin": settings.webauthn_origin,
            "Cookie": f"session={sess}",
        },
        follow_redirects=False,
    )


@pytest.mark.asyncio
async def test_join_of_a_disabled_workspace_is_410_and_consumes_nothing(app_client):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    await _disable(ws)
    members = await _count("workspace_members")

    res = await _post_join(app_client, token, sess)

    assert res.status_code == 410
    assert "no longer valid" in res.text
    assert await _accepted_at(token) is None
    assert await _count("workspace_members") == members


@pytest.mark.asyncio
async def test_join_of_an_enabled_workspace_still_works(app_client):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})

    res = await _post_join(app_client, token, sess)

    assert res.status_code == 303
    assert await _accepted_at(token) is not None


@pytest.mark.asyncio
async def test_join_with_a_non_canonical_id_of_a_disabled_workspace_is_410(app_client):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws = await _workspace(disabled=True)
    token = await _invite({"workspace_id": "{" + ws + "}", "role": "member"})

    res = await _post_join(app_client, token, sess)

    assert res.status_code == 410
    assert await _accepted_at(token) is None


# --- registering a new user --------------------------------------------------------


@pytest.mark.asyncio
async def test_register_begin_of_a_disabled_workspace_is_410(app_client):
    ws = await _workspace(disabled=True)
    token = await _invite({"workspace_id": ws, "role": "member"})

    res = await app_client.post(f"/auth/accept/{token}/register/begin")

    assert res.status_code == 410
    assert await _count("webauthn_challenges") == 0


@pytest.mark.asyncio
async def test_register_complete_of_a_workspace_disabled_after_begin_is_410(
    app_client, user_inserts
):
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "owner"})
    begin = await _begin(app_client, token)
    body, _ = await _attest(app_client, begin)
    await _disable(ws)

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 410
    assert res.json() == {"ok": False, "reason": "refused"}
    assert await _count("users") == 0
    assert await _count("sessions") == 0
    assert await _count("workspace_members") == 0
    assert await _accepted_at(token) is None
    assert user_inserts.count == 0
    assert "session=" not in res.headers.get("set-cookie", "")


@pytest.mark.asyncio
async def test_register_complete_of_an_enabled_workspace_still_creates_the_user(
    app_client, user_inserts
):
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "owner"})
    begin = await _begin(app_client, token)
    body, _ = await _attest(app_client, begin)

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 200, res.text
    assert res.json()["ok"] is True
    assert user_inserts.count == 1
    assert await _count("users") == 1
    assert await _count("passkey_credentials") == 1
    assert await _accepted_at(token) is not None


# --- nothing is inserted before validation -----------------------------------------


@pytest.mark.asyncio
async def test_register_complete_with_a_forged_cookie_never_inserts_a_user(
    app_client, user_inserts
):
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    res = await app_client.post(
        f"/auth/accept/{token}/register/complete",
        content=b"{}",
        headers={"Cookie": f"webauthn_challenge={_cookie(str(uuid.uuid4()))}"},
    )
    assert res.status_code == 400
    assert res.json() == {"ok": False}
    assert user_inserts.count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["not_found", "revoked", "already_accepted", "expired"])
async def test_register_complete_of_an_unusable_invitation_is_410_without_inserting(
    app_client, user_inserts, state
):
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    begin = await _begin(app_client, token)
    body, _ = await _attest(app_client, begin)
    h = hash_token(token)
    sql = {
        "revoked": "UPDATE invitations SET revoked_at = now() WHERE token_hash = :h",
        "already_accepted": "UPDATE invitations SET accepted_at = now() WHERE token_hash = :h",
        "expired": (
            "UPDATE invitations SET expires_at = now() - interval '1 hour' WHERE token_hash = :h"
        ),
        "not_found": "DELETE FROM invitations WHERE token_hash = :h",
    }[state]
    async with _sm()() as s:
        await s.execute(text(sql), {"h": h})
        await s.commit()

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 410
    assert res.json() == {"ok": False, "reason": state}
    assert user_inserts.count == 0
    assert await _count("users") == 0


@pytest.mark.asyncio
async def test_register_complete_with_postgres_infinity_and_negative_infinity(
    app_client, user_inserts
):
    # -infinity → 410 expired without creating a user
    ws_dead = await _workspace()
    dead_token = await _invite({"workspace_id": ws_dead, "role": "member"})
    begin_dead = await _begin(app_client, dead_token)
    body_dead, _ = await _attest(app_client, begin_dead)
    async with _sm()() as s:
        await s.execute(
            text(
                "UPDATE invitations SET expires_at = '-infinity'::timestamptz WHERE token_hash = :h"
            ),
            {"h": hash_token(dead_token)},
        )
        await s.commit()

    dead_res = await app_client.post(
        f"/auth/accept/{dead_token}/register/complete", content=body_dead
    )
    assert dead_res.status_code == 410
    assert dead_res.json() == {"ok": False, "reason": "expired"}
    assert user_inserts.count == 0
    assert await _count("users") == 0

    # infinity → 200 creates user and consumes invitation
    ws_live = await _workspace()
    live_token = await _invite({"workspace_id": ws_live, "role": "owner"})
    begin_live = await _begin(app_client, live_token)
    body_live, _ = await _attest(app_client, begin_live)
    async with _sm()() as s:
        await s.execute(
            text(
                "UPDATE invitations SET expires_at = 'infinity'::timestamptz WHERE token_hash = :h"
            ),
            {"h": hash_token(live_token)},
        )
        await s.commit()

    live_res = await app_client.post(
        f"/auth/accept/{live_token}/register/complete", content=body_live
    )
    assert live_res.status_code == 200, live_res.text
    assert live_res.json()["ok"] is True
    assert user_inserts.count == 1
    assert await _count("users") == 1
    assert await _accepted_at(live_token) is not None


# --- refusal re-checked after the consumption (issue #58) --------------------------


@pytest.mark.asyncio
async def test_register_complete_rechecks_the_refusal_after_consuming(
    app_client, user_inserts, monkeypatch
):
    """The host refuses only on the second check (after the consumption): the
    whole transaction rolls back, as for the early refusal."""
    from orcaster_server.main import _auth

    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "owner"})
    begin = await _begin(app_client, token)
    body, _ = await _attest(app_client, begin)
    calls = []

    async def refused_on_second_call(db, inv):  # noqa: ARG001
        calls.append(inv.accepted_at)
        return len(calls) > 1

    monkeypatch.setattr(_auth.config, "is_invitation_refused", refused_on_second_call)

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 410
    assert res.json() == {"ok": False, "reason": "refused"}
    # First call before the consumption, second on the consumed row.
    assert len(calls) == 2
    assert calls[0] is None
    assert calls[1] is not None
    assert await _count("users") == 0
    assert await _count("passkey_credentials") == 0
    assert await _count("sessions") == 0
    assert await _count("workspace_members") == 0
    assert await _accepted_at(token) is None
    assert "session=" not in res.headers.get("set-cookie", "")


# --- the workspace row is locked during the acceptance (issue #53) ------------------

WAIT = 5.0


async def _backend_pid(s) -> int:
    return (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _waiting_tuple_lock(pid: int) -> list[str]:
    """Relations on which backend `pid` holds a row (tuple) lock while it waits."""
    async with _sm()() as s:
        res = await s.execute(
            text(
                "SELECT relation::regclass::text FROM pg_locks "
                "WHERE pid = :p AND locktype = 'tuple'"
            ),
            {"p": pid},
        )
        return list(res.scalars())


async def _wait_for_tuple_lock(pid: int) -> list[str]:
    """`_waiting_tuple_lock(pid)` once it is not empty, or `[]` after `WAIT` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT
    while True:
        rels = await _waiting_tuple_lock(pid)
        if rels or loop.time() > deadline:
            return rels
        await asyncio.sleep(0.05)


def _pause_on_accepted(monkeypatch):
    """Pause the acceptance in the host callback, inside its open transaction
    (after the refusal check, before the membership insert and the commit)."""
    from orcaster_server.main import _auth

    paused, release = asyncio.Event(), asyncio.Event()
    real = _auth.config.on_invitation_accepted

    async def accepted_after_release(*args):
        paused.set()
        await release.wait()
        await real(*args)

    monkeypatch.setattr(_auth.config, "on_invitation_accepted", accepted_after_release)
    return paused, release


async def _disable_waits_for(request, paused, release, ws: str):
    """Start `request`; while it is paused, an operator disable must wait for it,
    and land after its commit. Returns the HTTP response."""
    accept = asyncio.create_task(request)
    await asyncio.wait_for(paused.wait(), timeout=5)
    async with _sm()() as operator:
        pid = await _backend_pid(operator)
        disable = asyncio.create_task(
            operator.execute(
                text("UPDATE workspaces SET disabled_at = now() WHERE id = :w"), {"w": ws}
            )
        )
        # Poll instead of a fixed sleep: slow CI may take a while to reach the lock.
        assert await _wait_for_tuple_lock(pid) == ["workspaces"]
        assert not disable.done(), "the disable must wait for the acceptance"

        release.set()
        res = await asyncio.wait_for(accept, timeout=5)
        await asyncio.wait_for(disable, timeout=5)
        await operator.commit()
    assert await _scalar("SELECT disabled_at FROM workspaces WHERE id = :w", w=ws) is not None
    return res


@pytest.mark.asyncio
async def test_register_complete_holds_the_workspace_row_until_its_commit(app_client, monkeypatch):
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "owner"})
    begin = await _begin(app_client, token)
    body, _ = await _attest(app_client, begin)
    paused, release = _pause_on_accepted(monkeypatch)

    res = await _disable_waits_for(
        app_client.post(f"/auth/accept/{token}/register/complete", content=body),
        paused,
        release,
        ws,
    )

    assert res.status_code == 200, res.text
    assert await _accepted_at(token) is not None
    assert await _count("users") == 1
    # The membership exists: the disable landed after it.
    assert (
        await _scalar("SELECT count(*) FROM workspace_members WHERE workspace_id = :w", w=ws) == 1
    )


@pytest.mark.asyncio
async def test_join_holds_the_workspace_row_until_its_commit(app_client, monkeypatch):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    paused, release = _pause_on_accepted(monkeypatch)

    res = await _disable_waits_for(_post_join(app_client, token, sess), paused, release, ws)

    assert res.status_code == 303
    assert await _accepted_at(token) is not None
    assert (
        await _scalar("SELECT count(*) FROM workspace_members WHERE workspace_id = :w", w=ws) == 1
    )


@pytest.mark.asyncio
async def test_the_accept_page_takes_no_workspace_lock(app_client):
    """The read-only page and `describe_invitation` do not wait for a pending
    UPDATE of the workspace row (a locking read would block on it)."""
    from orcaster_server.workspaces.seam import describe_invitation

    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    async with _sm()() as operator:
        await operator.execute(
            text("UPDATE workspaces SET name = 'Renamed' WHERE id = :w"), {"w": ws}
        )
        res = await asyncio.wait_for(app_client.get(f"/auth/accept/{token}"), timeout=5)
        assert res.status_code == 200
        async with _sm()() as s:
            inv = await peek_invitation(s, token)
            assert await asyncio.wait_for(describe_invitation(s, inv), timeout=5) is not None
            assert await asyncio.wait_for(service.is_workspace_disabled(s, ws), timeout=5) is False
        await operator.rollback()


@pytest.mark.asyncio
async def test_join_waits_for_an_open_disable_and_refuses(app_client):
    """A disable in progress when the acceptance arrives: the join waits for its
    commit, then sees `disabled_at` and answers 410 with no membership."""
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws = await _workspace()
    token = await _invite({"workspace_id": ws, "role": "member"})
    async with _sm()() as operator:
        await operator.execute(
            text("UPDATE workspaces SET disabled_at = now() WHERE id = :w"), {"w": ws}
        )
        accept = asyncio.create_task(_post_join(app_client, token, sess))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + WAIT
        while not await _scalar(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'transactionid' AND NOT granted"
        ):
            assert loop.time() < deadline, "the join must wait for the open disable"
            await asyncio.sleep(0.05)
        assert not accept.done()
        await operator.commit()
    res = await asyncio.wait_for(accept, timeout=WAIT)

    assert res.status_code == 410
    assert await _accepted_at(token) is None
    assert (
        await _scalar("SELECT count(*) FROM workspace_members WHERE workspace_id = :w", w=ws) == 0
    )
