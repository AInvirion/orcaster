"""Credential issuance against offboarding (issue #97, audit gap 6).

PAT, enrollment token and invitation mints take the same per-workspace lock as
remove, leave, disable and demote (`lock_issuer`), plus a shared lock on the
issuer's `users` row against the host CLI global disable, and re-check under
those locks that the issuer is still an enabled member (owner for invitations)
with an enabled account. Transaction order:

- offboarding first: the mint waits for the lock and is then refused;
- mint first: the offboarding waits, and its sweep revokes the new credential.

The workspace mutex is `FOR NO KEY UPDATE`: a foreign-key check on the
workspace row (the host CLI audit insert, an invitation join's membership
insert) does not wait for it, so neither deadlocks against a mutex holder that
waits for a row the other transaction holds.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import (
    InvitationState,
    consume_invitation,
    create_invitation,
)
from orcaster_server.cli import user as user_cli
from orcaster_server.pats.service import mint_pat
from orcaster_server.workspaces import seam
from orcaster_server.workspaces.enrollment import mint_enrollment_token
from orcaster_server.workspaces.members import (
    MemberActionError,
    MemberError,
    change_member_role,
    disable_member,
    lock_issuer,
    remove_member,
)
from orcaster_server.workspaces.service import add_member, create_workspace

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")
WAIT = 0.3


async def _member(db, ws: str, role: str, name: str) -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
    )
    uid = str(row.scalar_one())
    await add_member(db, workspace_id=ws, user_id=uid, role=role)
    return uid


@pytest.fixture
async def ws(db_session) -> str:
    wid = await create_workspace(db_session, name="Acme", slug="acme")
    await db_session.commit()
    return wid


async def _mint(db, kind: str, ws: str, uid: str) -> str:
    """Mints one credential of `kind`; returns the hash to look it up."""
    if kind == "pat":
        token = await mint_pat(db, user_id=uid, workspace_id=ws)
    elif kind == "enrollment_token":
        token = await mint_enrollment_token(db, workspace_id=ws, created_by_user_id=uid)
    else:
        token = await create_invitation(
            db,
            CFG,
            payload={"workspace_id": ws, "role": "member"},
            label="x",
            created_by_user_id=uid,
        )
    return hash_token(token)


_TABLES = {
    "pat": "personal_access_tokens",
    "enrollment_token": "worker_enrollment_tokens",
    "invitation": "invitations",
}


async def _revoked(db, kind: str, token_hash: str) -> bool:
    res = await db.execute(
        text(f"SELECT revoked_at FROM {_TABLES[kind]} WHERE token_hash = :h"),  # noqa: S608
        {"h": token_hash},
    )
    return res.scalar_one() is not None


# --- lock_issuer outside a race ---------------------------------------------------


async def test_lock_issuer_accepts_an_enabled_member_and_owner(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    member = await _member(db_session, ws, "member", "Member")
    await db_session.commit()

    await lock_issuer(db_session, workspace_id=ws, user_id=member)
    await lock_issuer(db_session, workspace_id=ws, user_id=owner, owner_required=True)


async def test_lock_issuer_refuses_a_member_where_owner_is_required(db_session, ws):
    member = await _member(db_session, ws, "member", "Member")
    await db_session.commit()

    with pytest.raises(MemberActionError) as exc:
        await lock_issuer(db_session, workspace_id=ws, user_id=member, owner_required=True)
    assert exc.value.code is MemberError.ACTOR_NOT_OWNER


@pytest.mark.parametrize(
    "loss",
    [
        "DELETE FROM workspace_members WHERE user_id = :u",
        "UPDATE workspace_members SET disabled_at = now() WHERE user_id = :u",
        "UPDATE users SET disabled_at = now() WHERE id = :u",
    ],
)
async def test_lock_issuer_refuses_a_lost_membership_or_account(db_session, ws, loss):
    member = await _member(db_session, ws, "member", "Member")
    await db_session.execute(text(loss), {"u": member})
    await db_session.commit()

    with pytest.raises(MemberActionError) as exc:
        await lock_issuer(db_session, workspace_id=ws, user_id=member)
    assert exc.value.code is MemberError.ACTOR_NOT_MEMBER


# --- offboarding first: the mint is refused ---------------------------------------


@pytest.mark.parametrize("offboarding", ["remove", "disable"])
async def test_mint_waiting_on_an_offboarding_is_refused(db_session, ws, offboarding):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "member", "Target")
    await db_session.commit()
    action = remove_member if offboarding == "remove" else disable_member

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await action(first, workspace_id=ws, user_id=target, actor_user_id=owner)
        blocked = asyncio.create_task(lock_issuer(second, workspace_id=ws, user_id=target))
        await asyncio.sleep(WAIT)
        assert not blocked.done(), "the mint must wait for the offboarding"

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_MEMBER
        await second.rollback()


async def test_invitation_waiting_on_a_demote_is_refused(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await change_member_role(
            first, workspace_id=ws, user_id=target, role="member", actor_user_id=owner
        )
        blocked = asyncio.create_task(
            lock_issuer(second, workspace_id=ws, user_id=target, owner_required=True)
        )
        await asyncio.sleep(WAIT)
        assert not blocked.done()

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_OWNER
        await second.rollback()


async def _waiting_tuple_lock(db, pid: int) -> list[str]:
    """Relations on which backend `pid` holds a row (tuple) lock while it waits.

    PostgreSQL takes the tuple lock of a row before it waits for the
    transaction that holds that row, so it names the row the waiter needs.
    """
    res = await db.execute(
        text("SELECT relation::regclass::text FROM pg_locks WHERE pid = :p AND locktype = 'tuple'"),
        {"p": pid},
    )
    return list(res.scalars())


async def test_mint_waiting_on_a_global_disable_is_refused(db_session, ws, monkeypatch):
    """The CLI pauses after the account update, before its audit insert.

    At that point the CLI holds only the user's `users` row, no lock on the
    workspace row: the mint waits on the `users` row alone, so the test fails if
    `lock_issuer` reads the account without `FOR SHARE`. When the CLI resumes,
    its audit insert takes `FOR KEY SHARE` on the workspace row that the waiting
    mint holds as mutex; with a `FOR UPDATE` mutex that was a deadlock.
    """
    target = await _member(db_session, ws, "member", "Target")
    await db_session.commit()
    paused, release = asyncio.Event(), asyncio.Event()
    real_audit = user_cli.record_admin_action

    async def audit_after_release(*args, **kwargs):
        paused.set()
        await release.wait()
        return await real_audit(*args, **kwargs)

    monkeypatch.setattr(user_cli, "record_admin_action", audit_after_release)

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second, maker() as probe:
        cli = asyncio.create_task(user_cli.set_user_lock(first, target, disabled=True))
        await asyncio.wait_for(paused.wait(), timeout=5)
        mint_pid = (await second.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        blocked = asyncio.create_task(lock_issuer(second, workspace_id=ws, user_id=target))
        await asyncio.sleep(WAIT)
        assert not blocked.done(), "the mint must wait for the account lock"
        assert await _waiting_tuple_lock(probe, mint_pid) == ["users"]

        release.set()
        await asyncio.wait_for(cli, timeout=5)
        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await asyncio.wait_for(blocked, timeout=5)
        assert exc.value.code is MemberError.ACTOR_NOT_MEMBER
        await second.rollback()

    res = await db_session.execute(
        text("SELECT count(*) FROM admin_actions WHERE action = 'disable_user'")
    )
    assert res.scalar_one() == 1


async def test_join_and_a_disable_of_the_issuer_do_not_deadlock(db_session, ws):
    """Cara joins with Ben's invitation while Ada disables Ben.

    Join consumes (locks) the invitation; Disable holds the workspace mutex and
    waits for that invitation row to revoke it; Join then inserts the membership,
    whose foreign-key check needs `FOR KEY SHARE` on the workspace row. With a
    `FOR UPDATE` mutex that was a deadlock. Now Join commits first with a valid
    issuer (Disable had not committed), and Disable finds the invitation
    accepted, so nothing is left to revoke.
    """
    owner = await _member(db_session, ws, "owner", "Ada")
    issuer = await _member(db_session, ws, "owner", "Ben")
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Cara') RETURNING id")
    )
    joiner = str(row.scalar_one())
    await db_session.commit()
    token = await create_invitation(
        db_session,
        CFG,
        payload={"workspace_id": ws, "role": "member"},
        label="x",
        created_by_user_id=issuer,
    )
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as join, maker() as offboard:
        state, inv = await consume_invitation(join, token, user_id=joiner)
        assert state is InvitationState.OK
        assert not await seam.is_invitation_refused(join, inv)
        disable = asyncio.create_task(
            disable_member(offboard, workspace_id=ws, user_id=issuer, actor_user_id=owner)
        )
        await asyncio.sleep(WAIT)
        assert not disable.done(), "the disable must wait for the consumed invitation"

        await asyncio.wait_for(
            seam.on_invitation_accepted(join, SimpleNamespace(id=joiner), inv, None), timeout=5
        )
        await join.commit()
        change = await asyncio.wait_for(disable, timeout=5)
        await offboard.commit()

    assert change.revoked_invitations == 0
    res = await db_session.execute(
        text(
            "SELECT user_id::text, disabled_at FROM workspace_members "
            "WHERE workspace_id = :w AND user_id IN (:i, :j)"
        ),
        {"w": ws, "i": issuer, "j": joiner},
    )
    rows = {r[0]: r[1] for r in res.all()}
    assert rows[joiner] is None
    assert rows[issuer] is not None


# --- mint first: the offboarding sweep revokes it ---------------------------------


@pytest.mark.parametrize("kind", sorted(_TABLES))
async def test_offboarding_waiting_on_a_mint_revokes_the_new_credential(db_session, ws, kind):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await lock_issuer(
            first, workspace_id=ws, user_id=target, owner_required=kind == "invitation"
        )
        token_hash = await _mint(first, kind, ws, target)
        blocked = asyncio.create_task(
            remove_member(second, workspace_id=ws, user_id=target, actor_user_id=owner)
        )
        await asyncio.sleep(WAIT)
        assert not blocked.done(), "the offboarding must wait for the mint"

        await first.commit()
        await blocked
        await second.commit()

    assert await _revoked(db_session, kind, token_hash)


@pytest.mark.parametrize("kind", ["enrollment_token", "invitation"])
async def test_global_disable_waiting_on_a_mint_revokes_the_new_credential(db_session, ws, kind):
    # A second owner, so the disable does not leave the workspace without one.
    await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "owner", "Target")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await lock_issuer(first, workspace_id=ws, user_id=target, owner_required=True)
        token_hash = await _mint(first, kind, ws, target)
        blocked = asyncio.create_task(user_cli.set_user_lock(second, target, disabled=True))
        await asyncio.sleep(WAIT)
        assert not blocked.done(), "the account lock must wait for the mint"

        await first.commit()
        await blocked
        await second.commit()

    assert await _revoked(db_session, kind, token_hash)
