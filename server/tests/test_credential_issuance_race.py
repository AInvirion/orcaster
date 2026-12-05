"""Credential issuance against offboarding (issue #97, audit gap 6).

PAT, enrollment token and invitation mints take the same per-workspace lock as
remove, leave, disable and demote (`lock_issuer`), plus a shared lock on the
issuer's `users` row against the host CLI global disable, and re-check under
those locks that the issuer is still an enabled member (owner for invitations)
with an enabled account. Transaction order:

- offboarding first: the mint waits for the lock and is then refused;
- mint first: the offboarding waits, and its sweep revokes the new credential.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import create_invitation
from orcaster_server.cli import user as user_cli
from orcaster_server.pats.service import mint_pat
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


async def test_mint_waiting_on_a_global_disable_is_refused(db_session, ws):
    target = await _member(db_session, ws, "member", "Target")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await user_cli.set_user_lock(first, target, disabled=True)
        blocked = asyncio.create_task(lock_issuer(second, workspace_id=ws, user_id=target))
        await asyncio.sleep(WAIT)
        assert not blocked.done(), "the mint must wait for the account lock"

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_MEMBER
        await second.rollback()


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
