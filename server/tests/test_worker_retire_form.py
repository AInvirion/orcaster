"""No-JS fallback for retiring a worker: `POST /admin/workers/{id}/retire`.

The DELETE route needs JavaScript. The form POST is the baseline and calls the
same service function, then redirects 303 to a same-origin return path.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from orcaster_server.config import settings
from orcaster_server.workspaces import service
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from tests.conftest import _mint_session_for_workspace, browser_origin_hook
from tests.test_worker_control_owner_only import _register, _set_status, _worker_row


async def _client_for(workspace_id: str, role: str) -> AsyncIterator[AsyncClient]:
    from orcaster_server.main import app

    token = await _mint_session_for_workspace(workspace_id, role=role)
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        event_hooks={"request": [browser_origin_hook(settings.webauthn_origin)]},
    ) as client:
        client.cookies.set("session", token)
        yield client


@pytest.fixture
async def member_client(app_client: AsyncClient) -> AsyncIterator[AsyncClient]:
    async for c in _client_for(DEFAULT_WORKSPACE_ID, "member"):
        yield c


@pytest.fixture
async def other_owner_client(app_client: AsyncClient) -> AsyncIterator[AsyncClient]:
    from orcaster_server import db as app_db

    async with app_db.get_sessionmaker()() as s:
        ws = await service.create_workspace(
            s, name="Other", slug="other-retire", created_by_user_id=None
        )
        await s.commit()
    async for c in _client_for(ws, "owner"):
        yield c


@pytest.mark.asyncio
async def test_owner_retires_an_offline_worker_and_lands_on_the_workers_page(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await authed_admin_client.post(f"/admin/workers/{wid}/retire")

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/workers"
    assert (await _worker_row(wid))["deleted_at"] is not None


@pytest.mark.asyncio
async def test_owner_retire_returns_to_the_page_it_came_from(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await authed_admin_client.post(
        f"/admin/workers/{wid}/retire", data={"next": "/admin/workspaces"}
    )

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/workspaces"


@pytest.mark.asyncio
async def test_owner_force_retires_a_worker_that_is_not_offline(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "online")

    resp = await authed_admin_client.post(f"/admin/workers/{wid}/retire", data={"force": "true"})

    assert resp.status_code == 303
    assert (await _worker_row(wid))["deleted_at"] is not None


@pytest.mark.asyncio
async def test_retire_of_a_busy_worker_without_force_is_409_like_delete(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "online")

    resp = await authed_admin_client.post(f"/admin/workers/{wid}/retire")

    assert resp.status_code == 409
    assert (await _worker_row(wid))["deleted_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unsafe",
    [
        "https://evil.example/admin",
        "//evil.example/admin",
        "/elsewhere",
        "/admin\\evil",
        "/admin\nSet-Cookie: x=1",
        "",
    ],
)
async def test_unsafe_return_path_falls_back_to_the_workers_page(
    authed_admin_client: AsyncClient, unsafe: str
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await authed_admin_client.post(f"/admin/workers/{wid}/retire", data={"next": unsafe})

    assert resp.status_code == 303
    assert resp.headers["location"] == "/admin/workers"
    assert (await _worker_row(wid))["deleted_at"] is not None


@pytest.mark.asyncio
async def test_member_cannot_retire_a_worker(
    authed_admin_client: AsyncClient, member_client: AsyncClient
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await member_client.post(f"/admin/workers/{wid}/retire")

    assert resp.status_code == 403
    assert (await _worker_row(wid))["deleted_at"] is None


@pytest.mark.asyncio
async def test_owner_of_another_workspace_gets_404(
    authed_admin_client: AsyncClient, other_owner_client: AsyncClient
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await other_owner_client.post(f"/admin/workers/{wid}/retire")

    assert resp.status_code == 404
    assert (await _worker_row(wid))["deleted_at"] is None


@pytest.mark.asyncio
async def test_cross_origin_retire_is_403(authed_admin_client: AsyncClient) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    resp = await authed_admin_client.post(
        f"/admin/workers/{wid}/retire", headers={"Origin": "https://evil.example"}
    )

    assert resp.status_code == 403
    assert (await _worker_row(wid))["deleted_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "loss",
    [
        "UPDATE workspace_members SET role = 'member' WHERE user_id = :u",
        "UPDATE workspace_members SET disabled_at = now() WHERE user_id = :u",
        "UPDATE users SET disabled_at = now() WHERE id = :u",
    ],
)
async def test_retire_rechecks_the_owner_under_the_lock(
    authed_admin_client: AsyncClient, loss: str
) -> None:
    """The route resolved Ben as owner; he is demoted, disabled or locked before
    the retire runs. The stale role must not retire the worker (403)."""
    from fastapi import HTTPException
    from sqlalchemy import text

    from orcaster_server import db as app_db
    from orcaster_server.api.admin_workers import retire_worker
    from orcaster_server.auth.models import User
    from orcaster_server.deps import WorkspaceContext

    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")
    async with app_db.get_sessionmaker()() as s:
        row = await s.execute(
            text("INSERT INTO users (display_name) VALUES ('Ben') RETURNING id::text")
        )
        ben = row.scalar_one()
        await service.add_member(s, workspace_id=DEFAULT_WORKSPACE_ID, user_id=ben, role="owner")
        await s.commit()
        await s.execute(text(loss), {"u": ben})
        await s.commit()

        stale = WorkspaceContext(
            user=await s.get(User, ben), workspace_id=DEFAULT_WORKSPACE_ID, role="owner"
        )
        with pytest.raises(HTTPException) as exc:
            await retire_worker(s, stale, wid, force=False)
        assert exc.value.status_code == 403
        await s.rollback()

    assert (await _worker_row(wid))["deleted_at"] is None


# --- Markup: the form is the baseline, JavaScript enhances it ----------------


def _form_of(body: str, action: str) -> str:
    """The `<form>` whose action is `action`, or fail."""
    marker = f'action="{action}"'
    assert marker in body, f"no form posting to {action}"
    start = body.rindex("<form", 0, body.index(marker))
    return body[start : body.index("</form>", start)]


@pytest.mark.asyncio
async def test_members_page_retire_buttons_are_forms_with_the_js_confirm_on_top(
    authed_admin_client: AsyncClient,
) -> None:
    from tests.test_enrolled_workers_page import _enroll
    from tests.test_workspace_members_page import PAGE
    from tests.test_workspace_members_page import _client_for as _member_for

    client, bob = await _member_for(name="Bob")
    await client.aclose()
    offline = await _enroll(bob, "bob-offline")
    online = await _enroll(bob, "bob-online", status="online")

    body = (await authed_admin_client.get(PAGE)).text

    off_form = _form_of(body, f"/admin/workers/{offline}/retire")
    assert 'method="post"' in off_form
    assert 'name="next" value="/admin/workspaces"' in off_form
    assert 'name="force"' not in off_form
    assert f'data-confirm-url="/admin/workers/{offline}"' in off_form
    on_form = _form_of(body, f"/admin/workers/{online}/retire")
    assert 'name="force" value="true"' in on_form
    assert f'data-confirm-url="/admin/workers/{online}?force=true"' in on_form


@pytest.mark.asyncio
async def test_workers_deck_delete_is_a_form_that_htmx_upgrades_to_delete(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "offline")

    body = (await authed_admin_client.get("/admin/workers")).text

    form = _form_of(body, f"/admin/workers/{wid}/retire")
    assert 'method="post"' in form
    assert 'name="next" value="/admin/workers"' in form
    assert f'hx-delete="/admin/workers/{wid}"' in form


@pytest.mark.asyncio
async def test_worker_detail_delete_is_a_form_that_htmx_upgrades_to_delete(
    authed_admin_client: AsyncClient,
) -> None:
    wid = await _register(authed_admin_client)
    await _set_status(wid, "online")

    body = (
        await authed_admin_client.get(f"/admin/workers/{wid}", headers={"HX-Request": "false"})
    ).text

    form = _form_of(body, f"/admin/workers/{wid}/retire")
    assert 'name="force" value="true"' in form
    assert f'hx-delete="/admin/workers/{wid}?force=true"' in form
