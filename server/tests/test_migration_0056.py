"""Migration 0056: `task_secrets` table + `admin_actions` CHECK.

Checks up (table, columns, FKs, UNIQUE, new actions and `target_kind`),
down (the table disappears and the CHECKs go back to the 0055 set), that audit
rows written before the upgrade survive it, that the downgrade refuses to run
while a new audit action exists, and the ORM model mirror.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import subprocess
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID

SERVER_DIR = Path(__file__).resolve().parent.parent
_PREV = "0055_workspaces_artifact_quota"
_LITERAL_RE = re.compile(r"'([a-z_]+)'")
_NEW_ACTIONS = {"set_task_secret", "delete_task_secret", "deliver_task_secrets"}
_REV = "0056_task_secrets"
_ROW_PREFIX = "mig0056-"
# A refused CHECK, as Postgres reports it: SQLSTATE 23514 or its server message.
# The driver's exception class name is not used, so a driver change or another
# error wrapper does not hide a correct refusal.
_CHECK_VIOLATION_MARKERS = ("23514", "is violated by some row")
# Never turned into a test failure by the cleanup below.
_INTERRUPTS = (KeyboardInterrupt, SystemExit, asyncio.CancelledError)

# The `admin_actions` CHECK sets in force at 0055, written out here instead of
# imported from the migration: a value missing from the migration's copy must
# make these tests fail, not silently shrink what they check.
_OLD_ACTIONS = (
    "delete_worker",
    "cancel_task",
    "delete_task",
    "bulk_cancel_task",
    "bulk_delete_task",
    "retry_task",
    "auto_retry_task",
    "fork_task",
    "mint_pat",
    "revoke_pat",
    "delete_pat",
    "mint_enrollment_token",
    "revoke_enrollment_token",
    "delete_enrollment_token",
    "clear_worker_cache",
    "bulk_retry_task",
    "consume_enrollment_token",
    "pause_worker",
    "resume_worker",
    "mint_share_token",
    "revoke_share_token",
)
_OLD_TARGET_KINDS = ("worker", "task", "pat", "enrollment_token", "share_token")


def test_old_sets_match_the_migration_that_built_them() -> None:
    """The fixed 0055 lists are the sets 0048 created (no later migration up to
    0055 touches these CHECKs). The downgrade test reads the CHECK that 0056's
    own `downgrade()` rebuilds, so without this anchor a value added to 0048 but
    not to 0056's copy would go unnoticed."""
    path = SERVER_DIR / "orcaster_server/migrations/versions/0048_admin_actions_pause_share.py"
    spec = importlib.util.spec_from_file_location("_mig0048", path)
    assert spec is not None and spec.loader is not None
    mig = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mig)
    assert len(set(_OLD_ACTIONS)) == len(_OLD_ACTIONS)
    assert len(set(_OLD_TARGET_KINDS)) == len(_OLD_TARGET_KINDS)
    assert _LITERAL_RE.findall(mig._ACTION_NEW) == list(_OLD_ACTIONS)
    assert _LITERAL_RE.findall(mig._TARGET_NEW) == list(_OLD_TARGET_KINDS)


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


async def _fetch(url: str, sql: str, params: dict | None = None) -> list[dict]:
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(text(sql), params or {})).mappings()]
    finally:
        await engine.dispose()


async def _columns(url: str) -> dict[str, dict]:
    rows = await _fetch(
        url,
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_name = 'task_secrets'",
    )
    return {r["column_name"]: r for r in rows}


async def _check_values(url: str, name: str) -> set[str]:
    rows = await _fetch(
        url,
        "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conname = :n AND conrelid = 'admin_actions'::regclass",
        {"n": name},
    )
    return set(_LITERAL_RE.findall(rows[0]["def"]))


