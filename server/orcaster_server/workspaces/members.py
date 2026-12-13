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
- Remove, leave and disable revoke, in the same transaction, the user's live
  credentials of that workspace: PATs, worker enrollment tokens they minted
  (unexpired, uses left) and pending invitations they issued. They do not come
  back with a re-invite or a re-enable (revoked is terminal). Remove and leave
  also drop `user_active_workspace` if it points to the workspace.
- Role changes between `owner` and `member`; demoting the last enabled owner is
  refused (self-demote included). A demote also revokes the pending invitations
  the demoted owner issued for the workspace. A disabled member's role can
  change; a disabled owner never counts as an enabled owner.

Concurrency: every mutation first locks the workspace row (`SELECT ... FOR NO
KEY UPDATE`), a per-workspace mutex. Two owners removing or demoting each other
at the same time are serialized, and the second one sees the committed state,
so the count of enabled owners cannot reach zero. The owner actions also re-check
the actor under the lock (`ACTOR_NOT_OWNER`): the role that `require_workspace`
resolved before the lock may be stale if another owner removed, disabled or
demoted the actor in the meantime, or the host locked the actor's account (read
under `FOR SHARE` on the `users` row).

Credential issuance (PAT, enrollment token, invitation) calls `lock_issuer`
before inserting: it takes the same workspace lock plus a shared lock on the
issuer's `users` row, and re-checks the issuer under them. A mint that races an
offboarding is therefore either refused (the offboarding committed first) or
committed before the offboarding's sweep runs, which then revokes it. The host
CLI global disable updates the `users` row, so it serializes with the shared
lock the same way.

