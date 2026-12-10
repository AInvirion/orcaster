"""Record who created each workspace share link.

Revision ID: 0063_share_token_creator
Revises: 0062_workspace_member_disable
Create Date: 2026-12-05

Backfill from the earliest matching mint audit row when the account still
exists. Links without a recorded creator retain NULL and remain usable.
"""

from __future__ import annotations

from alembic import op
from sqlalchemy import text

revision = "0063_share_token_creator"
down_revision = "0062_workspace_member_disable"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("SET LOCAL lock_timeout = '5s';"))
    op.execute(
        text(
            "ALTER TABLE workspace_share_token ADD COLUMN created_by_user_id uuid "
            "REFERENCES users(id) ON DELETE SET NULL;"
        )
    )
    op.execute(
        text(
            """
            UPDATE workspace_share_token t
               SET created_by_user_id = u.id
              FROM (
                  SELECT DISTINCT ON (workspace_id, target_id) workspace_id, target_id, actor
                    FROM admin_actions
                   WHERE action = 'mint_share_token' AND target_kind = 'share_token'
                   ORDER BY workspace_id, target_id, id
              ) a
              JOIN users u ON u.id::text = a.actor
             WHERE t.workspace_id = a.workspace_id AND t.id::text = a.target_id;
            """
        )
    )


def downgrade() -> None:
    op.execute(text("SET LOCAL lock_timeout = '5s';"))
    op.execute(text("ALTER TABLE workspace_share_token DROP COLUMN created_by_user_id;"))
