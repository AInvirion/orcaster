"""Workers enrolled by each user of a workspace (issue #97, audit gap 2).

`list_enrolled_workers` returns the live (not soft-deleted) workers of the
workspace whose enrollment token was minted by a user, so the owner can review
and retire the workers a departing member enrolled. Sources: token uses joined
to tokens by `created_by_user_id`, the legacy single-use `used_by_worker_id`,
and the mint and consumption audit rows when the token row was deleted.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

from orcaster_server.audit import record_admin_action
from orcaster_server.models import Worker
from orcaster_server.workspaces.enrollment import (
    consume_enrollment_token,
    mint_enrollment_token,
    mint_enrollment_token_returning_id,
)
from orcaster_server.workspaces.members import list_enrolled_workers
from orcaster_server.workspaces.service import add_member, create_workspace


async def _member(db, ws: str, name: str) -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
    )
    uid = str(row.scalar_one())
    await add_member(db, workspace_id=ws, user_id=uid, role="member")
    return uid


async def _worker(db, ws: str, hostname: str) -> str:
    worker = Worker(workspace_id=ws, api_key_hash=hostname, hostname=hostname, os="linux", arch="x")
    db.add(worker)
    await db.flush()
    return str(worker.id)


async def _enroll(db, ws: str, uid: str, hostname: str) -> str:
    token = await mint_enrollment_token(db, workspace_id=ws, created_by_user_id=uid, max_uses=5)
    wid = await _worker(db, ws, hostname)
    await consume_enrollment_token(db, token, worker_id=wid)
    return wid


@pytest.fixture
async def ws(db_session) -> str:
    wid = await create_workspace(db_session, name="Acme", slug="acme")
    await db_session.commit()
    return wid


async def test_lists_live_workers_by_enrolling_user(db_session, ws):
    ada = await _member(db_session, ws, "Ada")
    bob = await _member(db_session, ws, "Bob")
    w1 = await _enroll(db_session, ws, ada, "host-1")
    w2 = await _enroll(db_session, ws, ada, "host-2")
    w3 = await _enroll(db_session, ws, bob, "host-3")
    retired = await _enroll(db_session, ws, ada, "host-retired")
    await db_session.execute(
        text("UPDATE workers SET deleted_at = now() WHERE id = :w"), {"w": retired}
    )
    await db_session.commit()

    rows = await list_enrolled_workers(db_session, ws)

    by_user = {}
    for r in rows:
        by_user.setdefault(r.user_id, set()).add(r.worker_id)
    assert by_user == {ada: {w1, w2}, bob: {w3}}
    ada_row = next(r for r in rows if r.worker_id == w1)
    assert ada_row.display_name == "Ada"
    assert ada_row.hostname == "host-1"
    assert ada_row.status == "online"


async def test_other_workspaces_are_not_listed(db_session, ws):
    other = await create_workspace(db_session, name="Other", slug="other")
    ada = await _member(db_session, other, "Ada")
    await _enroll(db_session, other, ada, "elsewhere")
    await db_session.commit()

    assert await list_enrolled_workers(db_session, ws) == []


async def test_legacy_single_use_token_counts(db_session, ws):
    ada = await _member(db_session, ws, "Ada")
    _, token_id = await mint_enrollment_token_returning_id(
        db_session, workspace_id=ws, created_by_user_id=ada
    )
    wid = await _worker(db_session, ws, "legacy")
    await db_session.execute(
        text(
            "UPDATE worker_enrollment_tokens SET use_count = 1, used_at = now(), "
            "used_by_worker_id = :w WHERE id = :t"
        ),
        {"w": wid, "t": token_id},
    )
    await db_session.commit()

    rows = await list_enrolled_workers(db_session, ws)

    assert [(r.user_id, r.worker_id) for r in rows] == [(ada, wid)]


async def test_deleted_token_is_resolved_through_the_audit(db_session, ws):
    ada = await _member(db_session, ws, "Ada")
    _, token_id = await mint_enrollment_token_returning_id(
        db_session, workspace_id=ws, created_by_user_id=ada
    )
    wid = await _worker(db_session, ws, "audited")
    for action, actor, payload in (
        ("mint_enrollment_token", ada, None),
        ("consume_enrollment_token", None, {"worker_id": wid, "label": None}),
    ):
        await record_admin_action(
            db_session,
            workspace_id=ws,
            action=action,
            target_kind="enrollment_token",
            target_id=token_id,
            actor=actor,
            payload=payload,
        )
    await db_session.execute(
        text("DELETE FROM worker_enrollment_tokens WHERE id = :t"), {"t": token_id}
    )
    await db_session.commit()

    rows = await list_enrolled_workers(db_session, ws)

    assert [(r.user_id, r.worker_id, r.display_name) for r in rows] == [(ada, wid, "Ada")]


async def test_a_worker_listed_once_per_user_across_sources(db_session, ws):
    ada = await _member(db_session, ws, "Ada")
    token, token_id = await mint_enrollment_token_returning_id(
        db_session, workspace_id=ws, created_by_user_id=ada
    )
    wid = await _worker(db_session, ws, "dup")
    await consume_enrollment_token(db_session, token, worker_id=wid)
    for action, actor, payload in (
        ("mint_enrollment_token", ada, None),
        ("consume_enrollment_token", None, {"worker_id": wid, "label": None}),
    ):
        await record_admin_action(
            db_session,
            workspace_id=ws,
            action=action,
            target_kind="enrollment_token",
            target_id=token_id,
            actor=actor,
            payload=payload,
        )
    await db_session.commit()

    rows = await list_enrolled_workers(db_session, ws)

    assert [(r.user_id, r.worker_id) for r in rows] == [(ada, wid)]
