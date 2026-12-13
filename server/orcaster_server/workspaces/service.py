"""Service of the workspaces module: creation of workspaces/memberships and
resolution of a user's active workspace.

`resolve_active_workspace` implements the fallback policy: it honors the active
workspace stored in `user_active_workspace` only if the user is still an enabled
member; otherwise, it falls back to the first enabled membership by `created_at`.

A membership with `disabled_at` set (migration 0062) is a non-membership for
every query here except `list_members` (the owner still sees and manages it) and
`add_member` (a re-invite does not re-enable it).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from orcaster_server.auth.models import User
from orcaster_server.workspaces.models import UserActiveWorkspace, Workspace, WorkspaceMember

logger = logging.getLogger(__name__)

# Enabled membership: a disabled one is treated as a non-membership.
_ENABLED = WorkspaceMember.disabled_at.is_(None)


@dataclass(frozen=True)
class MemberRow:
    user_id: str
    display_name: str
    role: str
    created_at: datetime
    disabled_at: datetime | None


async def create_workspace(
    db: AsyncSession,
    *,
    name: str,
    slug: str,
    created_by_user_id: str | None = None,
) -> str:
    """Creates a workspace and returns its id."""
    res = await db.execute(
        insert(Workspace)
        .values(name=name, slug=slug, created_by_user_id=created_by_user_id)
        .returning(Workspace.id)
    )
    return str(res.scalar_one())


async def add_member(
    db: AsyncSession,
    *,
    workspace_id: str,
    user_id: str,
    role: str,
) -> bool:
    """Adds a member to the workspace. Idempotent on the composite PK.

    Returns `True` if it inserted the membership and `False` if the user was
    already a member (the invitations seam uses it to log the case).

    **It does not promote roles**: a second invitation with a role different from
    the existing one does NOT update the membership (`on_conflict_do_nothing`
    preserves the original role). To make that silent case visible, a `warning` is
    emitted when the requested role differs from the one already recorded.
    Explicit promotion is `workspaces.members.change_member_role`, not a side
    effect of re-inviting. For the same reason a re-invite does not re-enable a
    disabled membership: the row is left as is and this returns `False`.
    """
    existing = await db.execute(
        select(WorkspaceMember.role).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user_id,
        )
    )
    existing_role = existing.scalar_one_or_none()
    if existing_role is not None and existing_role != role:
        logger.warning(
            "add_member: user %s is already '%s' in workspace %s; the requested role "
            "'%s' is ignored (promotion via re-invitation is not allowed)",
            user_id,
            existing_role,
            workspace_id,
            role,
        )
    res = await db.execute(
        pg_insert(WorkspaceMember)
        .values(workspace_id=workspace_id, user_id=user_id, role=role)
        .on_conflict_do_nothing(index_elements=["workspace_id", "user_id"])
        .returning(WorkspaceMember.user_id)
    )
    # With ON CONFLICT DO NOTHING, RETURNING only returns a row if there was an INSERT.
    return res.scalar_one_or_none() is not None


async def list_memberships(db: AsyncSession, user_id: str) -> list[WorkspaceMember]:
    """Enabled memberships of the user, ordered by `created_at` (stable order used
    as the fallback in `resolve_active_workspace`)."""
    res = await db.execute(
        select(WorkspaceMember)
        .where(WorkspaceMember.user_id == user_id, _ENABLED)
        .order_by(WorkspaceMember.created_at, WorkspaceMember.workspace_id)
    )
    return list(res.scalars().all())


async def list_membership_workspaces(db: AsyncSession, user_id: str) -> list[tuple[str, str, str]]:
    """Workspaces the user belongs to, with their name, for the switcher.

    Returns `(workspace_id, name, role)` for each enabled membership, ordered by
    `workspace_members.created_at` (same stable order as `list_memberships`, used
    as the fallback in `resolve_active_workspace`). It JOINs `workspaces` to fetch
    the readable name that the UI shows in the dropdown.
    """
    res = await db.execute(
        select(WorkspaceMember.workspace_id, Workspace.name, WorkspaceMember.role)
        .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
        .where(WorkspaceMember.user_id == user_id, _ENABLED)
        .order_by(WorkspaceMember.created_at, WorkspaceMember.workspace_id)
    )
    return [(str(r[0]), str(r[1]), str(r[2])) for r in res.all()]


def parse_workspace_id(workspace_id: str, *, canonical: bool = False) -> str | None:
    """Canonical (lowercase `8-4-4-4-12`) form of a workspace id, or None if unusable.

    This is the single parsing rule for workspace ids that come from outside
    (invitation payloads, admin context). By default it is permissive:
    `uuid.UUID` also parses `urn:uuid:...`, `{...}` and the form without
    hyphens, and all of them point to the same workspace. With `canonical=True`
    only the `8-4-4-4-12` form (upper or lower case) is accepted. Queries always
    use the returned value, never the original string: asyncpg rejects some of
    the alias forms with an exception. A value that is not a str is a caller
    bug and raises (as before): a privacy check must not fail open on it.
    """
    try:
        parsed = str(uuid.UUID(workspace_id))
    except ValueError:
        return None
    if canonical and parsed != workspace_id.lower():
        return None
    return parsed


@dataclass(frozen=True)
class WorkspaceState:
    """Name and disabled state of a workspace, read in one statement."""

    name: str
    disabled: bool


async def get_workspace_state(
    db: AsyncSession, workspace_id: str, *, lock: bool = False
) -> WorkspaceState | None:
    """Name and disabled state of the workspace from the same row read (issue #49).

    None if the workspace does not exist or the id is not a UUID. It accepts the
    alias forms of the id (see `parse_workspace_id`): a privacy check must treat
    an alias of a disabled workspace as that workspace. Callers that show the
    name decide themselves whether they require the canonical form.

    `lock=True` reads the row `FOR SHARE`, held until the caller commits or rolls
    back: an UPDATE of the row (e.g. setting `disabled_at`) waits for that
    transaction.
    """
    parsed = parse_workspace_id(workspace_id)
    if parsed is None:
        return None
    stmt = select(Workspace.name, Workspace.disabled_at).where(Workspace.id == parsed)
    if lock:
        stmt = stmt.with_for_update(read=True)
    row = (await db.execute(stmt)).one_or_none()
    if row is None:
        return None
    return WorkspaceState(name=row.name, disabled=row.disabled_at is not None)


async def get_workspace_name(db: AsyncSession, workspace_id: str) -> str | None:
    """Name of the workspace, or None if it does not exist or the id is not a canonical UUID.

    Only the `8-4-4-4-12` form is accepted (upper or lower case), see
    `parse_workspace_id`.
    """
    parsed = parse_workspace_id(workspace_id, canonical=True)
    if parsed is None:
        return None
    res = await db.execute(select(Workspace.name).where(Workspace.id == parsed))
    return res.scalar_one_or_none()


async def is_workspace_disabled(db: AsyncSession, workspace_id: str, *, lock: bool = False) -> bool:
    """True if the workspace exists and is disabled; False if it does not exist or
    the id is not a UUID.

    `lock=True` reads the row `FOR SHARE` (see `get_workspace_state`), so an
    invitation acceptance either sees a concurrent disable or commits before it.
    The read-only accept page does not lock.

    Unlike `get_workspace_name`, it does NOT require the canonical form: `{...}`,
    `urn:uuid:...` and the form without hyphens point to the same workspace and
    count as it. It is a privacy check, so being permissive is the safe direction.
    """
    state = await get_workspace_state(db, workspace_id, lock=lock)
    return state is not None and state.disabled


async def is_enabled_owner(db: AsyncSession, *, workspace_id: str, user_id: str) -> bool:
    """True if the user is an enabled owner of the workspace with an enabled account.

    Enabled owner: `role = 'owner'`, membership not disabled, and
    `users.disabled_at` NULL (the instance-wide lock). Like
    `is_workspace_disabled`, it accepts UUID aliases of the workspace id; an id
    that is not a UUID is False.
    """
    parsed = parse_workspace_id(workspace_id)
    if parsed is None:
        return False
    res = await db.execute(
        select(WorkspaceMember.user_id)
        .join(User, User.id == WorkspaceMember.user_id)
        .where(
            WorkspaceMember.workspace_id == parsed,
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.role == "owner",
            WorkspaceMember.disabled_at.is_(None),
            User.disabled_at.is_(None),
        )
    )
    return res.scalar_one_or_none() is not None


async def rename_workspace(db: AsyncSession, *, workspace_id: str, name: str) -> None:
    """Renames a workspace. It does not commit (the caller decides).

    The caller validates that `name` is not empty before calling; here we trust the
    contract. The scope (that `workspace_id` is the user's active one) is
    guaranteed by the handler via `ctx.workspace_id`.
    """
    await db.execute(update(Workspace).where(Workspace.id == workspace_id).values(name=name))


async def list_members(db: AsyncSession, workspace_id: str) -> list[MemberRow]:
    """Members of the workspace, disabled ones included, for the members section.

    JOINs `workspace_members` -> `users` to fetch the `display_name`. Ordered by
    role (owner first) and then by `created_at` for a stable listing.
    """
    res = await db.execute(
        select(
            WorkspaceMember.user_id,
            User.display_name,
            WorkspaceMember.role,
            WorkspaceMember.created_at,
            WorkspaceMember.disabled_at,
        )
        .join(User, User.id == WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
        .order_by(WorkspaceMember.role, WorkspaceMember.created_at)
    )
    return [
        MemberRow(
            user_id=str(r.user_id),
            display_name=str(r.display_name),
            role=str(r.role),
            created_at=r.created_at,
            disabled_at=r.disabled_at,
        )
        for r in res.all()
    ]


async def set_active_workspace(db: AsyncSession, *, user_id: str, workspace_id: str) -> bool:
    """Sets the user's active workspace via UPSERT into `user_active_workspace`.

    It first validates that the user is an enabled member of `workspace_id`; if not, it
    returns `False` WITHOUT writing (the caller responds 404 so as not to disclose
    the existence of the workspace). If the user is a member, it UPSERTs on the PK
    `user_id` (`ON CONFLICT DO UPDATE`) and returns `True`. It does not commit:
    the caller decides.
    """
    member = await db.execute(
        select(WorkspaceMember.role).where(
            WorkspaceMember.user_id == user_id,
            WorkspaceMember.workspace_id == workspace_id,
            _ENABLED,
        )
    )
    if member.scalar_one_or_none() is None:
        return False

    stmt = pg_insert(UserActiveWorkspace).values(
        user_id=user_id, workspace_id=workspace_id, updated_at=func.now()
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id"],
        set_={"workspace_id": workspace_id, "updated_at": func.now()},
    )
    await db.execute(stmt)
    return True


async def resolve_active_workspace(db: AsyncSession, user_id: str) -> tuple[str, str] | None:
    """Resolves `(workspace_id, role)` for the user.

    1. If there is a row in `user_active_workspace` and the user is still an
       enabled member of that workspace, it returns `(workspace_id, role)` with
       the membership's role.
    2. Otherwise, it falls back to the first enabled membership by `created_at`.
    3. With no enabled memberships, it returns `None`.
    """
    active = await db.execute(
        select(UserActiveWorkspace.workspace_id).where(UserActiveWorkspace.user_id == user_id)
    )
    active_ws_id = active.scalar_one_or_none()

    if active_ws_id is not None:
        res = await db.execute(
            select(WorkspaceMember.role).where(
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.workspace_id == active_ws_id,
                _ENABLED,
            )
        )
        role = res.scalar_one_or_none()
        if role is not None:
            return (active_ws_id, role)

    memberships = await list_memberships(db, user_id)
    if not memberships:
        return None
    first = memberships[0]
    return (first.workspace_id, first.role)
