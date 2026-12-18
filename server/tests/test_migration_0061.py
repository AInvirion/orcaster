"""Migration 0061: `task_executions (worker_id, assigned_at)` index.

The fairness-yield of `_SQL_POLL_CLAIM_OPEN_LOCK` compares two
`max(assigned_at)` values per worker. Without an index that starts with
`(worker_id, assigned_at)`, Postgres scans all executions of each worker on
every idle poll. Checks up (the index exists at head with both columns in order
and no WHERE), that its catalog shape lets the yield's `max()` read it
backward, down (it disappears when going
back to 0060 without touching `te_worker_idx`) and the ORM model mirror.
"""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID

SERVER_DIR = Path(__file__).resolve().parent.parent
_PREV = "0060_workers_secrets_refused_at"
_INDEX = "te_worker_assigned_idx"

# The same subselect as the fairness-yield (`orcaster_server/api/poll.py`).
_SQL_YIELD_MAX = "SELECT max(assigned_at) FROM task_executions WHERE worker_id = :w"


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


async def _indexdef(url: str, name: str) -> str | None:
    return await _scalar(url, "SELECT indexdef FROM pg_indexes WHERE indexname = :n", n=name)


@pytest.mark.asyncio
@pytest.mark.usefixtures("clean_db_for_downgrade")
async def test_migration_0061_up_and_down(migrated_db_url: str) -> None:
    postgres_url = migrated_db_url

    indexdef = await _indexdef(postgres_url, _INDEX)
    assert indexdef is not None, "the index must exist at head"
    normalized = indexdef.lower()
    assert "on public.task_executions" in normalized
    assert "(worker_id, assigned_at)" in normalized
    assert " where " not in normalized, f"not partial: the yield looks at all rows: {indexdef}"

    down = _alembic(["downgrade", _PREV], postgres_url)
    assert down.returncode == 0, down.stderr
    assert await _indexdef(postgres_url, _INDEX) is None
    assert await _indexdef(postgres_url, "te_worker_idx") is not None

    up = _alembic(["upgrade", "head"], postgres_url)
    assert up.returncode == 0, up.stderr
    assert await _indexdef(postgres_url, _INDEX) is not None


@pytest.mark.asyncio
@pytest.mark.usefixtures("clean_db_for_downgrade")
async def test_worker_assigned_idx_serves_the_yield_max(
    migrated_db_url: str, authed_admin_client: AsyncClient
) -> None:
    """The index can answer the yield's per-worker `max(assigned_at)` by itself.

    Checked from the catalog, not from `EXPLAIN`: with close costs the planner
    may pick another index (#61), so the plan text is not a stable signal. What
    makes a backward Index Only Scan possible is a valid, non-partial b-tree
    whose leading key columns are exactly `worker_id, assigned_at`, in that
    order. The query itself is also run against several workers to pin the value
    it must return.
    """
    url = migrated_db_url
    # The task comes from the app's own creation route, so this test does not
    # pin the columns `tasks` requires: a later NOT NULL column cannot break it
    # for a reason unrelated to the index.
    created = await authed_admin_client.post(
        "/admin/tasks", json={"target": "1", "payload": {"commands": ["echo hi"]}}
    )
    assert created.status_code == 200, created.text
    task_id = int(created.json()["task_id"])
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            meta = (
                (
                    await conn.execute(
                        text(
                            "SELECT am.amname, i.indisvalid, i.indpred IS NULL AS full_index, "
                            "  i.indnkeyatts, "
                            "  array(SELECT a.attname::text "
                            "        FROM unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) "
                            "        JOIN pg_attribute a "
                            "          ON a.attrelid = i.indrelid AND a.attnum = k.attnum "
                            "        ORDER BY k.ord) AS cols "
                            "FROM pg_index i "
                            "JOIN pg_class c ON c.oid = i.indexrelid "
                            "JOIN pg_am am ON am.oid = c.relam "
                            "WHERE c.relname = :n AND i.indrelid = 'task_executions'::regclass"
                        ),
                        {"n": _INDEX},
                    )
                )
                .mappings()
                .one()
            )
            assert meta["amname"] == "btree", meta
            assert meta["indisvalid"], meta
            assert meta["full_index"], meta
            assert meta["indnkeyatts"] == 2, meta
            assert list(meta["cols"]) == ["worker_id", "assigned_at"], meta

            workers = [
                (
                    await conn.execute(
                        text(
                            "INSERT INTO workers (workspace_id, api_key_hash, hostname, os, arch) "
                            "VALUES (:ws, :h, :h, 'linux', 'x86_64') RETURNING id"
                        ),
                        {"ws": DEFAULT_WORKSPACE_ID, "h": f"mig0061-{n}"},
                    )
                ).scalar_one()
                for n in range(2)
            ]
            # Worker 0: three executions out of order; worker 1: a later one
            # that must not leak into worker 0's max.
            for worker, attempt, assigned in (
                (workers[0], 1, datetime(2026, 1, 2, tzinfo=UTC)),
                (workers[0], 2, datetime(2026, 1, 5, tzinfo=UTC)),
                (workers[0], 3, datetime(2026, 1, 3, tzinfo=UTC)),
                (workers[1], 1, datetime(2026, 2, 1, tzinfo=UTC)),
            ):
                await conn.execute(
                    text(
                        "INSERT INTO task_executions "
                        "(task_id, worker_id, status, attempt_index, assigned_at) "
                        "VALUES (:t, :w, 'failed', :a, :at)"
                    ),
                    {"t": task_id, "w": worker, "a": attempt, "at": assigned},
                )
            got = [
                (await conn.execute(text(_SQL_YIELD_MAX), {"w": w})).scalar_one() for w in workers
            ]

            # Plan check with real statistics (#61 failed on an empty, unanalyzed
            # table where costs were close): many rows for worker 1, then
            # ANALYZE. The backward read of the index then wins by a wide margin,
            # and a query change that stops it from using the index (a cast or a
            # function on `assigned_at`) makes this fail.
            await conn.execute(
                text(
                    "INSERT INTO task_executions "
                    "(task_id, worker_id, status, attempt_index, assigned_at) "
                    "SELECT :t, :w, 'failed', g, "
                    "  timestamptz '2025-01-01 00:00:00+00' + g * interval '1 minute' "
                    "FROM generate_series(10, 5009) AS g"
                ),
                {"t": task_id, "w": workers[1]},
            )
            await conn.execute(text("ANALYZE task_executions"))
            await conn.execute(text("SET LOCAL enable_seqscan = off"))
            await conn.execute(text("SET LOCAL enable_bitmapscan = off"))
            plan = "\n".join(
                (
                    await conn.execute(
                        text("EXPLAIN (COSTS OFF) " + _SQL_YIELD_MAX), {"w": workers[1]}
                    )
                ).scalars()
            )
            await conn.rollback()
    finally:
        await engine.dispose()

    assert f"Backward using {_INDEX}" in plan, plan
    assert got == [
        datetime(2026, 1, 5, tzinfo=UTC),
        datetime(2026, 2, 1, tzinfo=UTC),
    ]


def test_model_declares_te_worker_assigned_idx() -> None:
    """Anti-drift: the ORM model is the documentary mirror of the DDL."""
    from orcaster_server.models import TaskExecution

    idx = {i.name: i for i in TaskExecution.__table__.indexes}
    assert _INDEX in idx
    assert [c.name for c in idx[_INDEX].columns] == ["worker_id", "assigned_at"]