@pytest.mark.asyncio
@pytest.mark.usefixtures("clean_db_for_downgrade")
async def test_migration_0056_up_and_down(migrated_db_url: str) -> None:
    url = migrated_db_url

    cols = await _columns(url)
    assert set(cols) == {
        "id",
        "workspace_id",
        "name",
        "ciphertext",
        "fingerprint",
        "created_at",
        "updated_at",
        "updated_by_user_id",
        # 0059: per-worker scope; this test's DB is at head.
        "worker_id",
    }
    assert cols["ciphertext"]["data_type"] == "bytea"
    assert cols["updated_by_user_id"]["is_nullable"] == "YES"
    for not_null in ("workspace_id", "name", "ciphertext", "fingerprint", "created_at"):
        assert cols[not_null]["is_nullable"] == "NO", not_null
    assert "gen_random_uuid" in (cols["id"]["column_default"] or "")

    fks = await _fetch(
        url,
        "SELECT pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = 'task_secrets'::regclass AND contype = 'f'",
    )
    defs = sorted(r["def"] for r in fks)
    assert any("workspaces(id) ON DELETE CASCADE" in d for d in defs), defs
    assert any("users(id) ON DELETE SET NULL" in d for d in defs), defs

    actions = await _check_values(url, "admin_actions_action_check")
    assert actions >= _NEW_ACTIONS
    # Previous values preserved (a badly copied DROP + recreate would remove them).
    assert {"pause_worker", "mint_share_token", "auto_retry_task"} <= actions
    kinds = await _check_values(url, "admin_actions_target_kind_check")
    # Superset: later migrations (0062) add their own kinds at head.
    assert kinds >= {"worker", "task", "pat", "enrollment_token", "share_token", "task_secret"}

    # UNIQUE (workspace_id, name).
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, slug) VALUES (:id, 'Default', 'default') "
                    "ON CONFLICT (id) DO NOTHING"
                ),
                {"id": DEFAULT_WORKSPACE_ID},
            )
            await conn.execute(text("DELETE FROM task_secrets"))
            await conn.execute(
                text(
                    "INSERT INTO task_secrets (workspace_id, name, ciphertext, fingerprint) "
                    "VALUES (:ws, 'API_TOKEN', '\\x00'::bytea, 'fp')"
                ),
                {"ws": DEFAULT_WORKSPACE_ID},
            )
        with pytest.raises(IntegrityError):
            async with engine.begin() as conn:
                await conn.execute(
                    text(
                        "INSERT INTO task_secrets (workspace_id, name, ciphertext, fingerprint) "
                        "VALUES (:ws, 'API_TOKEN', '\\x01'::bytea, 'fp2')"
                    ),
                    {"ws": DEFAULT_WORKSPACE_ID},
                )
        # The audit rows inherited from other tests were already emptied by
        # `clean_db_for_downgrade`.
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM task_secrets"))
    finally:
        await engine.dispose()

    down = _alembic(["downgrade", _PREV], url)
    assert down.returncode == 0, down.stderr
    assert await _columns(url) == {}
    actions_down = await _check_values(url, "admin_actions_action_check")
    assert actions_down.isdisjoint(_NEW_ACTIONS)
    assert "revoke_share_token" in actions_down
    kinds_down = await _check_values(url, "admin_actions_target_kind_check")
    assert "task_secret" not in kinds_down

    up = _alembic(["upgrade", "head"], url)
    assert up.returncode == 0, up.stderr
    assert "ciphertext" in await _columns(url)


async def _execute(url: str, sql: str, params: dict | list[dict] | None = None) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(sql), params or {})
    finally:
        await engine.dispose()


async def _revision(url: str) -> str:
    rows = await _fetch(url, "SELECT version_num FROM alembic_version")
    return rows[0]["version_num"]


async def _test_rows(url: str) -> list[tuple[str, str]]:
    rows = await _fetch(
        url,
        "SELECT action, target_kind FROM admin_actions WHERE target_id LIKE :p ORDER BY id",
        {"p": _ROW_PREFIX + "%"},
    )
    return [(r["action"], r["target_kind"]) for r in rows]


