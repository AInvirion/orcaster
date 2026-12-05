"""Service tests of workspace member access control (issue #97).

Remove, leave, disable, enable and change role (`workspaces/members.py`), the
last-enabled-owner guard (also under concurrent requests), and the queries that
must treat a disabled membership as a non-membership: active workspace
resolution, the switcher list, `set_active_workspace` and `resolve_pat`.
Direct service tests against `db_session`; the HTTP layer lives in
`test_workspace_members_page.py`.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from orcaster_server.pats.service import PatState, mint_pat, resolve_pat
from orcaster_server.workspaces.members import (
    MemberActionError,
    MemberError,
    change_member_role,
    count_enabled_owners,
    disable_member,
    enable_member,
    leave_workspace,
    remove_member,
)
from orcaster_server.workspaces.service import (
    add_member,
    create_workspace,
    list_members,
    list_membership_workspaces,
    resolve_active_workspace,
    set_active_workspace,
)


async def _user(db, name: str = "User") -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
    )
    return str(row.scalar_one())


async def _workspace(db, slug: str) -> str:
    return await create_workspace(db, name=slug.title(), slug=slug)


async def _member(db, ws: str, role: str = "member", name: str = "User") -> str:
    uid = await _user(db, name)
    await add_member(db, workspace_id=ws, user_id=uid, role=role)
    return uid


async def _row(db, ws: str, uid: str):
    res = await db.execute(
        text(
            "SELECT role, disabled_at FROM workspace_members "
            "WHERE workspace_id = :w AND user_id = :u"
        ),
        {"w": ws, "u": uid},
    )
    return res.one_or_none()


async def _active(db, uid: str) -> str | None:
    res = await db.execute(
        text("SELECT workspace_id::text FROM user_active_workspace WHERE user_id = :u"),
        {"u": uid},
    )
    return res.scalar_one_or_none()


async def _expect(code: MemberError, coro) -> None:
    with pytest.raises(MemberActionError) as exc:
        await coro
    assert exc.value.code is code


@pytest.fixture
async def ws(db_session) -> str:
    wid = await _workspace(db_session, "acme")
    await db_session.commit()
    return wid


# --- remove -----------------------------------------------------------------


async def test_remove_member_deletes_row_and_revokes_pats_of_that_workspace(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    target = await _member(db_session, ws, "member", "Target")
    other_ws = await _workspace(db_session, "other")
    await add_member(db_session, workspace_id=other_ws, user_id=target, role="member")
    pat_here = await mint_pat(db_session, user_id=target, workspace_id=ws)
    pat_there = await mint_pat(db_session, user_id=target, workspace_id=other_ws)
    await set_active_workspace(db_session, user_id=target, workspace_id=ws)
    await db_session.commit()

    change = await remove_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()

    assert change.previous_role == "member"
    assert change.revoked_pats == 1
    assert await _row(db_session, ws, target) is None
    assert (await resolve_pat(db_session, pat_here)).state is PatState.INVALID
    assert (await resolve_pat(db_session, pat_there)).state is PatState.OK
    assert await _active(db_session, target) is None


async def test_remove_member_keeps_active_row_pointing_elsewhere(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    target = await _member(db_session, ws)
    other_ws = await _workspace(db_session, "other")
    await add_member(db_session, workspace_id=other_ws, user_id=target, role="member")
    await set_active_workspace(db_session, user_id=target, workspace_id=other_ws)
    await db_session.commit()

    await remove_member(db_session, workspace_id=ws, user_id=target, actor_user_id=owner)
    await db_session.commit()

    assert await _active(db_session, target) == other_ws


async def test_remove_another_owner_when_another_enabled_owner_remains(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_owner = await _member(db_session, ws, "owner")
    await db_session.commit()

    change = await remove_member(
        db_session, workspace_id=ws, user_id=other_owner, actor_user_id=owner
    )
    await db_session.commit()

    assert change.previous_role == "owner"
    assert await count_enabled_owners(db_session, ws) == 1


async def test_remove_refuses_self(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    await _member(db_session, ws, "owner")
    await db_session.commit()

    await _expect(
        MemberError.SELF_ACTION,
        remove_member(db_session, workspace_id=ws, user_id=owner, actor_user_id=owner),
    )


async def test_disabled_owner_cannot_remove(db_session, ws):
    only_owner = await _member(db_session, ws, "owner")
    disabled_owner = await _member(db_session, ws, "owner")
    await db_session.execute(
        text(
            "UPDATE workspace_members SET disabled_at = now() "
            "WHERE workspace_id = :w AND user_id = :u"
        ),
        {"w": ws, "u": disabled_owner},
    )
    await db_session.commit()

    await _expect(
        MemberError.ACTOR_NOT_OWNER,
        remove_member(
            db_session, workspace_id=ws, user_id=only_owner, actor_user_id=disabled_owner
        ),
    )
    assert await _row(db_session, ws, only_owner) is not None


async def test_remove_target_of_another_workspace_is_not_found(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_ws = await _workspace(db_session, "other")
    stranger = await _member(db_session, other_ws)
    await db_session.commit()

    await _expect(
        MemberError.NOT_FOUND,
        remove_member(db_session, workspace_id=ws, user_id=stranger, actor_user_id=owner),
    )
    assert await _row(db_session, other_ws, stranger) is not None


# --- leave ------------------------------------------------------------------


async def test_member_leaves_and_their_pats_are_revoked(db_session, ws):
    await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    pat = await mint_pat(db_session, user_id=member, workspace_id=ws)
    await set_active_workspace(db_session, user_id=member, workspace_id=ws)
    await db_session.commit()

    change = await leave_workspace(db_session, workspace_id=ws, user_id=member)
    await db_session.commit()

    assert change.revoked_pats == 1
    assert await _row(db_session, ws, member) is None
    assert (await resolve_pat(db_session, pat)).state is PatState.INVALID
    assert await _active(db_session, member) is None


async def test_owner_leaves_when_another_enabled_owner_remains(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    await _member(db_session, ws, "owner")
    await db_session.commit()

    await leave_workspace(db_session, workspace_id=ws, user_id=owner)
    await db_session.commit()

    assert await _row(db_session, ws, owner) is None


async def test_last_enabled_owner_cannot_leave(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    disabled_owner = await _member(db_session, ws, "owner")
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=disabled_owner, actor_user_id=owner)
    await db_session.commit()

    await _expect(
        MemberError.LAST_OWNER, leave_workspace(db_session, workspace_id=ws, user_id=owner)
    )


async def test_leave_without_membership_is_not_found(db_session, ws):
    outsider = await _user(db_session)
    await db_session.commit()

    await _expect(
        MemberError.NOT_FOUND, leave_workspace(db_session, workspace_id=ws, user_id=outsider)
    )


# --- disable / enable -------------------------------------------------------


async def test_disable_member_keeps_row_and_role_and_revokes_pats(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    pat = await mint_pat(db_session, user_id=member, workspace_id=ws)
    await db_session.commit()

    change = await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert change.changed is True
    assert change.revoked_pats == 1
    row = await _row(db_session, ws, member)
    assert row.role == "member"
    assert row.disabled_at is not None
    assert (await resolve_pat(db_session, pat)).state is PatState.INVALID


async def test_disable_is_idempotent(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    change = await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)

    assert change.changed is False


async def test_disable_refuses_self(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    await _member(db_session, ws, "owner")
    await db_session.commit()

    await _expect(
        MemberError.SELF_ACTION,
        disable_member(db_session, workspace_id=ws, user_id=owner, actor_user_id=owner),
    )


async def test_member_cannot_disable(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    actor = await _member(db_session, ws, "member")
    await db_session.commit()

    await _expect(
        MemberError.ACTOR_NOT_OWNER,
        disable_member(db_session, workspace_id=ws, user_id=owner, actor_user_id=actor),
    )


async def test_disable_target_of_another_workspace_is_not_found(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_ws = await _workspace(db_session, "other")
    stranger = await _member(db_session, other_ws)
    await db_session.commit()

    await _expect(
        MemberError.NOT_FOUND,
        disable_member(db_session, workspace_id=ws, user_id=stranger, actor_user_id=owner),
    )


async def test_enable_clears_disable_and_revoked_pats_stay_revoked(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    pat = await mint_pat(db_session, user_id=member, workspace_id=ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    change = await enable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert change.changed is True
    assert (await _row(db_session, ws, member)).disabled_at is None
    assert (await resolve_pat(db_session, pat)).state is PatState.INVALID
    fresh = await mint_pat(db_session, user_id=member, workspace_id=ws)
    assert (await resolve_pat(db_session, fresh)).state is PatState.OK


async def test_enable_target_of_another_workspace_is_not_found(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_ws = await _workspace(db_session, "other")
    stranger = await _member(db_session, other_ws)
    await db_session.commit()

    await _expect(
        MemberError.NOT_FOUND,
        enable_member(db_session, workspace_id=ws, user_id=stranger, actor_user_id=owner),
    )


# --- change role ------------------------------------------------------------


async def test_promote_member_to_owner(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()

    change = await change_member_role(
        db_session, workspace_id=ws, user_id=member, role="owner", actor_user_id=owner
    )
    await db_session.commit()

    assert change.previous_role == "member"
    assert change.changed is True
    assert (await _row(db_session, ws, member)).role == "owner"


async def test_demote_owner_when_another_enabled_owner_remains(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_owner = await _member(db_session, ws, "owner")
    await db_session.commit()

    await change_member_role(
        db_session, workspace_id=ws, user_id=other_owner, role="member", actor_user_id=owner
    )
    await db_session.commit()

    assert (await _row(db_session, ws, other_owner)).role == "member"


async def test_self_demote_allowed_when_another_enabled_owner_remains(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    await _member(db_session, ws, "owner")
    await db_session.commit()

    await change_member_role(
        db_session, workspace_id=ws, user_id=owner, role="member", actor_user_id=owner
    )
    await db_session.commit()

    assert (await _row(db_session, ws, owner)).role == "member"


async def test_self_demote_of_last_enabled_owner_refused(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    await db_session.commit()

    await _expect(
        MemberError.LAST_OWNER,
        change_member_role(
            db_session, workspace_id=ws, user_id=owner, role="member", actor_user_id=owner
        ),
    )


async def test_disabled_owner_does_not_count_for_the_demote_guard(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    disabled_owner = await _member(db_session, ws, "owner")
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=disabled_owner, actor_user_id=owner)
    await db_session.commit()

    await _expect(
        MemberError.LAST_OWNER,
        change_member_role(
            db_session, workspace_id=ws, user_id=owner, role="member", actor_user_id=owner
        ),
    )


async def test_globally_disabled_owner_does_not_count_for_the_demote_guard(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    locked_owner = await _member(db_session, ws, "owner")
    await db_session.execute(
        text("UPDATE users SET disabled_at = now() WHERE id = :u"), {"u": locked_owner}
    )
    await db_session.commit()

    assert await count_enabled_owners(db_session, ws) == 1
    await _expect(
        MemberError.LAST_OWNER,
        change_member_role(
            db_session, workspace_id=ws, user_id=owner, role="member", actor_user_id=owner
        ),
    )


async def test_leave_of_a_disabled_membership_is_refused(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    await _expect(
        MemberError.ACTOR_NOT_MEMBER,
        leave_workspace(db_session, workspace_id=ws, user_id=member),
    )
    await db_session.rollback()

    row = await _row(db_session, ws, member)
    assert row is not None
    assert row.disabled_at is not None


async def test_role_of_disabled_member_can_change(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    await change_member_role(
        db_session, workspace_id=ws, user_id=member, role="owner", actor_user_id=owner
    )
    await db_session.commit()

    row = await _row(db_session, ws, member)
    assert row.role == "owner"
    assert row.disabled_at is not None
    assert await count_enabled_owners(db_session, ws) == 1


async def test_change_role_rejects_unknown_role(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()

    await _expect(
        MemberError.INVALID_ROLE,
        change_member_role(
            db_session, workspace_id=ws, user_id=member, role="admin", actor_user_id=owner
        ),
    )


async def test_change_role_target_of_another_workspace_is_not_found(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    other_ws = await _workspace(db_session, "other")
    stranger = await _member(db_session, other_ws)
    await db_session.commit()

    await _expect(
        MemberError.NOT_FOUND,
        change_member_role(
            db_session, workspace_id=ws, user_id=stranger, role="owner", actor_user_id=owner
        ),
    )


# --- concurrency ------------------------------------------------------------


async def test_concurrent_mutual_removal_keeps_one_owner(db_session, ws):
    """Two owners remove each other at the same time: one wins, the other is refused.

    The first transaction holds the per-workspace lock until it commits; the
    second one blocks on it and, once released, re-checks its actor under the
    lock: B is no longer a member, so B cannot remove anyone.
    """
    owner_a = await _member(db_session, ws, "owner", "A")
    owner_b = await _member(db_session, ws, "owner", "B")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await remove_member(first, workspace_id=ws, user_id=owner_b, actor_user_id=owner_a)

        blocked = asyncio.create_task(
            remove_member(second, workspace_id=ws, user_id=owner_a, actor_user_id=owner_b)
        )
        await asyncio.sleep(0.3)
        assert not blocked.done(), "the second removal must wait for the first one"

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_OWNER
        await second.rollback()

    assert await count_enabled_owners(db_session, ws) == 1


async def test_actor_disabled_concurrently_loses_authority(db_session, ws):
    """A disables B while B demotes C: B's action waits and is then refused."""
    owner_a = await _member(db_session, ws, "owner", "A")
    owner_b = await _member(db_session, ws, "owner", "B")
    owner_c = await _member(db_session, ws, "owner", "C")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await disable_member(first, workspace_id=ws, user_id=owner_b, actor_user_id=owner_a)
        blocked = asyncio.create_task(
            change_member_role(
                second, workspace_id=ws, user_id=owner_c, role="member", actor_user_id=owner_b
            )
        )
        await asyncio.sleep(0.3)
        assert not blocked.done()

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_OWNER
        await second.rollback()

    assert (await _row(db_session, ws, owner_c)).role == "owner"


