"""Access revalidation at the next batch or chunk of an open response."""

import hashlib

import pytest
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from orcaster_server import artifacts_store, output_log, stream_access
from orcaster_server.auth.config import hash_token
from orcaster_server.config import settings
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from tests.conftest import mint_pat_via_app
from tests.test_dashboard import _exec_sql, _insert_output_events, _row, _seed_completed_execution
from tests.test_dashboard_artifacts import _artifact_id, _insert_artifact, _write_bytes


async def _download_then_revoke(
    client, url, db_url, statement, params, monkeypatch, *, headers=None
):
    """Commit the revocation at the producer, before middleware can buffer another chunk."""
    revoked = False
    stream_response = StreamingResponse.stream_response

    async def stream_then_revoke(response, send):
        async def send_then_revoke(message):
            nonlocal revoked
            await send(message)
            if message["type"] == "http.response.body" and message["body"] and not revoked:
                await _exec_sql(db_url, statement, params)
                revoked = True

        await stream_response(response, send_then_revoke)

    monkeypatch.setattr(StreamingResponse, "stream_response", stream_then_revoke)
    response = await client.get(url, headers=headers)
    assert revoked
    assert response.status_code == 200
    return response


@pytest.mark.parametrize("route", ["session", "pat-task", "pat-execution"])
@pytest.mark.parametrize("revoke", ["credential", "membership"])
async def test_log_download_stops_after_revocation(
    authed_admin_client, migrated_db_url, monkeypatch, route, revoke
):
    monkeypatch.setattr(output_log, "_DOWNLOAD_BATCH_SIZE", 1)
    execution_id = await _seed_completed_execution(
        authed_admin_client, migrated_db_url, "download-revocation-worker"
    )
    await _insert_output_events(
        migrated_db_url,
        execution_id,
        [(1, "stdout", "first batch\n"), (2, "stdout", "second batch\n")],
    )

    headers = None
    if route == "session":
        token_hash = hash_token(authed_admin_client.cookies["session"])
        url = f"/admin/executions/{execution_id}/output/download"
        credential_revoke = "UPDATE sessions SET revoked_at = now() WHERE id = :hash"
        user = await _row(
            migrated_db_url, "SELECT user_id FROM sessions WHERE id = :hash", {"hash": token_hash}
        )
        user_id = user["user_id"]
    else:
        token, user_id = await mint_pat_via_app()
        token_hash = hash_token(token)
        headers = {"Authorization": f"Bearer {token}"}
        credential_revoke = (
            "UPDATE personal_access_tokens SET revoked_at = now() WHERE token_hash = :hash"
        )
        if route == "pat-task":
            row = await _row(
                migrated_db_url,
                "SELECT task_id FROM task_executions WHERE id = CAST(:id AS uuid)",
                {"id": execution_id},
            )
            url = f"/api/v1/tasks/{row['task_id']}/output"
        else:
            url = f"/api/v1/executions/{execution_id}/output?format=text"

    if revoke == "membership":
        statement = (
            "UPDATE workspace_members SET disabled_at = now() "
            "WHERE workspace_id = :workspace AND user_id = :user_id"
        )
        params = {"workspace": DEFAULT_WORKSPACE_ID, "user_id": user_id}
    else:
        statement, params = credential_revoke, {"hash": token_hash}

    response = await _download_then_revoke(
        authed_admin_client, url, migrated_db_url, statement, params, monkeypatch, headers=headers
    )

    assert response.content == b"first batch\n"


def _fail_access_check_after(monkeypatch, passing_checks, error):
    """Let the first checks reach the database, then fail like a broken pool."""
    real_get_sessionmaker = stream_access.get_sessionmaker
    calls = 0

    def broken_sessionmaker():
        raise error

    def get_sessionmaker():
        nonlocal calls
        calls += 1
        if calls <= passing_checks:
            return real_get_sessionmaker()
        return broken_sessionmaker

    monkeypatch.setattr(stream_access, "get_sessionmaker", get_sessionmaker)


@pytest.mark.parametrize(
    "error",
    [
        PoolTimeoutError("QueuePool limit reached"),
        OperationalError("SELECT 1", {}, ConnectionError("server closed the connection")),
        TimeoutError("connect timed out"),
    ],
    ids=["pool-timeout", "connection-lost", "timeout"],
)
async def test_log_download_fails_when_access_check_errors(
    authed_admin_client, migrated_db_url, monkeypatch, error
):
    """A database error is not a revocation: the transfer must fail, not end
    as a clean response that looks like a complete log."""
    monkeypatch.setattr(output_log, "_DOWNLOAD_BATCH_SIZE", 1)
    execution_id = await _seed_completed_execution(
        authed_admin_client, migrated_db_url, "download-check-error-worker"
    )
    await _insert_output_events(
        migrated_db_url,
        execution_id,
        [(1, "stdout", "first batch\n"), (2, "stdout", "second batch\n")],
    )
    _fail_access_check_after(monkeypatch, 1, error)

    with pytest.raises(type(error)):
        await authed_admin_client.get(f"/admin/executions/{execution_id}/output/download")


async def test_stream_access_check_requires_database_engine(monkeypatch):
    monkeypatch.setattr(stream_access, "get_sessionmaker", lambda: None)

    async def check_credential(db):
        return True

    check = stream_access._stream_access(DEFAULT_WORKSPACE_ID, check_credential)
    with pytest.raises(RuntimeError):
        await check()


@pytest.mark.parametrize("archive", [False, True], ids=["artifact", "zip"])
@pytest.mark.parametrize("revoke", ["credential", "membership"])
async def test_artifact_download_stops_after_revocation(
    authed_admin_client, migrated_db_url, monkeypatch, archive, revoke
):
    execution_id = await _seed_completed_execution(
        authed_admin_client, migrated_db_url, "artifact-revocation-worker"
    )
    first_chunk = b"A" * artifacts_store._WRITE_CHUNK
    second_chunk = b"second chunk"
    content = first_chunk + second_chunk
    rel_path = "artifact.bin"
    await _insert_artifact(
        migrated_db_url,
        execution_id,
        rel_path,
        hashlib.sha256(content).hexdigest(),
        "application/octet-stream",
        len(content),
    )
    await _write_bytes(str(settings.artifacts_root), execution_id, rel_path, content)
    if archive:
        url = f"/admin/executions/{execution_id}/artifacts.zip"
    else:
        artifact_id = await _artifact_id(migrated_db_url, execution_id, rel_path)
        url = f"/admin/executions/{execution_id}/artifacts/{artifact_id}/download"

    token_hash = hash_token(authed_admin_client.cookies["session"])
    if revoke == "membership":
        user = await _row(
            migrated_db_url, "SELECT user_id FROM sessions WHERE id = :hash", {"hash": token_hash}
        )
        statement = (
            "UPDATE workspace_members SET disabled_at = now() "
            "WHERE workspace_id = :workspace AND user_id = :user_id"
        )
        params = {"workspace": DEFAULT_WORKSPACE_ID, "user_id": user["user_id"]}
    else:
        statement = "UPDATE sessions SET revoked_at = now() WHERE id = :hash"
        params = {"hash": token_hash}

    response = await _download_then_revoke(
        authed_admin_client, url, migrated_db_url, statement, params, monkeypatch
    )

    assert first_chunk in response.content
    assert second_chunk not in response.content
