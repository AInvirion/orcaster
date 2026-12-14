"""Contract tests: public `/api/v1` API, task output (log).

`GET /api/v1/tasks/{id}/output` serves the stdout/stderr of an execution via PAT,
reusing the on-demand gzip builder of the dashboard download. Inherits the
multi-tenant isolation of PatContext: cross-tenant -> 404. Attempt selection:
latest execution by default (`COALESCE(started_at, assigned_at)`, assignment,
then UUID, all descending), `--attempt N` for a per-worker attempt index.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from tests.conftest import mint_pat_via_app


def _db_url() -> str:
    from orcaster_server.config import settings

    return settings.database_url


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _create_task(client: AsyncClient, token: str, **body) -> int:
    resp = await client.post("/api/v1/tasks", headers=_bearer(token), json=body or {"payload": {}})
    assert resp.status_code == 201, resp.text
    return resp.json()["task_id"]


async def _assert_task_execution_order(
    client: AsyncClient, token: str, task_id: int, *execution_ids: str
) -> None:
    resp = await client.get(f"/api/v1/tasks/{task_id}", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()["executions"]] == list(execution_ids)


async def _create_workspace(name: str, slug: str) -> str:
    from orcaster_server import db as app_db
    from orcaster_server.workspaces.service import create_workspace

    sm = app_db.get_sessionmaker()
    assert sm is not None
    async with sm() as s:
        ws_id = await create_workspace(s, name=name, slug=slug)
        await s.commit()
        return ws_id


async def _seed_worker(workspace_id: str) -> str:
    """Insert a minimal worker in the given workspace; returns its id."""
    engine = create_async_engine(_db_url())
    try:
        async with engine.begin() as conn:
            wid = (
                await conn.execute(
                    text(
                        "INSERT INTO workers (api_key_hash, hostname, os, arch, workspace_id) "
                        "VALUES (:h, 'host', 'linux', 'amd64', :ws) RETURNING id::text"
                    ),
                    {"h": uuid.uuid4().hex, "ws": workspace_id},
                )
            ).scalar_one()
            return str(wid)
    finally:
        await engine.dispose()


async def _seed_worker_default() -> str:
    from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID

    return await _seed_worker(DEFAULT_WORKSPACE_ID)


async def _seed_execution(
    task_id: int,
    worker_id: str,
    attempt: int,
    *,
    execution_id: str | None = None,
    assigned_at: datetime | None = None,
    started_at: datetime | None = None,
) -> str:
    """Insert an execution and return its UUID (to seed output_events)."""
    engine = create_async_engine(_db_url())
    try:
        async with engine.begin() as conn:
            execution_id = execution_id or str(uuid.uuid4())
            await conn.execute(
                text(
                    "INSERT INTO task_executions "
                    "(id, task_id, worker_id, status, attempt_index, assigned_at, started_at) "
                    "VALUES (:id, :t, :w, 'completed', :a, "
                    "COALESCE(CAST(:assigned_at AS timestamptz), now()), "
                    "CAST(:started_at AS timestamptz))"
                ),
                {
                    "id": execution_id,
                    "t": task_id,
                    "w": worker_id,
                    "a": attempt,
                    "assigned_at": assigned_at,
                    "started_at": started_at,
                },
            )
            return execution_id
    finally:
        await engine.dispose()


async def _insert_output_events(execution_id: str, events: list[tuple[int, str, str]]) -> None:
    engine = create_async_engine(_db_url())
    try:
        async with engine.begin() as conn:
            for seq, stream, txt in events:
                await conn.execute(
                    text(
                        "INSERT INTO output_events (execution_id, seq, ts, stream, text) "
                        "VALUES (CAST(:eid AS uuid), :seq, now(), :stream, :txt)"
                    ),
                    {"eid": execution_id, "seq": seq, "stream": stream, "txt": txt},
                )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_output_text_latest_attempt(app_client: AsyncClient) -> None:
    """Without --attempt it serves the latest execution as raw text."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w = await _seed_worker_default()
    e1 = await _seed_execution(
        task_id, w, attempt=1, assigned_at=datetime(2026, 6, 1, 0, 1, tzinfo=UTC)
    )
    e2 = await _seed_execution(
        task_id, w, attempt=2, assigned_at=datetime(2026, 6, 1, 0, 2, tzinfo=UTC)
    )
    await _insert_output_events(e1, [(1, "stdout", "old\n")])
    await _insert_output_events(e2, [(1, "stdout", "one\n"), (2, "stderr", "two\n")])

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-encoding"] == "gzip"
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text == "one\ntwo\n"  # httpx decompresses via Content-Encoding