async def test_actor_with_a_disabled_account_is_refused(db_session, ws):
    """The host locked B's account: B's pending owner action is refused under the lock."""
    await _member(db_session, ws, "owner", "A")
    owner_b = await _member(db_session, ws, "owner", "B")
    member = await _member(db_session, ws, "member", "C")
    await db_session.execute(
        text("UPDATE users SET disabled_at = now() WHERE id = :u"), {"u": owner_b}
    )
    await db_session.commit()

    await _expect(
        MemberError.ACTOR_NOT_OWNER,
        change_member_role(
            db_session, workspace_id=ws, user_id=member, role="owner", actor_user_id=owner_b
        ),
    )
    await db_session.rollback()
    assert (await _row(db_session, ws, member)).role == "member"


async def test_actor_account_disabled_concurrently_loses_authority(db_session, ws):
    """The host CLI locks B's account while B promotes C: B's action waits on B's
    `users` row (`FOR SHARE` under the workspace lock) and is then refused."""
    await _member(db_session, ws, "owner", "A")
    owner_b = await _member(db_session, ws, "owner", "B")
    member = await _member(db_session, ws, "member", "C")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await first.execute(
            text("UPDATE users SET disabled_at = now() WHERE id = :u"), {"u": owner_b}
        )
        blocked = asyncio.create_task(
            change_member_role(
                second, workspace_id=ws, user_id=member, role="owner", actor_user_id=owner_b
            )
        )
        await asyncio.sleep(0.3)
        assert not blocked.done(), "the owner action must wait for the account lock"

        await first.commit()
        with pytest.raises(MemberActionError) as exc:
            await blocked
        assert exc.value.code is MemberError.ACTOR_NOT_OWNER
        await second.rollback()

    assert (await _row(db_session, ws, member)).role == "member"