_INSERT_ROW = (
    "INSERT INTO admin_actions (workspace_id, action, target_kind, target_id) "
    "VALUES (:ws, :action, :kind, :tid)"
)


def _refused_by_check(output: str) -> bool:
    return any(marker in output for marker in _CHECK_VIOLATION_MARKERS)


async def _restore_head(url: str) -> list[str]:
    """Drop this test's audit rows and upgrade to head; return what failed."""
    problems = []
    try:
        await _execute(
            url, "DELETE FROM admin_actions WHERE target_id LIKE :p", {"p": _ROW_PREFIX + "%"}
        )
    except Exception as exc:
        problems.append(f"deleting the {_ROW_PREFIX}* audit rows failed: {exc!r}")
    try:
        up = _alembic(["upgrade", "head"], url)
    except Exception as exc:
        problems.append(f"running alembic upgrade head failed: {exc!r}")
    else:
        if up.returncode != 0:
            problems.append(f"alembic upgrade head failed:\n{up.stdout}\n{up.stderr}")
    return problems


@asynccontextmanager
async def _leaves_db_at_head(url: str) -> AsyncIterator[None]:
    """Leave no audit rows that would block another downgrade, and the DB at head.

    A failed cleanup is reported together with the body's own failure, if any,
    instead of replacing it. An interrupt or a cancellation still propagates as
    is, so the run stops as asked.
    """
    failure: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failure = exc
        raise
    finally:
        problems = await _restore_head(url)
        if problems and not isinstance(failure, _INTERRUPTS):
            report = "cleanup failed, the DB may be left below head:\n" + "\n".join(problems)
            if failure is not None:
                report = f"test failed: {failure!r}\n{report}"
            pytest.fail(report)


def test_check_refusal_is_matched_without_the_driver_class_name() -> None:
    server_message = (
        'check constraint "admin_actions_action_check" of relation "admin_actions" '
        "is violated by some row"
    )
    assert _refused_by_check(f"DBAPIError: {server_message}")
    assert _refused_by_check("ERROR: SQLSTATE 23514")
    assert not _refused_by_check("CheckViolationError: something else")


@pytest.mark.asyncio
async def test_cleanup_failure_reports_the_original_failure_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_op(*_args: object) -> None:
        return None

    monkeypatch.setitem(globals(), "_execute", _no_op)
    monkeypatch.setitem(
        globals(),
        "_alembic",
        lambda args, url: subprocess.CompletedProcess(args, 1, "", "UPGRADE-BROKE"),
    )
    with pytest.raises(pytest.fail.Exception) as both:
        async with _leaves_db_at_head("unused"):
            raise AssertionError("BODY-BROKE")
    assert "BODY-BROKE" in str(both.value)
    assert "UPGRADE-BROKE" in str(both.value)

    with pytest.raises(pytest.fail.Exception) as cleanup_only:
        async with _leaves_db_at_head("unused"):
            pass
    assert "UPGRADE-BROKE" in str(cleanup_only.value)


@pytest.mark.asyncio
async def test_cleanup_that_raises_still_reports_the_original_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_op(*_args: object) -> None:
        return None

    def _alembic_raises(args: list[str], url: str) -> subprocess.CompletedProcess:
        raise OSError("ALEMBIC-MISSING")

    monkeypatch.setitem(globals(), "_execute", _no_op)
    monkeypatch.setitem(globals(), "_alembic", _alembic_raises)
    with pytest.raises(pytest.fail.Exception) as both:
        async with _leaves_db_at_head("unused"):
            raise AssertionError("BODY-BROKE")
    assert "BODY-BROKE" in str(both.value)
    assert "ALEMBIC-MISSING" in str(both.value)


@pytest.mark.asyncio
async def test_cleanup_failure_does_not_hide_an_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_op(*_args: object) -> None:
        return None

    monkeypatch.setitem(globals(), "_execute", _no_op)
    monkeypatch.setitem(
        globals(),
        "_alembic",
        lambda args, url: subprocess.CompletedProcess(args, 1, "", "UPGRADE-BROKE"),
    )
    with pytest.raises(asyncio.CancelledError):
        async with _leaves_db_at_head("unused"):
            raise asyncio.CancelledError


