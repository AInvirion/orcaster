"""Instance-wide account lock: disable or enable a user (host only).

Usage:
    orcaster-user disable [--force] <email|id>
    orcaster-user enable <email|id>

`disable` sets `users.disabled_at`. The existing checks then block the user in
every workspace: `resolve_session` (cookie sessions), the passkey login and
`resolve_pat` (every PAT). `disable` also revokes, in every workspace, the
user's live worker enrollment tokens and the pending invitations they issued
(issue #97), so neither can admit a worker or a person after the lock. `enable`
clears the lock: sessions, passkeys and PATs work again, while the revoked
enrollment tokens and invitations stay revoked (revoked is terminal). There is no UI for this on
purpose: a workspace owner controls only `workspace_members.disabled_at` of
their own workspace, never the account.

Last owner: `disable` is refused (non-zero exit, nothing changed) when it would
leave a workspace with no enabled owner, that is no other owner whose
membership and account are both enabled. The refusal names each such workspace
(id and name). `--force` disables the account anyway; those workspaces stay
without a usable owner until the host runs `enable` again. The check runs after
the account update, in the same transaction: the update holds the user's
`users` row, and the count takes `FOR SHARE` on the other owners' `users` rows
(the same count that the workspace member actions take under their workspace
lock). A concurrent demote, disable, remove or leave of another owner either
commits first and is counted here, or waits for this commit and then counts
this account as disabled. Two concurrent CLI disables of the last two owners
wait on each other's row; PostgreSQL aborts one of them as a deadlock, and the
other one is refused or proceeds on the committed state.

The user is looked up by id (a canonical UUID) or by email (case-insensitive;
two accounts with the same email are refused as ambiguous, use the id).

Audit: one `admin_actions` row (`disable_user` / `enable_user`, target kind
`user`, actor `host-cli`) in each workspace where the user is a member, so
every owner sees it in /admin/actions. A `disable_user` row carries in its
payload how many enrollment tokens and invitations of that workspace it
revoked, and whether `--force` was used (`force`). Without memberships there
is no workspace to scope the row to (`admin_actions.workspace_id` is NOT NULL),
so only a structured log line is written. A call that changes nothing (already
disabled or enabled) is not audited.

The server reads `users.disabled_at` on every request: the change takes effect
without a restart.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import uuid
from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from orcaster_server.audit import record_admin_action
from orcaster_server.auth.models import User
from orcaster_server.config import settings
from orcaster_server.workspaces.members import (
    count_enabled_owners,
    revoke_enrollment_tokens,
    revoke_invitations,
)
from orcaster_server.workspaces.models import Workspace, WorkspaceMember

logger = logging.getLogger(__name__)

CLI_ACTOR = "host-cli"


class UserLookupError(Exception):
    """The `<email|id>` reference does not name exactly one user."""


@dataclass(frozen=True)
class OrphanedWorkspace:
    """A workspace that the disable would leave without an enabled owner."""

    workspace_id: str
    name: str


class LastOwnerError(Exception):
    """The disable would leave these workspaces without an enabled owner."""

    def __init__(self, workspaces: list[OrphanedWorkspace]) -> None:
        super().__init__(
            "disabling this account would leave "
            f"{len(workspaces)} workspace(s) without an enabled owner"
        )
        self.workspaces = workspaces


@dataclass(frozen=True)
class UserLockResult:
    user_id: str
    display_name: str
    changed: bool
    workspace_ids: list[str] = field(default_factory=list)
    revoked_enrollment_tokens: int = 0
    revoked_invitations: int = 0
    orphaned_workspaces: list[OrphanedWorkspace] = field(default_factory=list)


def _canonical_uuid(ref: str) -> str | None:
    try:
        parsed = uuid.UUID(ref)
    except ValueError:
        return None
    return str(parsed) if str(parsed) == ref.lower() else None


async def find_user(db: AsyncSession, ref: str) -> User:
    """User by canonical id or by case-insensitive email."""
    user_id = _canonical_uuid(ref.strip())
    if user_id is not None:
        query = select(User).where(User.id == user_id)
    else:
        query = select(User).where(func.lower(User.email) == ref.strip().lower())
    users = list((await db.execute(query)).scalars().all())
    if not users:
        raise UserLookupError(f"user {ref!r} not found")
    if len(users) > 1:
        raise UserLookupError(
            f"email {ref!r} is ambiguous ({len(users)} accounts); use the user id"
        )
    return users[0]


async def _orphaned_workspaces(db: AsyncSession, user_id: str) -> list[OrphanedWorkspace]:
    """Workspaces where the user is an enabled owner and no other enabled owner is left.

    Call it after the account update in the same transaction: the user no longer
    counts, and `count_enabled_owners` locks the other owners' `users` rows.
    """
    owned = (
        await db.execute(
            select(Workspace.id, Workspace.name)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(
                WorkspaceMember.user_id == user_id,
                WorkspaceMember.role == "owner",
                WorkspaceMember.disabled_at.is_(None),
            )
            .order_by(Workspace.id)
        )
    ).all()
    return [
        OrphanedWorkspace(workspace_id=str(wid), name=name)
        for wid, name in owned
        if await count_enabled_owners(db, str(wid)) == 0
    ]


async def set_user_lock(
    db: AsyncSession, ref: str, *, disabled: bool, force: bool = False
) -> UserLockResult:
    """Disables or enables the account and audits it. It does not commit.

    A disable that would leave a workspace without an enabled owner raises
    `LastOwnerError` unless `force`; the caller must roll back, the account
    update is already in the transaction.
    """
    user = await find_user(db, ref)
    is_disabled = user.disabled_at is not None
    if is_disabled == disabled:
        return UserLockResult(user_id=user.id, display_name=user.display_name, changed=False)

    await db.execute(
        update(User).where(User.id == user.id).values(disabled_at=func.now() if disabled else None)
    )
    action = "disable_user" if disabled else "enable_user"
    orphaned: list[OrphanedWorkspace] = []
    if disabled:
        orphaned = await _orphaned_workspaces(db, user.id)
        if orphaned and not force:
            raise LastOwnerError(orphaned)
    tokens: Counter[str] = Counter()
    invitations: Counter[str] = Counter()
    if disabled:
        tokens.update(await revoke_enrollment_tokens(db, user_id=user.id))
        invitations.update(await revoke_invitations(db, user_id=user.id))
    workspace_ids = [
        str(w)
        for w in (
            await db.execute(
                select(WorkspaceMember.workspace_id)
                .where(WorkspaceMember.user_id == user.id)
                .order_by(WorkspaceMember.workspace_id)
            )
        ).scalars()
    ]
    for workspace_id in workspace_ids:
        await record_admin_action(
            db,
            workspace_id=workspace_id,
            action=action,
            target_kind="user",
            target_id=user.id,
            actor=CLI_ACTOR,
            payload=(
                {
                    "revoked_enrollment_tokens": tokens[workspace_id],
                    "revoked_invitations": invitations[workspace_id],
                    "force": force,
                }
                if disabled
                else None
            ),
        )
    if not workspace_ids:
        logger.info(
            "%s: user %s has no workspace membership; no audit row written",
            action,
            user.id,
            extra={"action": action, "user_id": user.id, "actor": CLI_ACTOR},
        )
    return UserLockResult(
        user_id=user.id,
        display_name=user.display_name,
        changed=True,
        workspace_ids=workspace_ids,
        revoked_enrollment_tokens=sum(tokens.values()),
        revoked_invitations=sum(invitations.values()),
        orphaned_workspaces=orphaned,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="orcaster-user",
        description=(
            "Instance-wide account lock (host only). A disabled user cannot sign in "
            "and their sessions and personal access tokens stop working in every workspace."
        ),
    )
    parser.add_argument("command", choices=("disable", "enable"))
    parser.add_argument("user", help="user email or user id")
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "disable even if a workspace is left without an enabled owner "
            "(only meaningful with disable)"
        ),
    )
    args = parser.parse_args(argv)
    if args.force and args.command != "disable":
        parser.error("--force applies only to disable")
    return args


async def amain(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    if not settings.database_url:
        raise SystemExit(
            "DATABASE_URL is not set (environment variable or .env in the working directory)"
        )
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    engine = create_async_engine(settings.database_url)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            try:
                result = await set_user_lock(
                    db, args.user, disabled=args.command == "disable", force=args.force
                )
            except UserLookupError as exc:
                raise SystemExit(str(exc)) from exc
            except LastOwnerError as exc:
                raise SystemExit(_last_owner_message(exc)) from exc
            await db.commit()
    finally:
        await engine.dispose()

    state = "disabled" if args.command == "disable" else "enabled"
    if not result.changed:
        print(f"{result.display_name} ({result.user_id}) is already {state}; nothing changed")
        return
    print(f"{result.display_name} ({result.user_id}) {state}")
    if args.command == "disable":
        print(
            f"revoked {result.revoked_enrollment_tokens} enrollment token(s) and "
            f"{result.revoked_invitations} invitation(s)"
        )
    for ws in result.orphaned_workspaces:
        print(f"warning: workspace {ws.workspace_id} ({ws.name}) has no enabled owner now")
    if result.workspace_ids:
        print(f"audited in {len(result.workspace_ids)} workspace(s)")


def _last_owner_message(exc: LastOwnerError) -> str:
    lines = [f"refused: {exc}; nothing changed. Affected workspaces:"]
    lines += [f"  {ws.workspace_id} ({ws.name})" for ws in exc.workspaces]
    lines.append(
        "Promote or enable another owner in each workspace first, or re-run with "
        "--force to disable the account anyway."
    )
    return "\n".join(lines)


def main() -> None:
    """Console entry point."""
    asyncio.run(amain())


if __name__ == "__main__":
    main()
