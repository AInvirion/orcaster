"""Member access control of a workspace: remove, leave, disable, enable and
change role.

Policy (issue #97):
- An owner removes members and other owners, but never the last enabled owner.
  A member leaves by themselves under the same rule. An owner cannot remove or
  disable their own row: leaving is only `leave_workspace`.
- Disable is per workspace (`workspace_members.disabled_at`): the row, the role
  and the history stay, and the member is a non-member of that workspace for
  sessions, PATs and the switcher. It never touches `users.disabled_at`, the
  instance-wide lock that only the host CLI sets.
- Remove, leave and disable revoke the user's live PATs of that workspace, so
  they do not come back with a re-invite or a re-enable (revoked is terminal).
  Remove and leave also drop `user_active_workspace` if it points to the
  workspace.
- Role changes between `owner` and `member`; demoting the last enabled owner is
  refused (self-demote included). A disabled member's role can change; a
  disabled owner never counts as an enabled owner.

Concurrency: every mutation first locks the workspace row (`SELECT ... FOR
UPDATE`), a per-workspace mutex. Two owners removing or demoting each other at
the same time are serialized, and the second one sees the committed state, so
the count of enabled owners cannot reach zero. The owner actions also re-check
the actor under the lock (`ACTOR_NOT_OWNER`): the role that `require_workspace`
resolved before the lock may be stale if another owner removed, disabled or
demoted the actor in the meantime.

No function commits; the caller does (after writing the audit row). A target
that is not a member of `workspace_id` is `NOT_FOUND`, which the HTTP layer maps
to 404 so as not to disclose memberships of other tenants.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from orcaster_server.pats.models import PersonalAccessToken
from orcaster_server.workspaces.models import UserActiveWorkspace, Workspace, WorkspaceMember

ROLES = ("owner", "member")


class MemberError(enum.Enum):
    NOT_FOUND = "not_found"
    LAST_OWNER = "last_owner"
    SELF_ACTION = "self_action"
    INVALID_ROLE = "invalid_role"
    ACTOR_NOT_OWNER = "actor_not_owner"


class MemberActionError(Exception):
    """A member action was refused. `code` says why."""

    def __init__(self, code: MemberError) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class MemberChange:
    """Result of a member action, for the audit payload and the UI."""

    previous_role: str
    changed: bool = True
    revoked_pats: int = 0


async def count_enabled_owners(db: AsyncSession, workspace_id: str) -> int:
    res = await db.execute(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.disabled_at.is_(None),
        )
    )
    return int(res.scalar_one())


async def _lock_workspace(db: AsyncSession, workspace_id: str) -> None:
    """Per-workspace mutex for membership mutations (see the module docstring)."""
    await db.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())


async def _load_member(db: AsyncSession, workspace_id: str, user_id: str) -> WorkspaceMember:
    # `populate_existing`: the identity map may hold a copy read before the lock.
    res = await db.execute(
        select(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .execution_options(populate_existing=True)
    )
    member = res.scalar_one_or_none()
    if member is None:
        raise MemberActionError(MemberError.NOT_FOUND)
    return member


async def _guard_last_owner(db: AsyncSession, member: WorkspaceMember) -> None:
    """Refuses taking away the last enabled owner of the workspace."""
    if member.role != "owner" or member.disabled_at is not None:
        return
    if await count_enabled_owners(db, member.workspace_id) <= 1:
        raise MemberActionError(MemberError.LAST_OWNER)


async def _revoke_pats(db: AsyncSession, workspace_id: str, user_id: str) -> int:
    """Revokes the user's live PATs of the workspace. Returns how many."""
    res = await db.execute(
        update(PersonalAccessToken)
        .where(
            PersonalAccessToken.workspace_id == workspace_id,
            PersonalAccessToken.user_id == user_id,
            PersonalAccessToken.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC))
        .returning(PersonalAccessToken.id)
    )
    return len(res.all())


