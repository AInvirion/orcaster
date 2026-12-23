"""Member actions and credential mints during an invitation acceptance (issue #137).

The acceptance (join, register/complete) reads the workspace row `FOR SHARE`
(issue #53) before it consumes the invitation, and holds it until its commit.
Remove, disable and demote take the per-workspace mutex (`FOR NO KEY UPDATE`)
and then revoke the issuer's pending invitations; a PAT or invitation mint
(`POST /admin/pats`, `POST /admin/workspaces/invite`) takes the same mutex
through `_lock_issuer_or_403` (issue #248). Both sides take the workspace row
before the invitation row, so they serialize without a deadlock:

- acceptance first: the member action and the mint wait for its commit; the
  offboarding then finds the invitation accepted (nothing left to revoke);
- offboarding first: the acceptance waits for its commit and answers 410.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import create_invitation
from orcaster_server.workspaces import service
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from orcaster_server.workspaces.members import (
    MemberChange,
    change_member_role,
    disable_member,
    remove_member,
)
from tests.auth.invitation_helpers import (
    WAIT,
    attest,
    backend_pid,
    pause_on_accepted,
    post_join,
    register_begin,
    wait_for_tuple_lock,
    wait_for_workspace_waiter,
)
from tests.conftest import _mint_session_for_workspace
from tests.test_workspace_members_page import _client_for

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")
ROUTES = ["join", "register"]
OFFBOARDINGS = ["demote", "disable", "remove"]
# kind -> (admin route, form, table, issuer column)
MINTS = {
    "invitation": (
        "/admin/workspaces/invite",
        {"role": "member"},
        "invitations",
        "created_by_user_id",
    ),
    "pat": ("/admin/pats", {"label": "y"}, "personal_access_tokens", "user_id"),
}


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def _scalar(sql: str, **params):
    async with _sm()() as s:
        return (await s.execute(text(sql), params)).scalar_one_or_none()


async def _workspace() -> tuple[str, str, str, AsyncClient]:
    """A workspace with two enabled owners; returns (workspace, issuer, actor,
    client), where `client` holds a session of the actor (its only workspace)."""
    async with _sm()() as s:
        ws = await service.create_workspace(
            s, name="Acme", slug=f"ws-{uuid.uuid4().hex[:8]}", created_by_user_id=None
        )
        row = await s.execute(
            text("INSERT INTO users (display_name) VALUES ('Issuer') RETURNING id")
        )
        issuer = str(row.scalar_one())
        await service.add_member(s, workspace_id=ws, user_id=issuer, role="owner")
        await s.commit()
    client, actor = await _client_for(ws, role="owner", name="Actor")
    return ws, issuer, actor, client


async def _invite(ws: str, issuer: str) -> str:
    async with _sm()() as s:
        token = await create_invitation(
            s,
            CFG,
            payload={"workspace_id": ws, "role": "member"},
            label="x",
            created_by_user_id=issuer,
        )
        await s.commit()
        return token


async def _acceptance(client, route: str, token: str):
    """The acceptance request, ready to run: everything before it is done here."""
    if route == "join":
        sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
        return post_join(client, token, sess)
    body, _ = await attest(client, await register_begin(client, token))
    return client.post(f"/auth/accept/{token}/register/complete", content=body)


async def _offboard(s, action: str, ws: str, issuer: str, actor: str) -> MemberChange:
    """The actor removes, disables or demotes the issuer (no commit)."""
    if action == "remove":
        return await remove_member(s, workspace_id=ws, user_id=issuer, actor_user_id=actor)
    if action == "disable":
        return await disable_member(s, workspace_id=ws, user_id=issuer, actor_user_id=actor)
    return await change_member_role(
        s, workspace_id=ws, user_id=issuer, role="member", actor_user_id=actor
    )


async def _minted_revocations(kind: str, actor: str) -> list:
    """`revoked_at` of every PAT or invitation that the actor issued."""
    _, _, table, column = MINTS[kind]
    async with _sm()() as s:
        res = await s.execute(
            text(f"SELECT revoked_at FROM {table} WHERE {column} = :u"),  # noqa: S608
            {"u": actor},
        )
        return list(res.scalars())


async def _committed(s, work):
    result = await work
    await s.commit()
    return result


async def _assert_offboarded(action: str, ws: str, issuer: str) -> None:
    row = "FROM workspace_members WHERE workspace_id = :w AND user_id = :u"
    if action == "remove":
        assert await _scalar(f"SELECT count(*) {row}", w=ws, u=issuer) == 0  # noqa: S608
    elif action == "disable":
        assert await _scalar(f"SELECT disabled_at {row}", w=ws, u=issuer) is not None  # noqa: S608
    else:
        assert await _scalar(f"SELECT role {row}", w=ws, u=issuer) == "member"  # noqa: S608


async def _joined(ws: str, issuer: str, actor: str) -> int:
    """Members of `ws` other than the issuer and the actor (the new member)."""
    return await _scalar(
        "SELECT count(*) FROM workspace_members "
        "WHERE workspace_id = :w AND user_id NOT IN (:i, :a)",
        w=ws,
        i=issuer,
        a=actor,
    )


async def _invitation(token: str, column: str):
    return await _scalar(
        f"SELECT {column} FROM invitations WHERE token_hash = :h",  # noqa: S608 - fixed column
        h=hash_token(token),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", sorted(MINTS))
@pytest.mark.parametrize("action", OFFBOARDINGS)
@pytest.mark.parametrize("route", ROUTES)
async def test_member_action_and_mint_wait_for_a_paused_acceptance(
    app_client, monkeypatch, route, action, kind
):
    ws, issuer, actor, actor_client = await _workspace()
    url, form, _, _ = MINTS[kind]
    token = await _invite(ws, issuer)
    request = await _acceptance(app_client, route, token)
    paused, release = pause_on_accepted(monkeypatch)

    accept = asyncio.create_task(request)
    tasks = [accept]
    try:
        await asyncio.wait_for(paused.wait(), timeout=WAIT)
        async with _sm()() as offboard:
            try:
                offboard_pid = await backend_pid(offboard)
                offboarding = asyncio.create_task(
                    _committed(offboard, _offboard(offboard, action, ws, issuer, actor))
                )
                tasks.append(offboarding)
                assert await wait_for_tuple_lock(offboard_pid) == ["workspaces"]
                # The mint runs in the app's own DB session: its backend is the
                # other waiter on the workspace row (the paused acceptance holds
                # the row lock without waiting, so it has no tuple lock).
                mint = asyncio.create_task(actor_client.post(url, data=form))
                tasks.append(mint)
                await wait_for_workspace_waiter(offboard_pid)
                assert not offboarding.done(), "the member action must wait for the acceptance"
                assert not mint.done(), "the mint must wait for the acceptance"

                release.set()
                # A DeadlockDetected in any of the three transactions is raised here.
                res, change, minted = await asyncio.wait_for(
                    asyncio.gather(accept, offboarding, mint), timeout=WAIT
                )
            finally:
                # After a failed assertion, let the transactions finish before
                # the offboarding session closes, so pytest reports the
                # assertion and not an error of the session still in use.
                release.set()
                await asyncio.wait(tasks, timeout=WAIT)
    finally:
        await actor_client.aclose()

    assert res.status_code == (303 if route == "join" else 200), res.text
    assert await _invitation(token, "accepted_at") is not None
    assert await _invitation(token, "revoked_at") is None
    assert await _joined(ws, issuer, actor) == 1
    # The offboarding found the invitation accepted: nothing left to revoke.
    assert change.revoked_invitations == 0
    await _assert_offboarded(action, ws, issuer)
    # The route issued one credential and the offboarding did not revoke it.
    assert minted.status_code == 303, minted.text
    assert await _minted_revocations(kind, actor) == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("action", OFFBOARDINGS)
@pytest.mark.parametrize("route", ROUTES)
async def test_acceptance_waiting_on_an_offboarding_of_the_issuer_is_410(app_client, route, action):
    ws, issuer, actor, actor_client = await _workspace()
    await actor_client.aclose()
    token = await _invite(ws, issuer)
    request = await _acceptance(app_client, route, token)
    users = await _scalar("SELECT count(*) FROM users")

    async with _sm()() as offboard:
        offboard_pid = await backend_pid(offboard)
        change = await _offboard(offboard, action, ws, issuer, actor)
        assert change.revoked_invitations == 1
        accept = asyncio.create_task(request)
        await wait_for_workspace_waiter(offboard_pid)
        assert not accept.done()
        await offboard.commit()
    res = await asyncio.wait_for(accept, timeout=WAIT)

    assert res.status_code == 410
    if route == "register":
        assert res.json() == {"ok": False, "reason": "refused"}
        assert await _scalar("SELECT count(*) FROM users") == users
    assert await _invitation(token, "accepted_at") is None
    assert await _invitation(token, "revoked_at") is not None
    assert await _joined(ws, issuer, actor) == 0
    await _assert_offboarded(action, ws, issuer)
