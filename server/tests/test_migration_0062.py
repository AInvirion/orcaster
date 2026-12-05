"""Migration 0062: per-workspace member disable and the member-access audit actions.

Checks up (`workspace_members.disabled_at` exists, nullable, and the
`admin_actions` CHECKs accept the new actions and target kinds), down (the
column and the new CHECK values disappear when going back to 0061) and the
round trip back to head.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

SERVER_DIR = Path(__file__).resolve().parent.parent
_PREV = "0061_te_worker_assigned_idx"
_LITERAL_RE = re.compile(r"'([a-z_]+)'")

_NEW_ACTIONS = {
    "remove_member",
    "leave_workspace",
    "disable_member",
    "enable_member",
    "change_member_role",
    "disable_user",
    "enable_user",
}
_NEW_TARGET_KINDS = {"member", "user"}


def _alembic(args: list[str], url: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = url
    return subprocess.run(
        ["uv", "run", "alembic", *args],
        cwd=SERVER_DIR,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


async def _scalar(url: str, sql: str, **binds):
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return (await conn.execute(text(sql), binds)).scalar()
    finally:
        await engine.dispose()


async def _column_nullable(url: str) -> str | None:
    return await _scalar(
        url,
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'workspace_members' AND column_name = 'disabled_at'",
    )


async def _check_values(url: str, name: str) -> set[str]:
    definition = await _scalar(
        url,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = :n",
        n=name,
    )
    return set(_LITERAL_RE.findall(definition or ""))


@pytest.mark.asyncio
@pytest.mark.usefixtures("clean_db_for_downgrade")
async def test_migration_0062_up_and_down(migrated_db_url: str) -> None:
    url = migrated_db_url

    assert await _column_nullable(url) == "YES"
    assert _NEW_ACTIONS <= await _check_values(url, "admin_actions_action_check")
    assert _NEW_TARGET_KINDS <= await _check_values(url, "admin_actions_target_kind_check")

    down = _alembic(["downgrade", _PREV], url)
    assert down.returncode == 0, down.stderr
    assert await _column_nullable(url) is None
    actions = await _check_values(url, "admin_actions_action_check")
    assert not (_NEW_ACTIONS & actions)
    assert "deliver_task_secrets" in actions, "the previous values must survive the downgrade"
    kinds = await _check_values(url, "admin_actions_target_kind_check")
    assert not (_NEW_TARGET_KINDS & kinds)
    assert "task_secret" in kinds

    up = _alembic(["upgrade", "head"], url)
    assert up.returncode == 0, up.stderr
    assert await _column_nullable(url) == "YES"
