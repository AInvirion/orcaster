"""Workers enrolled by members on the members page (issue #97, audit gap 2).

The owner sees, on each member row (enabled or disabled), the live workers that
member enrolled in this workspace, each with a Retire button that calls the
existing owner-only soft-delete (`DELETE /admin/workers/{id}`, `?force=true`
when the worker is not offline). A section "Workers enrolled by former members"
lists the live workers enrolled by users who are no longer members. The remove
and disable confirmations name the affected workers. Members see none of it.
"""

from __future__ import annotations

import html

from httpx import AsyncClient
from sqlalchemy import text

from orcaster_server.models import Worker
from orcaster_server.workspaces.enrollment import consume_enrollment_token, mint_enrollment_token
from tests.test_workspace_members_page import FORM, PAGE, WS, _client_for, _sm

FORMER = "Workers enrolled by former members"


async def _enroll(user_id: str, hostname: str, *, status: str = "offline") -> str:
    async with _sm()() as s:
        token = await mint_enrollment_token(s, workspace_id=WS, created_by_user_id=user_id)
        worker = Worker(
            workspace_id=WS,
            api_key_hash=hostname,
            hostname=hostname,
            os="linux",
            arch="x",
            status=status,
        )
        s.add(worker)
        await s.flush()
        await consume_enrollment_token(s, token, worker_id=worker.id)
        await s.commit()
        return str(worker.id)


async def test_owner_sees_workers_per_member_with_retire(
    authed_admin_client: AsyncClient,
) -> None:
    client, bob = await _client_for(name="Bob")
    await client.aclose()
    offline = await _enroll(bob, "bob-offline")
    online = await _enroll(bob, "bob-online", status="online")

    body = (await authed_admin_client.get(PAGE)).text

    assert "bob-offline" in body
    assert "bob-online" in body
    assert f'data-confirm-url="/admin/workers/{offline}"' in body
    assert f'data-confirm-url="/admin/workers/{online}?force=true"' in body
    assert 'data-confirm-action="delete"' in body
    assert FORMER not in body


async def test_disabled_member_row_still_lists_workers(authed_admin_client: AsyncClient) -> None:
    client, bob = await _client_for(name="Bob")
    await client.aclose()
    await _enroll(bob, "bob-host")
    resp = await authed_admin_client.post(f"/admin/workspaces/members/{bob}/disable", data=FORM)
    assert resp.status_code == 303

    body = (await authed_admin_client.get(PAGE)).text

    assert "bob-host" in body
    assert FORMER not in body


async def test_confirmations_name_the_affected_workers(authed_admin_client: AsyncClient) -> None:
    client, bob = await _client_for(name="Bob")
    await client.aclose()
    await _enroll(bob, "bob-host")

    body = html.unescape((await authed_admin_client.get(PAGE)).text)

    for title in ("Remove Bob?", "Disable Bob?"):
        start = body.index(f'data-confirm-title="{title}"')
        message = body[start : body.index("data-confirm-ok-label", start)]
        assert "bob-host" in message, title


async def test_removed_member_workers_move_to_former_members(
    authed_admin_client: AsyncClient,
) -> None:
    client, bob = await _client_for(name="Bob")
    await client.aclose()
    worker = await _enroll(bob, "bob-host")
    resp = await authed_admin_client.post(f"/admin/workspaces/members/{bob}/remove", data=FORM)
    assert resp.status_code == 303

    body = (await authed_admin_client.get(PAGE)).text

    assert FORMER in body
    section = body[body.index(FORMER) :]
    assert "Bob" in section
    assert "bob-host" in section
    assert f'data-confirm-url="/admin/workers/{worker}"' in section


async def test_retire_removes_the_worker_from_the_lists(authed_admin_client: AsyncClient) -> None:
    client, bob = await _client_for(name="Bob")
    await client.aclose()
    worker = await _enroll(bob, "bob-host")
    await authed_admin_client.post(f"/admin/workspaces/members/{bob}/remove", data=FORM)

    resp = await authed_admin_client.delete(f"/admin/workers/{worker}")
    assert resp.status_code == 204

    body = (await authed_admin_client.get(PAGE)).text
    assert "bob-host" not in body
    assert FORMER not in body
    async with _sm()() as s:
        deleted = await s.execute(
            text("SELECT deleted_at FROM workers WHERE id = :w"), {"w": worker}
        )
        assert deleted.scalar_one() is not None


async def test_members_do_not_see_enrolled_workers(authed_admin_client: AsyncClient) -> None:
    client, bob = await _client_for(name="Bob")
    other, carol = await _client_for(name="Carol")
    await other.aclose()
    await _enroll(carol, "carol-host")
    try:
        body = (await client.get(PAGE)).text
    finally:
        await client.aclose()

    assert "carol-host" not in body
    assert FORMER not in body
    assert bob
