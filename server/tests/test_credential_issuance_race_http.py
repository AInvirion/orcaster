"""HTTP mint routes against a concurrent offboarding (issue #97, audit gap 6).

The request passes `require_workspace` while the removal is still uncommitted,
then waits for the workspace lock in the handler. Once the removal commits, the
handler re-checks the issuer under the lock and answers 403 without issuing
anything.
"""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import text

from orcaster_server.workspaces.members import remove_member
from tests.test_workspace_members_page import WS, _client_for, _owner_id, _sm

_MINTS = {
    "pat": ("/admin/pats", {"label": "x"}, "personal_access_tokens", "user_id"),
    "enrollment_token": (
        "/admin/workspaces/enrollment-tokens",
        {"max_uses": "1", "ttl": "7d"},
        "worker_enrollment_tokens",
        "created_by_user_id",
    ),
    "invitation": (
        "/admin/workspaces/invite",
        {"role": "member"},
        "invitations",
        "created_by_user_id",
    ),
}


async def _count(table: str, column: str, user_id: str) -> int:
    async with _sm()() as s:
        res = await s.execute(
            text(f"SELECT count(*) FROM {table} WHERE {column} = :u"),  # noqa: S608
            {"u": user_id},
        )
        return int(res.scalar_one())


@pytest.mark.parametrize("kind", sorted(_MINTS))
async def test_mint_racing_a_removal_is_refused(authed_admin_client: AsyncClient, kind) -> None:
    url, form, table, column = _MINTS[kind]
    client, target = await _client_for(role="owner", name="Target")
    owner = await _owner_id()
    try:
        async with _sm()() as remover:
            await remove_member(remover, workspace_id=WS, user_id=target, actor_user_id=owner)
            mint = asyncio.create_task(client.post(url, data=form))
            await asyncio.sleep(0.5)
            assert not mint.done(), "the mint must wait for the removal"
            await remover.commit()
            resp = await mint
    finally:
        await client.aclose()

    assert resp.status_code == 403
    assert await _count(table, column, target) == 0