@pytest.mark.asyncio
@pytest.mark.parametrize("first_worker_attempts", [1, 2])
async def test_output_latest_assignment_across_workers(
    app_client: AsyncClient, first_worker_attempts: int
) -> None:
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    first_worker = await _seed_worker_default()
    retry_worker = await _seed_worker_default()
    older_ids = []
    for attempt in range(1, first_worker_attempts + 1):
        older = await _seed_execution(
            task_id,
            first_worker,
            attempt,
            execution_id=f"ffffffff-ffff-4fff-bfff-fffffffffff{attempt}",
            assigned_at=datetime(2026, 6, 1, 0, attempt, tzinfo=UTC),
        )
        older_ids.append(older)
        await _insert_output_events(older, [(1, "stdout", f"older attempt {attempt}\n")])
    newer = await _seed_execution(
        task_id,
        retry_worker,
        1,
        execution_id="11111111-1111-4111-8111-111111111111",
        assigned_at=datetime(2026, 6, 1, 0, 3, tzinfo=UTC),
    )
    await _insert_output_events(newer, [(1, "stdout", "newer retry\n")])

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.text == "newer retry\n"
    await _assert_task_execution_order(app_client, token, task_id, newer, *reversed(older_ids))


@pytest.mark.asyncio
async def test_output_preassigned_rows_pick_the_latest_start(app_client: AsyncClient) -> None:
    """all-available pre-assigns rows with one shared assigned_at: the latest start wins.

    A row with the same start and an earlier assignment loses even with a larger UUID.
    """
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    shared = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    early = shared + timedelta(minutes=1)
    late = shared + timedelta(minutes=2)
    unstarted_id = "ffffffff-ffff-4fff-bfff-ffffffffffff"
    early_id = "eeeeeeee-eeee-4eee-beee-eeeeeeeeeeee"
    late_id = "11111111-1111-4111-8111-111111111111"
    tied_id = "dddddddd-dddd-4ddd-bddd-dddddddddddd"
    rows = [
        (unstarted_id, shared, None, "never started\n"),
        (early_id, shared, early, "early\n"),
        (late_id, shared, late, "late\n"),
        (tied_id, shared - timedelta(minutes=1), late, "tied start\n"),
    ]
    for execution_id, assigned_at, started_at, out in rows:
        worker = await _seed_worker_default()
        await _seed_execution(
            task_id,
            worker,
            1,
            execution_id=execution_id,
            assigned_at=assigned_at,
            started_at=started_at,
        )
        await _insert_output_events(execution_id, [(1, "stdout", out)])

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.text == "late\n"
    await _assert_task_execution_order(
        app_client, token, task_id, late_id, tied_id, early_id, unstarted_id
    )


@pytest.mark.asyncio
async def test_output_equal_timestamps_break_ties_by_largest_uuid(
    app_client: AsyncClient,
) -> None:
    """Unstarted pre-assigned rows with the same assigned_at resolve deterministically."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    shared = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    for execution_id, out in (
        ("22222222-2222-4222-8222-222222222222", "small\n"),
        ("dddddddd-dddd-4ddd-bddd-dddddddddddd", "large\n"),
        ("33333333-3333-4333-8333-333333333333", "middle\n"),
    ):
        worker = await _seed_worker_default()
        await _seed_execution(task_id, worker, 1, execution_id=execution_id, assigned_at=shared)
        await _insert_output_events(execution_id, [(1, "stdout", out)])

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.text == "large\n"
    await _assert_task_execution_order(
        app_client,
        token,
        task_id,
        "dddddddd-dddd-4ddd-bddd-dddddddddddd",
        "33333333-3333-4333-8333-333333333333",
        "22222222-2222-4222-8222-222222222222",
    )


@pytest.mark.asyncio
async def test_output_explicit_attempt(app_client: AsyncClient) -> None:
    """--attempt N serves exactly that attempt."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w = await _seed_worker_default()
    e1 = await _seed_execution(task_id, w, attempt=1)
    await _seed_execution(task_id, w, attempt=2)
    await _insert_output_events(e1, [(1, "stdout", "old\n")])

    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"attempt": 1}
    )
    assert resp.status_code == 200, resp.text
    assert resp.text == "old\n"