# --- queries that skip disabled memberships ----------------------------------


async def test_resolve_active_workspace_skips_disabled_active_membership(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    other_ws = await _workspace(db_session, "other")
    await add_member(db_session, workspace_id=other_ws, user_id=member, role="owner")
    await set_active_workspace(db_session, user_id=member, workspace_id=ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert await resolve_active_workspace(db_session, member) == (other_ws, "owner")


async def test_resolve_active_workspace_is_none_with_only_disabled_memberships(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert await resolve_active_workspace(db_session, member) is None


async def test_switcher_and_set_active_skip_disabled_membership(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    other_ws = await _workspace(db_session, "other")
    await add_member(db_session, workspace_id=other_ws, user_id=member, role="member")
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    listed = [wid for wid, _name, _role in await list_membership_workspaces(db_session, member)]
    assert listed == [other_ws]
    assert await set_active_workspace(db_session, user_id=member, workspace_id=ws) is False


async def test_list_members_exposes_user_id_and_disabled_state(db_session, ws):
    owner = await _member(db_session, ws, "owner", "Owner")
    member = await _member(db_session, ws, "member", "Member")
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    rows = {m.user_id: m for m in await list_members(db_session, ws)}

    assert rows[owner].display_name == "Owner"
    assert rows[owner].disabled_at is None
    assert rows[member].role == "member"
    assert rows[member].disabled_at is not None


async def test_pat_of_disabled_membership_is_not_member(db_session, ws):
    member = await _member(db_session, ws)
    pat = await mint_pat(db_session, user_id=member, workspace_id=ws)
    await db_session.execute(
        text(
            "UPDATE workspace_members SET disabled_at = now() "
            "WHERE workspace_id = :w AND user_id = :u"
        ),
        {"w": ws, "u": member},
    )
    await db_session.commit()

    assert (await resolve_pat(db_session, pat)).state is PatState.NOT_MEMBER


# --- re-invite --------------------------------------------------------------


async def test_revoked_pats_do_not_revive_after_reinvite(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    pat = await mint_pat(db_session, user_id=member, workspace_id=ws)
    await db_session.commit()
    await remove_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert await add_member(db_session, workspace_id=ws, user_id=member, role="member") is True
    await db_session.commit()

    assert (await resolve_pat(db_session, pat)).state is PatState.INVALID


async def test_reinvite_of_disabled_member_keeps_it_disabled(db_session, ws):
    owner = await _member(db_session, ws, "owner")
    member = await _member(db_session, ws)
    await db_session.commit()
    await disable_member(db_session, workspace_id=ws, user_id=member, actor_user_id=owner)
    await db_session.commit()

    assert await add_member(db_session, workspace_id=ws, user_id=member, role="owner") is False
    await db_session.commit()

    row = await _row(db_session, ws, member)
    assert row.role == "member"
    assert row.disabled_at is not None