@pytest.mark.asyncio
async def test_successful_cleanup_keeps_the_original_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _no_op(*_args: object) -> None:
        return None

    monkeypatch.setitem(globals(), "_execute", _no_op)
    monkeypatch.setitem(
        globals(),
        "_alembic",
        lambda args, url: subprocess.CompletedProcess(args, 0, "", ""),
    )
    with pytest.raises(AssertionError, match="BODY-BROKE"):
        async with _leaves_db_at_head("unused"):
            raise AssertionError("BODY-BROKE")


@pytest.mark.asyncio
@pytest.mark.usefixtures("clean_db_for_downgrade")
async def test_migration_0056_keeps_old_audit_rows_and_refuses_lossy_downgrade(
    migrated_db_url: str,
) -> None:
    """Rows audited before 0056 survive the CHECK swap; the downgrade refuses
    to drop `deliver_task_secrets` audit rows and leaves the DB untouched."""
    url = migrated_db_url
    async with _leaves_db_at_head(url):
        down = _alembic(["downgrade", _PREV], url)
        assert down.returncode == 0, down.stderr
        # The fixed lists above are the real 0055 sets, so every old value is covered.
        assert await _check_values(url, "admin_actions_action_check") == set(_OLD_ACTIONS)
        assert await _check_values(url, "admin_actions_target_kind_check") == set(_OLD_TARGET_KINDS)

        # One row per old action, cycling the old target kinds (21 >= 5: every
        # kind appears at least once).
        seeded = [
            (action, _OLD_TARGET_KINDS[i % len(_OLD_TARGET_KINDS)])
            for i, action in enumerate(_OLD_ACTIONS)
        ]
        await _execute(
            url,
            _INSERT_ROW,
            [
                {"ws": DEFAULT_WORKSPACE_ID, "action": a, "kind": k, "tid": f"{_ROW_PREFIX}{i}"}
                for i, (a, k) in enumerate(seeded)
            ],
        )

        up = _alembic(["upgrade", _REV], url)
        assert up.returncode == 0, up.stderr
        assert await _revision(url) == _REV
        assert await _test_rows(url) == seeded

        # A new action audited after the upgrade blocks the downgrade.
        await _execute(
            url,
            _INSERT_ROW,
            {
                "ws": DEFAULT_WORKSPACE_ID,
                "action": "deliver_task_secrets",
                "kind": "task",
                "tid": f"{_ROW_PREFIX}new",
            },
        )
        blocked = _alembic(["downgrade", _PREV], url)
        combined = blocked.stdout + blocked.stderr
        assert blocked.returncode != 0, f"downgrade should have been refused:\n{combined}"
        assert _refused_by_check(combined), combined
        assert "admin_actions_action_check" in combined, combined

        # env.py runs the chain in one transaction: nothing was rolled back halfway.
        assert await _revision(url) == _REV
        assert "ciphertext" in await _columns(url)
        assert await _check_values(url, "admin_actions_action_check") >= _NEW_ACTIONS
        assert "task_secret" in await _check_values(url, "admin_actions_target_kind_check")
        assert await _test_rows(url) == [*seeded, ("deliver_task_secrets", "task")]


def test_model_declares_task_secrets() -> None:
    """Anti-drift: the ORM model is the documentary mirror of the DDL."""
    from orcaster_server.task_secrets.models import TaskSecret

    cols = TaskSecret.__table__.columns
    assert set(cols.keys()) == {
        "id",
        "workspace_id",
        "name",
        "ciphertext",
        "fingerprint",
        "created_at",
        "updated_at",
        "updated_by_user_id",
        # 0059: per-worker scope; this test's DB is at head.
        "worker_id",
    }
    assert cols["updated_by_user_id"].nullable is True
    assert cols["workspace_id"].nullable is False