@pytest.mark.asyncio
async def test_output_attempt_with_multiple_workers_same_index(app_client: AsyncClient) -> None:
    """Workers sharing an attempt index: --attempt N serves the newest execution.

    The older execution has the larger UUID, so a UUID-only order picks the wrong row.
    """
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w1 = await _seed_worker_default()
    w2 = await _seed_worker_default()
    e1 = await _seed_execution(
        task_id,
        w1,
        attempt=1,
        execution_id="ffffffff-ffff-4fff-bfff-ffffffffffff",
        assigned_at=datetime(2026, 6, 1, tzinfo=UTC),
    )
    e2 = await _seed_execution(
        task_id,
        w2,
        attempt=1,
        execution_id="11111111-1111-4111-8111-111111111111",
        assigned_at=datetime(2026, 6, 2, tzinfo=UTC),
    )
    await _insert_output_events(e1, [(1, "stdout", "worker-one\n")])
    await _insert_output_events(e2, [(1, "stdout", "worker-two\n")])

    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"attempt": 1}
    )
    assert resp.status_code == 200, resp.text
    assert resp.text == "worker-two\n"
    default = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert default.text == resp.text
    await _assert_task_execution_order(app_client, token, task_id, e2, e1)


@pytest.mark.asyncio
async def test_output_attempt_with_multiple_workers_picks_latest_start(
    app_client: AsyncClient,
) -> None:
    """--attempt N with workers on the same index: the start time decides first.

    The execution assigned later started earlier, so it loses to the later start.
    """
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    day = datetime(2026, 6, 1, tzinfo=UTC)
    late_start = await _seed_execution(
        task_id,
        await _seed_worker_default(),
        attempt=1,
        execution_id="11111111-1111-4111-8111-111111111111",
        assigned_at=day,
        started_at=day + timedelta(hours=3),
    )
    late_assign = await _seed_execution(
        task_id,
        await _seed_worker_default(),
        attempt=1,
        execution_id="ffffffff-ffff-4fff-bfff-ffffffffffff",
        assigned_at=day + timedelta(hours=1),
        started_at=day + timedelta(hours=2),
    )
    await _insert_output_events(late_start, [(1, "stdout", "late start\n")])
    await _insert_output_events(late_assign, [(1, "stdout", "late assignment\n")])

    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"attempt": 1}
    )
    assert resp.status_code == 200, resp.text
    assert resp.text == "late start\n"
    await _assert_task_execution_order(app_client, token, task_id, late_start, late_assign)


@pytest.mark.asyncio
async def test_output_jsonl(app_client: AsyncClient) -> None:
    """format=jsonl: one JSON line per event with seq/ts/stream/text."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w = await _seed_worker_default()
    e = await _seed_execution(task_id, w, attempt=1)
    await _insert_output_events(e, [(1, "stdout", "one\n"), (2, "stderr", "two\n")])

    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"format": "jsonl"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/x-ndjson")
    events = [json.loads(line) for line in resp.text.splitlines()]
    assert [(ev["seq"], ev["stream"], ev["text"]) for ev in events] == [
        (1, "stdout", "one\n"),
        (2, "stderr", "two\n"),
    ]


@pytest.mark.asyncio
async def test_output_attempt_not_found(app_client: AsyncClient) -> None:
    """Nonexistent --attempt -> 404 with the uniform error model."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w = await _seed_worker_default()
    await _seed_execution(task_id, w, attempt=1)

    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"attempt": 99}
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"] == "not_found"


@pytest.mark.asyncio
async def test_output_task_not_found(app_client: AsyncClient) -> None:
    """Nonexistent task -> 404."""
    token, _ = await mint_pat_via_app()
    resp = await app_client.get("/api/v1/tasks/999999/output", headers=_bearer(token))
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"] == "not_found"


@pytest.mark.asyncio
async def test_output_cross_tenant_is_404(app_client: AsyncClient) -> None:
    """Task in another workspace -> 404 (indistinguishable from nonexistent)."""
    ws_b = await _create_workspace("WS_B", f"ws-b-{uuid.uuid4().hex[:8]}")
    token_b, _ = await mint_pat_via_app(workspace_id=ws_b, email=None, label="b")
    task_id = await _create_task(app_client, token_b)

    token_a, _ = await mint_pat_via_app()
    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token_a))
    assert resp.status_code == 404, resp.text


@pytest.mark.asyncio
async def test_output_empty_when_execution_has_no_events(app_client: AsyncClient) -> None:
    """Execution without events -> 200 with an empty body (not an error)."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    w = await _seed_worker_default()
    await _seed_execution(task_id, w, attempt=1)

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.text == ""


@pytest.mark.asyncio
async def test_output_empty_when_no_executions(app_client: AsyncClient) -> None:
    """Queued task with no executions yet -> empty 200."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)

    resp = await app_client.get(f"/api/v1/tasks/{task_id}/output", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.text == ""


@pytest.mark.asyncio
async def test_output_invalid_format_422(app_client: AsyncClient) -> None:
    """format outside the enum -> 422."""
    token, _ = await mint_pat_via_app()
    task_id = await _create_task(app_client, token)
    resp = await app_client.get(
        f"/api/v1/tasks/{task_id}/output", headers=_bearer(token), params={"format": "xml"}
    )
    assert resp.status_code == 422, resp.text
