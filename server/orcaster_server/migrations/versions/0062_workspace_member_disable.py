"""workspace_members.disabled_at and the member-access audit actions

Revision ID: 0062_workspace_member_disable
Revises: 0061_te_worker_assigned_idx
Create Date: 2026-12-05

`workspace_members.disabled_at` (nullable): an owner disables a member only in
their own workspace. The row, the role and the history stay; a disabled member
is treated as a non-member of that workspace (session routes, PATs and the
workspace switcher skip it). It is unrelated to `users.disabled_at`, which is
the instance-wide account lock that only the host CLI sets.

The same migration extends the two `admin_actions` CHECK constraints with the
actions `remove_member`, `leave_workspace`, `disable_member`, `enable_member`,
`change_member_role`, `disable_user`, `enable_user` and the `target_kind`
values `member` (a membership, `target_id` is the user id) and `user` (the
instance-wide lock). Same technique as 0048/0056: DROP + recreate the CHECK
with the union of values. The downgrade restores the previous CHECKs; if new
actions were already audited, the ADD CONSTRAINT fails with `check_violation`.
This is intentional and inherited from 0024: audit rows are not silently
discarded.

Adding a nullable column without a default is a catalog-only change, it does
not rewrite `workspace_members`. `SET LOCAL lock_timeout` bounds the wait for
the ACCESS EXCLUSIVE lock, as in 0061.

One statement per op.execute (asyncpg). No imports from `orcaster_server`.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0062_workspace_member_disable"
down_revision = "0061_te_worker_assigned_idx"
branch_labels = None
depends_on = None

# Current set of the `action` CHECK after 0056, copied verbatim from
# 0056_task_secrets.py (its _ACTION_NEW). Omitting any of them here would
# remove it from the CHECK.
_ACTION_OLD = (
    "'delete_worker','cancel_task','delete_task',"
    "'bulk_cancel_task','bulk_delete_task','retry_task',"
    "'auto_retry_task','fork_task',"
    "'mint_pat','revoke_pat','delete_pat',"
    "'mint_enrollment_token','revoke_enrollment_token','delete_enrollment_token',"
    "'clear_worker_cache','bulk_retry_task','consume_enrollment_token',"
    "'pause_worker','resume_worker','mint_share_token','revoke_share_token',"
    "'set_task_secret','delete_task_secret','deliver_task_secrets'"
)
_ACTION_NEW = _ACTION_OLD + (
    ",'remove_member','leave_workspace','disable_member','enable_member',"
    "'change_member_role','disable_user','enable_user'"
)

# Current set of the `target_kind` CHECK after 0056.
_TARGET_OLD = "'worker','task','pat','enrollment_token','share_token','task_secret'"
_TARGET_NEW = _TARGET_OLD + ",'member','user'"


def _replace_checks(action_values: str, target_values: str) -> None:
    op.execute(text("ALTER TABLE admin_actions DROP CONSTRAINT admin_actions_action_check;"))
    op.execute(
        text(
            "ALTER TABLE admin_actions ADD CONSTRAINT admin_actions_action_check "
            f"CHECK (action IN ({action_values}));"
        )
    )
    op.execute(text("ALTER TABLE admin_actions DROP CONSTRAINT admin_actions_target_kind_check;"))
    op.execute(
        text(
            "ALTER TABLE admin_actions ADD CONSTRAINT admin_actions_target_kind_check "
            f"CHECK (target_kind IN ({target_values}));"
        )
    )


def upgrade() -> None:
    op.execute(text("SET LOCAL lock_timeout = '5s';"))  # see docstring
    op.execute(text("ALTER TABLE workspace_members ADD COLUMN disabled_at timestamptz NULL;"))
    _replace_checks(_ACTION_NEW, _TARGET_NEW)


def downgrade() -> None:
    op.execute(text("SET LOCAL lock_timeout = '5s';"))  # see upgrade
    _replace_checks(_ACTION_OLD, _TARGET_OLD)
    op.execute(text("ALTER TABLE workspace_members DROP COLUMN IF EXISTS disabled_at;"))