async def _delete_membership(db: AsyncSession, member: WorkspaceMember) -> MemberChange:
    workspace_id, user_id, role = member.workspace_id, member.user_id, member.role
    await db.execute(
        delete(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    revoked = await _revoke_pats(db, workspace_id, user_id)
    await db.execute(
        delete(UserActiveWorkspace).where(
            UserActiveWorkspace.user_id == user_id,
            UserActiveWorkspace.workspace_id == workspace_id,
        )
    )
    return MemberChange(previous_role=role, revoked_pats=revoked)


async def _locked_member(
    db: AsyncSession, workspace_id: str, user_id: str, *, actor_user_id: str | None = None
) -> WorkspaceMember:
    """Takes the workspace lock, re-checks the actor (owner actions) and loads the target."""
    await _lock_workspace(db, workspace_id)
    if actor_user_id is not None:
        try:
            actor = await _load_member(db, workspace_id, actor_user_id)
        except MemberActionError:
            raise MemberActionError(MemberError.ACTOR_NOT_OWNER) from None
        if actor.role != "owner" or actor.disabled_at is not None:
            raise MemberActionError(MemberError.ACTOR_NOT_OWNER)
    return await _load_member(db, workspace_id, user_id)


async def remove_member(
    db: AsyncSession, *, workspace_id: str, user_id: str, actor_user_id: str
) -> MemberChange:
    """An owner removes another member (or owner) of the workspace."""
    if user_id == actor_user_id:
        raise MemberActionError(MemberError.SELF_ACTION)
    member = await _locked_member(db, workspace_id, user_id, actor_user_id=actor_user_id)
    await _guard_last_owner(db, member)
    return await _delete_membership(db, member)


async def leave_workspace(db: AsyncSession, *, workspace_id: str, user_id: str) -> MemberChange:
    """A member (or owner) leaves the workspace by themselves."""
    member = await _locked_member(db, workspace_id, user_id)
    await _guard_last_owner(db, member)
    return await _delete_membership(db, member)


async def disable_member(
    db: AsyncSession, *, workspace_id: str, user_id: str, actor_user_id: str
) -> MemberChange:
    """Disables a membership in this workspace only. Idempotent (`changed=False`)."""
    if user_id == actor_user_id:
        raise MemberActionError(MemberError.SELF_ACTION)
    member = await _locked_member(db, workspace_id, user_id, actor_user_id=actor_user_id)
    if member.disabled_at is not None:
        return MemberChange(previous_role=member.role, changed=False)
    await _guard_last_owner(db, member)
    await db.execute(
        update(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .values(disabled_at=datetime.now(UTC))
    )
    revoked = await _revoke_pats(db, workspace_id, user_id)
    return MemberChange(previous_role=member.role, revoked_pats=revoked)


async def enable_member(
    db: AsyncSession, *, workspace_id: str, user_id: str, actor_user_id: str
) -> MemberChange:
    """Re-enables a membership. Revoked PATs stay revoked. Idempotent."""
    member = await _locked_member(db, workspace_id, user_id, actor_user_id=actor_user_id)
    if member.disabled_at is None:
        return MemberChange(previous_role=member.role, changed=False)
    await db.execute(
        update(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .values(disabled_at=None)
    )
    return MemberChange(previous_role=member.role)


async def change_member_role(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str,
    role: str,
    actor_user_id: str,
) -> MemberChange:
    """Changes the role between `owner` and `member`. Idempotent (`changed=False`).

    Self-demote follows the same last-owner guard as any other demote.
    """
    if role not in ROLES:
        raise MemberActionError(MemberError.INVALID_ROLE)
    member = await _locked_member(db, workspace_id, user_id, actor_user_id=actor_user_id)
    if member.role == role:
        return MemberChange(previous_role=role, changed=False)
    if role == "member":
        await _guard_last_owner(db, member)
    previous = member.role
    await db.execute(
        update(WorkspaceMember)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
        .values(role=role)
    )
    return MemberChange(previous_role=previous)