Invitation consumption (join, registration) does not take the mutex. It locks
the invitation row with its conditional UPDATE, and every action that
invalidates the issuer (remove, leave, disable, demote, global disable) revokes
the issuer's pending invitations with an UPDATE of that same row. So either the
offboarding commits first and the consumption finds the invitation revoked, or
the consumption commits first (its issuer check saw the issuer still valid)
and the offboarding then finds the invitation accepted. The consumption does
read the workspace row `FOR SHARE` (issue #53, `is_workspace_disabled(lock=True)`)
before it updates the invitation row, and holds it until its commit: that lock
conflicts with the mutex, so a mutation waits for an in-flight acceptance (or
the acceptance waits for the mutation). Both sides take the workspace row
before the invitation row, and the acceptance holds no other row that a
mutation locks before it, so the two do not form a lock cycle. The membership
insert of the join takes `FOR KEY SHARE` on the workspace row, which does not
conflict with the mutex.

No function commits; the caller does (after writing the audit row). A target
that is not a member of `workspace_id` is `NOT_FOUND`, which the HTTP layer maps
to 404 so as not to disclose memberships of other tenants.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from orcaster_server.auth.models import Invitation, User
from orcaster_server.pats.models import PersonalAccessToken
from orcaster_server.workspaces.models import (
    UserActiveWorkspace,
    WorkerEnrollmentToken,
    Workspace,
    WorkspaceMember,
)

ROLES = ("owner", "member")


class MemberError(enum.Enum):
    NOT_FOUND = "not_found"
    LAST_OWNER = "last_owner"
    SELF_ACTION = "self_action"
    INVALID_ROLE = "invalid_role"
    ACTOR_NOT_OWNER = "actor_not_owner"
    ACTOR_NOT_MEMBER = "actor_not_member"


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
    revoked_enrollment_tokens: int = 0
    revoked_invitations: int = 0

    def audit_counts(self) -> dict[str, int]:
        """Revocation counts for the audit payload."""
        return {
            "revoked_pats": self.revoked_pats,
            "revoked_enrollment_tokens": self.revoked_enrollment_tokens,
            "revoked_invitations": self.revoked_invitations,
        }


async def count_enabled_owners(db: AsyncSession, workspace_id: str) -> int:
    """Owners who can still act: enabled membership and enabled account.

    `FOR SHARE` on the owners' `users` rows holds the count through the commit,
    so a concurrent host CLI global disable cannot drop the last usable owner.
    """
    res = await db.execute(
        select(WorkspaceMember.user_id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.disabled_at.is_(None),
            User.disabled_at.is_(None),
        )
        .with_for_update(read=True, of=User)
    )
    return len(res.all())


async def _lock_workspace(db: AsyncSession, workspace_id: str) -> None:
    """Per-workspace mutex for membership mutations (see the module docstring).

    `FOR NO KEY UPDATE`, not `FOR UPDATE`: it conflicts with itself, so the
    holders of the mutex are still serialized, but not with the `FOR KEY SHARE`
    that a foreign-key check takes on the workspace row. An insert into
    `admin_actions` or `workspace_members` by another transaction (host CLI
    audit row, invitation join) therefore does not wait for the mutex, which
    would deadlock when that transaction holds a row the mutex holder needs next
    (the issuer's `users` row, the invitation row). The `FOR SHARE` read of an
    invitation acceptance (issue #53) DOES conflict with the mutex: the
    acceptance takes it before the invitation row, so the order matches.
    """
    await db.execute(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(key_share=True)
    )


async def _account_disabled_at(db: AsyncSession, user_id: str) -> datetime | None:
    """`users.disabled_at` of the user under `FOR SHARE`, held through the commit.

    The host CLI global disable updates that row, so it waits for this
    transaction, or this read waits for it and sees its commit.
    """
    return (
        await db.execute(
            select(User.disabled_at)
            .where(User.id == user_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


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


async def revoke_enrollment_tokens(
    db: AsyncSession, *, user_id: str, workspace_id: str | None = None
) -> list[str]:
    """Revokes the live enrollment tokens minted by the user.

    Live: not revoked, not expired and with uses left (a partly used multi-use
    token included). Scoped to `workspace_id`, or every workspace when None
    (host CLI global disable). Returns the workspace id of each revoked token.
    """
    conditions = [
        WorkerEnrollmentToken.created_by_user_id == user_id,
        WorkerEnrollmentToken.revoked_at.is_(None),
        WorkerEnrollmentToken.expires_at > func.now(),
        WorkerEnrollmentToken.use_count < WorkerEnrollmentToken.max_uses,
    ]
    if workspace_id is not None:
        conditions.append(WorkerEnrollmentToken.workspace_id == workspace_id)
    res = await db.execute(
        update(WorkerEnrollmentToken)
        .where(*conditions)
        .values(revoked_at=datetime.now(UTC))
        .returning(WorkerEnrollmentToken.workspace_id)
    )
    return [str(w) for w in res.scalars()]


async def revoke_invitations(
    db: AsyncSession, *, user_id: str, workspace_id: str | None = None
) -> list[str]:
    """Revokes the pending invitations issued by the user.

    Pending: not accepted, not revoked and not expired. The target workspace
    lives in the payload (`payload.workspace_id`). Scoped to `workspace_id`, or
    every workspace when None. Returns the payload workspace id of each revoked
    invitation.
    """
    target = Invitation.payload["workspace_id"].astext
    conditions = [
        Invitation.created_by_user_id == user_id,
        Invitation.accepted_at.is_(None),
        Invitation.revoked_at.is_(None),
        Invitation.expires_at > func.now(),
    ]
    if workspace_id is not None:
        conditions.append(target == workspace_id)
    res = await db.execute(
        update(Invitation).where(*conditions).values(revoked_at=datetime.now(UTC)).returning(target)
    )
    return [str(w) for w in res.scalars()]


async def _revoke_workspace_credentials(
    db: AsyncSession, workspace_id: str, user_id: str
) -> tuple[int, int, int]:
    """PATs, enrollment tokens and invitations of the user in the workspace."""
    pats = await _revoke_pats(db, workspace_id, user_id)
    tokens = await revoke_enrollment_tokens(db, user_id=user_id, workspace_id=workspace_id)
    invitations = await revoke_invitations(db, user_id=user_id, workspace_id=workspace_id)
    return pats, len(tokens), len(invitations)


async def _delete_membership(db: AsyncSession, member: WorkspaceMember) -> MemberChange:
    workspace_id, user_id, role = member.workspace_id, member.user_id, member.role
    await db.execute(
        delete(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    pats, tokens, invitations = await _revoke_workspace_credentials(db, workspace_id, user_id)
    await db.execute(
        delete(UserActiveWorkspace).where(
            UserActiveWorkspace.user_id == user_id,
            UserActiveWorkspace.workspace_id == workspace_id,
        )
    )
    return MemberChange(
        previous_role=role,
        revoked_pats=pats,
        revoked_enrollment_tokens=tokens,
        revoked_invitations=invitations,
    )


async def _locked_member(
    db: AsyncSession, workspace_id: str, user_id: str, *, actor_user_id: str | None = None
) -> WorkspaceMember:
    """Takes the workspace lock, re-checks the actor (owner actions) and loads the target."""
    await _lock_workspace(db, workspace_id)
    if actor_user_id is not None:
        # The account too, like `lock_issuer`: a host CLI global disable that
        # committed while this request waited for the lock stops the action.
        if await _account_disabled_at(db, actor_user_id) is not None:
            raise MemberActionError(MemberError.ACTOR_NOT_OWNER)
        try:
            actor = await _load_member(db, workspace_id, actor_user_id)
        except MemberActionError:
            raise MemberActionError(MemberError.ACTOR_NOT_OWNER) from None
        if actor.role != "owner" or actor.disabled_at is not None:
            raise MemberActionError(MemberError.ACTOR_NOT_OWNER)
    return await _load_member(db, workspace_id, user_id)


async def lock_issuer(
    db: AsyncSession, *, workspace_id: str, user_id: str, owner_required: bool = False
) -> None:
    """Serializes a credential mint against offboarding and re-checks the issuer.

    Takes the per-workspace lock (the one remove, leave, disable and role change
    take) and `FOR SHARE` on the issuer's `users` row (the host CLI global
    disable updates it). Under both locks the issuer must still be an enabled
    member, owner when `owner_required`, with an enabled account. Hold the locks
    through the commit: call it in the same transaction that inserts the
    credential, before the insert.

    Raises `ACTOR_NOT_MEMBER` (membership gone or disabled, or account disabled)
    or `ACTOR_NOT_OWNER` (enabled member without the owner role).
    """
    await _lock_workspace(db, workspace_id)
    account_disabled = await _account_disabled_at(db, user_id)
    try:
        member = await _load_member(db, workspace_id, user_id)
    except MemberActionError:
        raise MemberActionError(MemberError.ACTOR_NOT_MEMBER) from None
    if member.disabled_at is not None or account_disabled is not None:
        raise MemberActionError(MemberError.ACTOR_NOT_MEMBER)
    if owner_required and member.role != "owner":
        raise MemberActionError(MemberError.ACTOR_NOT_OWNER)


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
    """A member (or owner) leaves the workspace by themselves.

    Under the workspace lock the leaver must still hold an enabled membership:
    a disable that commits first wins, so the disabled row is not deleted.
    """
    member = await _locked_member(db, workspace_id, user_id)
    if member.disabled_at is not None:
        raise MemberActionError(MemberError.ACTOR_NOT_MEMBER)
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
    pats, tokens, invitations = await _revoke_workspace_credentials(db, workspace_id, user_id)
    return MemberChange(
        previous_role=member.role,
        revoked_pats=pats,
        revoked_enrollment_tokens=tokens,
        revoked_invitations=invitations,
    )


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

    Self-demote follows the same last-owner guard as any other demote. A demote
    revokes the pending invitations the user issued for the workspace.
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
    revoked_invitations = 0
    if role == "member":
        # A member cannot invite: the invitations issued as owner go too.
        revoked_invitations = len(
            await revoke_invitations(db, user_id=user_id, workspace_id=workspace_id)
        )
    return MemberChange(previous_role=previous, revoked_invitations=revoked_invitations)


@dataclass(frozen=True)
class EnrolledWorker:
    """A live worker of the workspace and the user whose token enrolled it."""

    user_id: str
    display_name: str | None
    worker_id: str
    name: str | None
    hostname: str
    status: str


# Who enrolled each live worker of the workspace. Three sources, deduplicated:
# - token uses joined to their token (`worker_enrollment_token_uses`);
# - the legacy single-use mark `worker_enrollment_tokens.used_by_worker_id`;
# - the audit rows, for tokens whose row was deleted (the delete cascades the
#   uses): the consumption row names the worker and the token, the mint row of
#   that token names its creator (`actor`).
# Only workers of the same workspace that are not soft-deleted.
_SQL_ENROLLED_WORKERS = text(
    """
    WITH enrolled AS (
        SELECT t.created_by_user_id::text AS user_id, u.worker_id::text AS worker_id
        FROM worker_enrollment_token_uses u
        JOIN worker_enrollment_tokens t ON t.id = u.token_id
        WHERE t.workspace_id = :ws AND t.created_by_user_id IS NOT NULL
          AND u.worker_id IS NOT NULL
        UNION
        SELECT t.created_by_user_id::text, t.used_by_worker_id::text
        FROM worker_enrollment_tokens t
        WHERE t.workspace_id = :ws AND t.created_by_user_id IS NOT NULL
          AND t.used_by_worker_id IS NOT NULL
        UNION
        SELECT m.actor, c.payload->>'worker_id'
        FROM admin_actions c
        JOIN admin_actions m
          ON m.workspace_id = c.workspace_id
         AND m.action = 'mint_enrollment_token'
         AND m.target_id = c.target_id
        WHERE c.workspace_id = :ws AND c.action = 'consume_enrollment_token'
          AND m.actor IS NOT NULL AND c.payload->>'worker_id' IS NOT NULL
    )
    SELECT e.user_id, usr.display_name, w.id::text AS worker_id, w.name, w.hostname, w.status
    FROM enrolled e
    JOIN workers w ON w.id::text = e.worker_id
    LEFT JOIN users usr ON usr.id::text = e.user_id
    WHERE w.workspace_id = :ws AND w.deleted_at IS NULL
    ORDER BY usr.display_name NULLS LAST, e.user_id, w.hostname, w.id
    """
)


async def list_enrolled_workers(db: AsyncSession, workspace_id: str) -> list[EnrolledWorker]:
    """Live workers of the workspace with the user whose token enrolled each one.

    For the owner's review when a member leaves (issue #97): nothing is retired
    automatically, the owner retires each worker with the existing soft-delete.
    `display_name` is None if the user row no longer exists.
    """
    res = await db.execute(_SQL_ENROLLED_WORKERS, {"ws": workspace_id})
    return [EnrolledWorker(**row) for row in res.mappings()]
