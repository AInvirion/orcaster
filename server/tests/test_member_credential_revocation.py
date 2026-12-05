"""Credential sweep of the member access actions (issue #97, audit gaps 1 and 3).

Remove, leave and workspace disable revoke, in the same transaction, the user's
live worker enrollment tokens (unexpired, uses left) of that workspace and the
pending invitations they issued for it. Demoting an owner to member revokes
their pending invitations for that workspace. The host CLI global disable
revokes both kinds in every workspace. Revoked is terminal: re-enable or
re-invite does not bring them back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import create_invitation
from orcaster_server.cli import user as user_cli
from orcaster_server.workspaces.enrollment import (
    EnrollmentState,
    consume_enrollment_token,
    mint_enrollment_token,
)
from orcaster_server.workspaces.members import (
    change_member_role,
    disable_member,
    enable_member,
    leave_workspace,
    remove_member,
)
from orcaster_server.workspaces.service import add_member, create_workspace

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")


async def _user(db, name: str = "User") -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
    )
    return str(row.scalar_one())


async def _member(db, ws: str, role: str = "member", name: str = "User") -> str:
    uid = await _user(db, name)
    await add_member(db, workspace_id=ws, user_id=uid, role=role)
    return uid


async def _invite(db, ws: str, issuer: str, role: str = "member") -> str:
    return await create_invitation(
        db,
        CFG,
        payload={"workspace_id": ws, "role": role},
        label="x",
        created_by_user_id=issuer,
    )


async def _token_revoked(db, token: str) -> bool:
    res = await db.execute(
        text("SELECT revoked_at FROM worker_enrollment_tokens WHERE token_hash = :h"),
        {"h": hash_token(token)},
    )
    return res.scalar_one() is not None


async def _invitation_revoked(db, token: str) -> bool:
    res = await db.execute(
        text("SELECT revoked_at FROM invitations WHERE token_hash = :h"),
        {"h": hash_token(token)},
    )
    return res.scalar_one() is not None


@pytest.fixture
async def ws(db_session) -> str:
    wid = await create_workspace(db_session, name="Acme", slug="acme")
    await db_session.commit()
    return wid


@pytest.fixture
async def other_ws(db_session) -> str:
    wid = await create_workspace(db_session, name="Other", slug="other")
    await db_session.commit()
    return wid


# --- remove, leave, disable ---------------------------------------------------


async def test_remove_revokes_live_tokens_and_pending_invitations_of_that_workspace(
    db_session, ws, other_ws
):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    await add_member(db_session, workspace_id=other_ws, user_id=target, role="owner")
    token_here = await mint_enrollment_token(
        db_session, workspace_id=ws, created_by_user_id=target, max_uses=3
    )
    token_there = await mint_enrollment_token(
        db_session, workspace_id=other_ws, created_by_user_id=target
    )
    token_of_owner = await mint_enrollment_token(
        db_session, workspace_id=ws, created_by_user_id=owner
    )
    invite_here = await _invite(db_session, ws, target)
    invite_there = await _invite(db_session, other_ws, target)
    invite_of_owner = await _invite(db_session, ws, owner)
    await db_session.commit()

    change = await remove_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()

    assert change.revoked_enrollment_tokens == 1
    assert change.revoked_invitations == 1
    assert await _token_revoked(db_session, token_here)
    assert not await _token_revoked(db_session, token_there)
    assert not await _token_revoked(db_session, token_of_owner)
    assert await _invitation_revoked(db_session, invite_here)
    assert not await _invitation_revoked(db_session, invite_there)
    assert not await _invitation_revoked(db_session, invite_of_owner)
    state, _ = await consume_enrollment_token(db_session, token_here, worker_id=None)
    assert state is EnrollmentState.REVOKED


async def test_sweep_skips_dead_tokens_and_accepted_invitations(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    exhausted = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=target)
    await consume_enrollment_token(db_session, exhausted, worker_id=None)
    expired = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=target)
    await db_session.execute(
        text("UPDATE worker_enrollment_tokens SET expires_at = :t WHERE token_hash = :h"),
        {"t": datetime.now(UTC) - timedelta(seconds=1), "h": hash_token(expired)},
    )
    accepted = await _invite(db_session, ws, target)
    await db_session.execute(
        text("UPDATE invitations SET accepted_at = now() WHERE token_hash = :h"),
        {"h": hash_token(accepted)},
    )
    await db_session.commit()

    change = await remove_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()

    assert change.revoked_enrollment_tokens == 0
    assert change.revoked_invitations == 0
    assert not await _token_revoked(db_session, exhausted)
    assert not await _token_revoked(db_session, expired)
    assert not await _invitation_revoked(db_session, accepted)


async def test_leave_revokes_own_tokens_and_invitations(db_session, ws):
    await _member(db_session, ws, "owner", "Owner")
    leaver = await _member(db_session, ws, "owner", "Leaver")
    token = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=leaver)
    invite = await _invite(db_session, ws, leaver)
    await db_session.commit()

    change = await leave_workspace(db_session, workspace_id=ws, user_id=leaver)
    await db_session.commit()

    assert (change.revoked_enrollment_tokens, change.revoked_invitations) == (1, 1)
    assert await _token_revoked(db_session, token)
    assert await _invitation_revoked(db_session, invite)


async def test_disable_revokes_and_enable_does_not_restore(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    token = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=target)
    invite = await _invite(db_session, ws, target)
    await db_session.commit()

    change = await disable_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()
    assert (change.revoked_enrollment_tokens, change.revoked_invitations) == (1, 1)

    await enable_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()
    assert await _token_revoked(db_session, token)
    assert await _invitation_revoked(db_session, invite)


# --- demote -------------------------------------------------------------------


async def test_demote_revokes_pending_invitations_but_keeps_tokens(db_session, ws, other_ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    await add_member(db_session, workspace_id=other_ws, user_id=target, role="owner")
    token = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=target)
    invite_here = await _invite(db_session, ws, target)
    invite_there = await _invite(db_session, other_ws, target)
    await db_session.commit()

    change = await change_member_role(
        db_session, workspace_id=ws, user_id=target, role="member", actor_user_id=owner
    )
    await db_session.commit()

    assert change.revoked_invitations == 1
    assert change.revoked_enrollment_tokens == 0
    assert await _invitation_revoked(db_session, invite_here)
    assert not await _invitation_revoked(db_session, invite_there)
    assert not await _token_revoked(db_session, token)


async def test_promote_revokes_nothing(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "member", "Target")
    token = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=target)
    await db_session.commit()

    change = await change_member_role(
        db_session, workspace_id=ws, user_id=target, role="owner", actor_user_id=owner
    )
    await db_session.commit()

    assert change.revoked_invitations == 0
    assert not await _token_revoked(db_session, token)


# --- host CLI global disable ----------------------------------------------------


async def test_global_disable_revokes_tokens_and_invitations_in_every_workspace(
    db_session, ws, other_ws
):
    uid = await _member(db_session, ws, "owner", "Ada")
    await add_member(db_session, workspace_id=other_ws, user_id=uid, role="owner")
    # Another enabled owner in each workspace, so the last-owner rule allows it.
    ben = await _member(db_session, ws, "owner", "Ben")
    await add_member(db_session, workspace_id=other_ws, user_id=ben, role="owner")
    token_a = await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=uid)
    token_b = await mint_enrollment_token(db_session, workspace_id=other_ws, created_by_user_id=uid)
    invite_a = await _invite(db_session, ws, uid)
    invite_b = await _invite(db_session, other_ws, uid)
    await db_session.commit()

    result = await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    assert result.revoked_enrollment_tokens == 2
    assert result.revoked_invitations == 2
    for token in (token_a, token_b):
        assert await _token_revoked(db_session, token)
    for invite in (invite_a, invite_b):
        assert await _invitation_revoked(db_session, invite)

    # Enable lifts the lock; revoked credentials stay revoked.
    await user_cli.set_user_lock(db_session, uid, disabled=False)
    await db_session.commit()
    assert await _token_revoked(db_session, token_a)
    assert await _invitation_revoked(db_session, invite_a)


async def test_global_disable_audit_rows_carry_revoked_counts(db_session, ws, other_ws):
    uid = await _member(db_session, ws, "owner", "Ada")
    await add_member(db_session, workspace_id=other_ws, user_id=uid, role="member")
    await _member(db_session, ws, "owner", "Ben")
    await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=uid)
    await mint_enrollment_token(db_session, workspace_id=ws, created_by_user_id=uid)
    await _invite(db_session, ws, uid)
    await db_session.commit()

    await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    res = await db_session.execute(
        text("SELECT workspace_id::text, payload FROM admin_actions WHERE action = 'disable_user'")
    )
    payloads = {row[0]: row[1] for row in res.all()}
    assert payloads[ws] == {
        "revoked_enrollment_tokens": 2,
        "revoked_invitations": 1,
        "force": False,
    }
    assert payloads[other_ws] == {
        "revoked_enrollment_tokens": 0,
        "revoked_invitations": 0,
        "force": False,
    }
