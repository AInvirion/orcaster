"""Member actions and credential mints during an invitation acceptance (issue #137).

The acceptance (join, register/complete) reads the workspace row `FOR SHARE`
(issue #53) before it consumes the invitation, and holds it until its commit.
Remove, disable and demote take the per-workspace mutex (`FOR NO KEY UPDATE`)
and then revoke the issuer's pending invitations; a PAT or invitation mint
takes the same mutex through `lock_issuer`. Both sides take the workspace row
before the invitation row, so they serialize without a deadlock:

- acceptance first: the member action and the mint wait for its commit; the
  offboarding then finds the invitation accepted (nothing left to revoke);
- offboarding first: the acceptance waits for its commit and answers 410.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import create_invitation
from orcaster_server.pats.service import mint_pat
from orcaster_server.workspaces import service
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from orcaster_server.workspaces.members import (
    MemberChange,
    change_member_role,
    disable_member,
    lock_issuer,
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
)
from tests.conftest import _mint_session_for_workspace

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")
ROUTES = ["join", "register"]
OFFBOARDINGS = ["demote", "disable", "remove"]
MINTS = {"invitation": "invitations", "pat": "personal_access_tokens"}


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def _scalar(sql: str, **params):
    async with _sm()() as s:
        return (await s.execute(text(sql), params)).scalar_one_or_none()


async def _workspace() -> tuple[str, str, str]:
    """A workspace with two enabled owners; returns (workspace, issuer, actor)."""
    async with _sm()() as s:
        ws = await service.create_workspace(
            s, name="Acme", slug=f"ws-{uuid.uuid4().hex[:8]}", created_by_user_id=None
        )
        ids = []
        for name in ("Issuer", "Actor"):
            row = await s.execute(
                text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
            )
            uid = str(row.scalar_one())
            await service.add_member(s, workspace_id=ws, user_id=uid, role="owner")
            ids.append(uid)
        await s.commit()
        return ws, ids[0], ids[1]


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


async def _mint(s, kind: str, ws: str, actor: str) -> str:
    """The actor mints a PAT or an invitation, as the routes do; returns its hash."""
    await lock_issuer(s, workspace_id=ws, user_id=actor, owner_required=kind == "invitation")
    if kind == "pat":
        token = await mint_pat(s, user_id=actor, workspace_id=ws)
    else:
        token = await create_invitation(
            s,
            CFG,
            payload={"workspace_id": ws, "role": "member"},
            label="y",
            created_by_user_id=actor,
        )
    return hash_token(token)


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
    ws, issuer, actor = await _workspace()
    token = await _invite(ws, issuer)
    request = await _acceptance(app_client, route, token)
    paused, release = pause_on_accepted(monkeypatch)

    accept = asyncio.create_task(request)
    await asyncio.wait_for(paused.wait(), timeout=WAIT)
    async with _sm()() as offboard, _sm()() as minter:
        offboard_pid, minter_pid = await backend_pid(offboard), await backend_pid(minter)
        offboarding = asyncio.create_task(
            _committed(offboard, _offboard(offboard, action, ws, issuer, actor))
        )
        mint = asyncio.create_task(_committed(minter, _mint(minter, kind, ws, actor)))
        # Both wait on the workspace row that the paused acceptance holds.
        assert await wait_for_tuple_lock(offboard_pid) == ["workspaces"]
        assert await wait_for_tuple_lock(minter_pid) == ["workspaces"]
        assert not offboarding.done(), "the member action must wait for the acceptance"
        assert not mint.done(), "the mint must wait for the acceptance"

        release.set()
        # A DeadlockDetected in any of the three transactions is raised here.
        res, change, minted = await asyncio.wait_for(
            asyncio.gather(accept, offboarding, mint), timeout=WAIT
        )

    assert res.status_code == (303 if route == "join" else 200), res.text
    assert await _invitation(token, "accepted_at") is not None
    assert await _invitation(token, "revoked_at") is None
    assert await _joined(ws, issuer, actor) == 1
    # The offboarding found the invitation accepted: nothing left to revoke.
    assert change.revoked_invitations == 0
    await _assert_offboarded(action, ws, issuer)
    assert (
        await _scalar(
            f"SELECT revoked_at FROM {MINTS[kind]} WHERE token_hash = :h",  # noqa: S608
            h=minted,
        )
        is None
    )


async def _wait_until_blocked_on_workspace(holder_pid: int) -> None:
    """Return once a backend other than `holder_pid` waits on a `workspaces` row
    lock (a tuple lock in `pg_locks`); fail after `WAIT` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT
    while not await _scalar(
        "SELECT count(*) FROM pg_locks WHERE locktype = 'tuple' "
        "AND relation = 'workspaces'::regclass AND pid <> :p",
        p=holder_pid,
    ):
        assert loop.time() < deadline, "the acceptance must wait on the workspace row"
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
@pytest.mark.parametrize("action", OFFBOARDINGS)
@pytest.mark.parametrize("route", ROUTES)
async def test_acceptance_waiting_on_an_offboarding_of_the_issuer_is_410(app_client, route, action):
    ws, issuer, actor = await _workspace()
    token = await _invite(ws, issuer)
    request = await _acceptance(app_client, route, token)
    users = await _scalar("SELECT count(*) FROM users")

    async with _sm()() as offboard:
        offboard_pid = await backend_pid(offboard)
        change = await _offboard(offboard, action, ws, issuer, actor)
        assert change.revoked_invitations == 1
        accept = asyncio.create_task(request)
        await _wait_until_blocked_on_workspace(offboard_pid)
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
