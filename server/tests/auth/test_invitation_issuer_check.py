"""Invitation consumption re-checks the issuer (issue #97, audit gap 3).

When an invitation is consumed, through the signed-in join or the
unauthenticated registration, it is refused with 410 if its issuer is no longer
an enabled owner of the invited workspace or is globally disabled. Offboarding
already revokes the issuer's pending invitations; this check also covers an
issuer that lost the owner role or the account by any other path. An invitation
without an issuer (host CLI: bootstrap, dev invite) is not refused here.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.service.invitation import create_invitation
from orcaster_server.cli import user as user_cli
from orcaster_server.workspaces import service
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from tests.auth.invitation_helpers import attest, post_join, register_begin
from tests.conftest import _mint_session_for_workspace

CFG = AuthConfig(rp_id="test", rp_name="Test", origin="http://test")


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def _exec(sql: str, **params) -> None:
    async with _sm()() as s:
        await s.execute(text(sql), params)
        await s.commit()


async def _scalar(sql: str, **params):
    async with _sm()() as s:
        return (await s.execute(text(sql), params)).scalar_one_or_none()


async def _workspace_with_issuer() -> tuple[str, str]:
    """A workspace with two enabled owners; returns (workspace, issuer)."""
    async with _sm()() as s:
        ws = await service.create_workspace(
            s, name="Acme", slug=f"ws-{uuid.uuid4().hex[:8]}", created_by_user_id=None
        )
        ids = []
        for name in ("Issuer", "Other owner"):
            row = await s.execute(
                text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
            )
            uid = str(row.scalar_one())
            await service.add_member(s, workspace_id=ws, user_id=uid, role="owner")
            ids.append(uid)
        await s.commit()
        return ws, ids[0]


async def _invite(ws: str, issuer: str | None) -> str:
    async with _sm()() as s:
        token = await create_invitation(
            s,
            CFG,
            payload={"workspace_id": ws, "role": "member"},
            label="x",
            created_by_user_id=issuer,
        )
        await s.commit()
        return token


async def _accepted_at(token: str):
    return await _scalar(
        "SELECT accepted_at FROM invitations WHERE token_hash = :h", h=hash_token(token)
    )


# Issuer states set behind the service layer's back, so the invitation stays
# unrevoked and only the consumption check can refuse it.
_ISSUER_LOSES = {
    "removed": "DELETE FROM workspace_members WHERE workspace_id = :w AND user_id = :u",
    "disabled_in_workspace": (
        "UPDATE workspace_members SET disabled_at = now() WHERE workspace_id = :w AND user_id = :u"
    ),
    "demoted": (
        "UPDATE workspace_members SET role = 'member' WHERE workspace_id = :w AND user_id = :u"
    ),
    "globally_disabled": "UPDATE users SET disabled_at = now() WHERE id = :u AND :w = :w",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", sorted(_ISSUER_LOSES))
async def test_join_is_410_when_the_issuer_is_no_longer_an_enabled_owner(app_client, loss):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws, issuer = await _workspace_with_issuer()
    token = await _invite(ws, issuer)
    await _exec(_ISSUER_LOSES[loss], w=ws, u=issuer)

    res = await post_join(app_client, token, sess)

    assert res.status_code == 410
    assert await _accepted_at(token) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", sorted(_ISSUER_LOSES))
async def test_register_is_410_when_the_issuer_is_no_longer_an_enabled_owner(app_client, loss):
    ws, issuer = await _workspace_with_issuer()
    token = await _invite(ws, issuer)
    await _exec(_ISSUER_LOSES[loss], w=ws, u=issuer)

    res = await app_client.post(f"/auth/accept/{token}/register/begin")

    assert res.status_code == 410
    assert await _accepted_at(token) is None


@pytest.mark.asyncio
async def test_register_complete_is_410_when_the_issuer_lost_the_role_after_begin(app_client):
    ws, issuer = await _workspace_with_issuer()
    token = await _invite(ws, issuer)
    begin = await register_begin(app_client, token)
    body, _ = await attest(app_client, begin)
    await _exec(_ISSUER_LOSES["demoted"], w=ws, u=issuer)
    users = await _scalar("SELECT count(*) FROM users")

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 410
    assert res.json() == {"ok": False, "reason": "refused"}
    assert await _scalar("SELECT count(*) FROM users") == users
    assert await _accepted_at(token) is None


@pytest.mark.asyncio
async def test_join_of_an_invitation_from_an_enabled_owner_still_works(app_client):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws, issuer = await _workspace_with_issuer()
    token = await _invite(ws, issuer)

    res = await post_join(app_client, token, sess)

    assert res.status_code == 303
    assert await _accepted_at(token) is not None


@pytest.mark.asyncio
async def test_invitation_without_issuer_is_not_refused(app_client):
    sess = await _mint_session_for_workspace(DEFAULT_WORKSPACE_ID)
    ws, _ = await _workspace_with_issuer()
    token = await _invite(ws, None)

    res = await post_join(app_client, token, sess)

    assert res.status_code == 303


@pytest.mark.asyncio
async def test_global_disable_of_the_issuer_revokes_the_invitation_for_registration(
    app_client,
):
    """Decision 1 path: the CLI sweep revokes it, so registration reports `revoked`."""
    ws, issuer = await _workspace_with_issuer()
    token = await _invite(ws, issuer)
    begin = await register_begin(app_client, token)
    body, _ = await attest(app_client, begin)
    async with _sm()() as s:
        await user_cli.set_user_lock(s, issuer, disabled=True)
        await s.commit()

    res = await app_client.post(f"/auth/accept/{token}/register/complete", content=body)

    assert res.status_code == 410
    assert res.json() == {"ok": False, "reason": "revoked"}
    assert await _accepted_at(token) is None


# --- Public accept page (GET /auth/accept/{token}) ---------------------------
# Same issuer rule as join and register: the page must not name the workspace
# or the role of an invitation that can no longer be consumed.


async def _named_workspace_with_issuer() -> tuple[str, str]:
    ws, issuer = await _workspace_with_issuer()
    await _exec("UPDATE workspaces SET name = 'Zebra Holdings' WHERE id = :w", w=ws)
    return ws, issuer


async def _owner_invite(ws: str, issuer: str | None) -> str:
    async with _sm()() as s:
        token = await create_invitation(
            s,
            CFG,
            payload={"workspace_id": ws, "role": "owner"},
            label="x",
            created_by_user_id=issuer,
        )
        await s.commit()
        return token


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", sorted(_ISSUER_LOSES))
async def test_accept_page_is_generic_410_when_the_issuer_is_no_longer_an_enabled_owner(
    app_client, loss
):
    ws, issuer = await _named_workspace_with_issuer()
    token = await _owner_invite(ws, issuer)
    await _exec(_ISSUER_LOSES[loss], w=ws, u=issuer)

    res = await app_client.get(f"/auth/accept/{token}")

    assert res.status_code == 410
    assert "This invite is no longer valid" in res.text
    assert "Zebra Holdings" not in res.text
    assert "owner" not in res.text


@pytest.mark.asyncio
async def test_accept_page_of_an_enabled_owner_invitation_still_names_the_workspace(app_client):
    ws, issuer = await _named_workspace_with_issuer()
    token = await _owner_invite(ws, issuer)

    res = await app_client.get(f"/auth/accept/{token}")

    assert res.status_code == 200
    assert "Zebra Holdings" in res.text


@pytest.mark.asyncio
async def test_host_issued_invitation_without_issuer_stays_valid_on_every_path(app_client):
    """Pins decision 1: `created_by_user_id` NULL means host-issued and trusted."""
    ws, _ = await _named_workspace_with_issuer()
    token = await _owner_invite(ws, None)

    page = await app_client.get(f"/auth/accept/{token}")
    begin = await app_client.post(f"/auth/accept/{token}/register/begin")

    assert page.status_code == 200
    assert "Zebra Holdings" in page.text
    assert begin.status_code == 200
