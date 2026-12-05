"""HTTP tests of workspace member access control (issue #97).

Routes under `/admin/workspaces/members/{user_id}/...` (owner-only) and
`/admin/workspaces/leave` (any member): effects, audit rows, owner-only 403,
cross-tenant 404, last-owner and self-action 409, and the access consequences
(session and PAT 403 after remove/disable, fallback to another enabled
membership). The members section renders the controls by role.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from orcaster_server.config import settings
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from tests.conftest import browser_origin_hook, mint_pat_via_app

WS = DEFAULT_WORKSPACE_ID
# Every member action and Leave posts the workspace its form was rendered for.
FORM = {"workspace_id": WS}
PAGE = "/admin/workspaces"


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def _client_for(
    workspace_id: str = WS, *, role: str = "member", name: str = "Someone"
) -> tuple[AsyncClient, str]:
    """AsyncClient with a session of a new user that has `role` in `workspace_id`."""
    from orcaster_server.auth.config import AuthConfig
    from orcaster_server.auth.service.session import create_session
    from orcaster_server.main import app
    from orcaster_server.workspaces.service import add_member

    cfg = AuthConfig(rp_id="test", rp_name="Test", origin="http://test", cookie_name="session")
    async with _sm()() as s:
        row = await s.execute(
            text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"), {"n": name}
        )
        user_id = str(row.scalar_one())
        await add_member(s, workspace_id=workspace_id, user_id=user_id, role=role)
        token = await create_session(s, cfg, user_id=user_id, user_agent=None, ip=None)
        await s.commit()
    client = AsyncClient(
        event_hooks={"request": [browser_origin_hook(settings.webauthn_origin)]},
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"HX-Request": "true"},
    )
    client.cookies.set("session", token)
    return client, user_id


async def _owner_id() -> str:
    """User id of the `authed_admin_client` owner (the only 'Admin' user)."""
    async with _sm()() as s:
        res = await s.execute(text("SELECT id::text FROM users WHERE display_name = 'Admin'"))
        return res.scalar_one()


async def _create_workspace(slug: str) -> str:
    from orcaster_server.workspaces.service import create_workspace

    async with _sm()() as s:
        wid = await create_workspace(s, name=slug.title(), slug=slug)
        await s.commit()
        return wid


async def _add(workspace_id: str, user_id: str, role: str = "member") -> None:
    from orcaster_server.workspaces.service import add_member

    async with _sm()() as s:
        await add_member(s, workspace_id=workspace_id, user_id=user_id, role=role)
        await s.commit()


async def _row(workspace_id: str, user_id: str):
    async with _sm()() as s:
        res = await s.execute(
            text(
                "SELECT role, disabled_at FROM workspace_members "
                "WHERE workspace_id = :w AND user_id = :u"
            ),
            {"w": workspace_id, "u": user_id},
        )
        return res.one_or_none()


async def _audit(action: str):
    async with _sm()() as s:
        res = await s.execute(
            text(
                "SELECT workspace_id::text AS workspace_id, target_kind, target_id, actor, "
                "payload FROM admin_actions WHERE action = :a ORDER BY id"
            ),
            {"a": action},
        )
        return res.mappings().all()


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- rendering --------------------------------------------------------------


async def test_owner_sees_member_controls_and_own_row_follows_last_owner_rule(
    authed_admin_client: AsyncClient,
) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()
    owner_id = await _owner_id()

    resp = await authed_admin_client.get(PAGE)

    assert resp.status_code == 200
    body = resp.text
    assert f"/admin/workspaces/members/{member_id}/remove" in body
    assert f"/admin/workspaces/members/{member_id}/disable" in body
    assert f"/admin/workspaces/members/{member_id}/role" in body
    assert f"/admin/workspaces/members/{owner_id}/remove" not in body
    assert f"/admin/workspaces/members/{owner_id}/disable" not in body
    # The admin is the last enabled owner: no Leave, no demote of their own row.
    assert "/admin/workspaces/leave" not in body
    assert f"/admin/workspaces/members/{owner_id}/role" not in body
    assert "Last enabled owner" in body

    other, _other_id = await _client_for(role="owner", name="Other owner")
    await other.aclose()
    body = (await authed_admin_client.get(PAGE)).text
    assert "/admin/workspaces/leave" in body
    assert f"/admin/workspaces/members/{owner_id}/role" in body


async def test_disabled_member_shows_enable_control_and_badge(
    authed_admin_client: AsyncClient,
) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()
    await authed_admin_client.post(f"/admin/workspaces/members/{member_id}/disable", data=FORM)

    body = (await authed_admin_client.get(PAGE)).text

    assert f"/admin/workspaces/members/{member_id}/enable" in body
    assert f"/admin/workspaces/members/{member_id}/disable" not in body
    assert "badge-disabled" in body


async def test_member_sees_only_leave_for_themselves(app_client: AsyncClient) -> None:
    owner, owner_id = await _client_for(role="owner", name="Owner")
    await owner.aclose()
    member, _member_id = await _client_for(name="Member")
    try:
        body = (await member.get(PAGE)).text
    finally:
        await member.aclose()

    assert "/admin/workspaces/members/" not in body
    assert "/admin/workspaces/leave" in body


# --- remove -----------------------------------------------------------------


async def test_owner_removes_member_and_access_is_gone(authed_admin_client: AsyncClient) -> None:
    member, member_id = await _client_for(name="Bob")
    pat, pat_user = await mint_pat_via_app(role="member", email=None)
    try:
        assert (await member.get(PAGE)).status_code == 200

        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{member_id}/remove", data=FORM
        )
        assert resp.status_code == 303
        assert resp.headers["location"] == PAGE
        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{pat_user}/remove", data=FORM
        )
        assert resp.status_code == 303

        assert await _row(WS, member_id) is None
        assert (await member.get(PAGE)).status_code == 403
        whoami = await authed_admin_client.get("/api/v1/auth/whoami", headers=_bearer(pat))
        assert whoami.status_code == 401, "the PAT was revoked on remove"
    finally:
        await member.aclose()

    rows = await _audit("remove_member")
    assert [r["target_id"] for r in rows] == [member_id, pat_user]
    assert rows[0]["workspace_id"] == WS
    assert rows[0]["target_kind"] == "member"
    assert rows[0]["actor"] == await _owner_id()
    assert rows[1]["payload"]["revoked_pats"] == 1


async def test_owner_cannot_remove_self(authed_admin_client: AsyncClient) -> None:
    owner_id = await _owner_id()

    resp = await authed_admin_client.post(f"/admin/workspaces/members/{owner_id}/remove", data=FORM)

    assert resp.status_code == 409
    assert "Leave workspace" in resp.text
    assert await _row(WS, owner_id) is not None


async def test_owner_disables_another_owner_while_two_are_enabled(
    authed_admin_client: AsyncClient,
) -> None:
    other, other_id = await _client_for(role="owner", name="Other owner")
    try:
        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{other_id}/disable", data=FORM
        )
        assert resp.status_code == 303
        assert (await other.get(PAGE)).status_code == 403
    finally:
        await other.aclose()
    # The admin is now the only enabled owner: demoting themselves is refused.
    owner_id = await _owner_id()
    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{owner_id}/role", data={"role": "member", **FORM}
    )
    assert resp.status_code == 409
    assert "last enabled owner" in resp.text


# --- disable / enable -------------------------------------------------------


async def test_owner_disables_member_session_and_pat_get_403(
    authed_admin_client: AsyncClient,
) -> None:
    member, member_id = await _client_for(name="Bob")
    pat, pat_user = await mint_pat_via_app(role="member", email=None)
    try:
        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{member_id}/disable", data=FORM
        )
        assert resp.status_code == 303
        await authed_admin_client.post(f"/admin/workspaces/members/{pat_user}/disable", data=FORM)

        assert (await member.get(PAGE)).status_code == 403
        assert (await _row(WS, member_id)).disabled_at is not None
        whoami = await authed_admin_client.get("/api/v1/auth/whoami", headers=_bearer(pat))
        assert whoami.status_code == 401, "the PAT was revoked on disable"

        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{member_id}/enable", data=FORM
        )
        assert resp.status_code == 303
        assert (await member.get(PAGE)).status_code == 200
    finally:
        await member.aclose()

    disabled = await _audit("disable_member")
    assert [r["target_id"] for r in disabled] == [member_id, pat_user]
    enabled = await _audit("enable_member")
    assert [r["target_id"] for r in enabled] == [member_id]


async def test_pat_of_disabled_membership_gets_403_not_member(
    authed_admin_client: AsyncClient,
) -> None:
    pat, pat_user = await mint_pat_via_app(role="member", email=None)
    async with _sm()() as s:
        await s.execute(
            text(
                "UPDATE workspace_members SET disabled_at = now() "
                "WHERE workspace_id = :w AND user_id = :u"
            ),
            {"w": WS, "u": pat_user},
        )
        await s.commit()

    resp = await authed_admin_client.get("/api/v1/auth/whoami", headers=_bearer(pat))

    assert resp.status_code == 403


async def test_disabled_member_falls_back_to_another_enabled_workspace(
    authed_admin_client: AsyncClient,
) -> None:
    member, member_id = await _client_for(name="Bob")
    other_ws = await _create_workspace("other")
    await _add(other_ws, member_id)
    try:
        await authed_admin_client.post(f"/admin/workspaces/members/{member_id}/disable", data=FORM)

        resp = await member.get(PAGE)
        assert resp.status_code == 200
        assert "Other" in resp.text
        switch = await member.post("/admin/workspace/switch", data={"workspace_id": WS})
        assert switch.status_code == 404
    finally:
        await member.aclose()


async def test_owner_cannot_disable_self(authed_admin_client: AsyncClient) -> None:
    owner_id = await _owner_id()

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{owner_id}/disable", data=FORM
    )

    assert resp.status_code == 409
    assert (await _row(WS, owner_id)).disabled_at is None


# --- change role ------------------------------------------------------------


async def test_owner_changes_role_and_it_is_audited(authed_admin_client: AsyncClient) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{member_id}/role", data={"role": "owner", **FORM}
    )

    assert resp.status_code == 303
    assert (await _row(WS, member_id)).role == "owner"
    rows = await _audit("change_member_role")
    assert len(rows) == 1
    assert rows[0]["target_id"] == member_id
    assert rows[0]["payload"] == {"from": "member", "to": "owner"}


async def test_change_role_invalid_role_400(authed_admin_client: AsyncClient) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{member_id}/role", data={"role": "admin", **FORM}
    )

    assert resp.status_code == 400
    assert (await _row(WS, member_id)).role == "member"


async def test_self_demote_of_last_owner_is_refused(authed_admin_client: AsyncClient) -> None:
    owner_id = await _owner_id()

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{owner_id}/role", data={"role": "member", **FORM}
    )

    assert resp.status_code == 409
    assert (await _row(WS, owner_id)).role == "owner"
    assert await _audit("change_member_role") == []


# --- stale form across tabs -------------------------------------------------
# The member routes act on the active workspace. A form rendered for another
# workspace (the user switched in a second tab) must not change the active one.


async def test_member_forms_carry_the_active_workspace_id(
    authed_admin_client: AsyncClient,
) -> None:
    client, _member_id = await _client_for(name="Bob")
    await client.aclose()
    other, _other_id = await _client_for(role="owner", name="Other owner")
    await other.aclose()

    body = (await authed_admin_client.get(PAGE)).text

    hidden = f'<input type="hidden" name="workspace_id" value="{WS}">'
    # Bob: role, disable, remove. Other owner: role, disable, remove. Admin: role, leave.
    assert body.count(hidden) == 8


async def test_stale_form_of_another_workspace_is_refused(
    authed_admin_client: AsyncClient,
) -> None:
    owner_id = await _owner_id()
    other_ws = await _create_workspace("other")
    await _add(other_ws, owner_id, role="owner")
    member, member_id = await _client_for(name="Bob")
    await member.aclose()
    await _add(other_ws, member_id)
    second_owner, _second_id = await _client_for(role="owner", name="Second owner")
    await second_owner.aclose()
    stale = {"workspace_id": other_ws}

    for action in ("remove", "disable"):
        for form in (stale, {}, {"workspace_id": "not-a-uuid"}):
            resp = await authed_admin_client.post(
                f"/admin/workspaces/members/{member_id}/{action}", data=form
            )
            assert resp.status_code == 409, (action, form)
            assert "different workspace" in resp.text
    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{member_id}/role", data={"role": "owner", **stale}
    )
    assert resp.status_code == 409
    resp = await authed_admin_client.post("/admin/workspaces/leave", data=stale)
    assert resp.status_code == 409

    row = await _row(WS, member_id)
    assert row.role == "member"
    assert row.disabled_at is None
    assert await _row(WS, owner_id) is not None
    assert (await _row(other_ws, member_id)).disabled_at is None
    for action in ("remove_member", "disable_member", "change_member_role", "leave_workspace"):
        assert await _audit(action) == [], action


async def test_stale_enable_form_is_refused(authed_admin_client: AsyncClient) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()
    await authed_admin_client.post(f"/admin/workspaces/members/{member_id}/disable", data=FORM)

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{member_id}/enable", data={"workspace_id": str(uuid.uuid4())}
    )

    assert resp.status_code == 409
    assert (await _row(WS, member_id)).disabled_at is not None


# --- authorization and tenancy ----------------------------------------------


async def test_member_cannot_use_owner_routes(app_client: AsyncClient) -> None:
    owner, owner_id = await _client_for(role="owner", name="Owner")
    await owner.aclose()
    member, _member_id = await _client_for(name="Member")
    try:
        for action in ("remove", "disable", "enable"):
            resp = await member.post(f"/admin/workspaces/members/{owner_id}/{action}", data=FORM)
            assert resp.status_code == 403, action
        resp = await member.post(
            f"/admin/workspaces/members/{owner_id}/role", data={"role": "member", **FORM}
        )
        assert resp.status_code == 403
    finally:
        await member.aclose()
    assert (await _row(WS, owner_id)).role == "owner"


async def test_owner_cannot_act_on_another_workspace(authed_admin_client: AsyncClient) -> None:
    other_ws = await _create_workspace("other")
    stranger, stranger_id = await _client_for(other_ws, role="member", name="Stranger")
    await stranger.aclose()

    for action in ("remove", "disable", "enable"):
        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{stranger_id}/{action}", data=FORM
        )
        assert resp.status_code == 404, action
    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{stranger_id}/role", data={"role": "owner", **FORM}
    )
    assert resp.status_code == 404

    row = await _row(other_ws, stranger_id)
    assert row.role == "member"
    assert row.disabled_at is None


async def test_malformed_user_id_is_404(authed_admin_client: AsyncClient) -> None:
    resp = await authed_admin_client.post("/admin/workspaces/members/not-a-uuid/remove", data=FORM)
    assert resp.status_code == 404
    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{uuid.uuid4()}/disable", data=FORM
    )
    assert resp.status_code == 404


# --- leave ------------------------------------------------------------------


async def test_member_leaves_workspace(authed_admin_client: AsyncClient) -> None:
    member, member_id = await _client_for(name="Bob")
    try:
        resp = await member.post("/admin/workspaces/leave", data=FORM)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/admin/"
        assert await _row(WS, member_id) is None
        assert (await member.get(PAGE)).status_code == 403
    finally:
        await member.aclose()

    rows = await _audit("leave_workspace")
    assert len(rows) == 1
    assert rows[0]["target_id"] == member_id
    assert rows[0]["actor"] == member_id
    assert rows[0]["workspace_id"] == WS


async def test_last_owner_cannot_leave(authed_admin_client: AsyncClient) -> None:
    resp = await authed_admin_client.post("/admin/workspaces/leave", data=FORM)

    assert resp.status_code == 409
    assert await _row(WS, await _owner_id()) is not None


async def test_owner_leaves_when_another_enabled_owner_remains(
    authed_admin_client: AsyncClient,
) -> None:
    other, _other_id = await _client_for(role="owner", name="Other owner")
    await other.aclose()

    resp = await authed_admin_client.post("/admin/workspaces/leave", data=FORM)

    assert resp.status_code == 303
    assert await _row(WS, await _owner_id()) is None


# --- re-invite --------------------------------------------------------------


async def test_reinvite_of_disabled_member_keeps_it_disabled_and_not_active(
    authed_admin_client: AsyncClient,
) -> None:
    from orcaster_server.workspaces import seam

    member, member_id = await _client_for(name="Bob")
    await member.aclose()
    other_ws = await _create_workspace("other")
    await _add(other_ws, member_id)
    await authed_admin_client.post(f"/admin/workspaces/members/{member_id}/disable", data=FORM)

    inv = SimpleNamespace(id="inv-1", payload={"workspace_id": WS, "role": "owner"})
    user = SimpleNamespace(id=member_id)
    async with _sm()() as s:
        await s.execute(
            text("INSERT INTO user_active_workspace (user_id, workspace_id) VALUES (:u, :w)"),
            {"u": member_id, "w": other_ws},
        )
        await seam.on_invitation_accepted(s, user, inv, None)
        await s.commit()
        active = (
            await s.execute(
                text("SELECT workspace_id::text FROM user_active_workspace WHERE user_id = :u"),
                {"u": member_id},
            )
        ).scalar_one()

    row = await _row(WS, member_id)
    assert row.disabled_at is not None
    assert row.role == "member"
    assert active == other_ws


# --- credential sweep in the audit payload ----------------------------------


async def _mint_token_and_invite(user_id: str) -> None:
    from orcaster_server.auth.config import AuthConfig
    from orcaster_server.auth.service.invitation import create_invitation
    from orcaster_server.workspaces.enrollment import mint_enrollment_token

    async with _sm()() as s:
        await mint_enrollment_token(s, workspace_id=WS, created_by_user_id=user_id)
        await create_invitation(
            s,
            AuthConfig(rp_id="test", rp_name="Test", origin="http://test"),
            payload={"workspace_id": WS, "role": "member"},
            label="x",
            created_by_user_id=user_id,
        )
        await s.commit()


async def test_remove_and_disable_audit_the_revoked_credentials(
    authed_admin_client: AsyncClient,
) -> None:
    for action in ("disable", "remove"):
        client, member_id = await _client_for(name=f"Bob-{action}")
        await client.aclose()
        await _mint_token_and_invite(member_id)

        resp = await authed_admin_client.post(
            f"/admin/workspaces/members/{member_id}/{action}", data=FORM
        )
        assert resp.status_code == 303

        rows = await _audit(f"{action}_member")
        assert rows[-1]["payload"] == {
            "role": "member",
            "revoked_pats": 0,
            "revoked_enrollment_tokens": 1,
            "revoked_invitations": 1,
        }


async def test_demote_audits_the_revoked_invitations(authed_admin_client: AsyncClient) -> None:
    client, member_id = await _client_for(name="Bob")
    await client.aclose()
    async with _sm()() as s:
        await s.execute(
            text(
                "UPDATE workspace_members SET role = 'owner' "
                "WHERE workspace_id = :w AND user_id = :u"
            ),
            {"w": WS, "u": member_id},
        )
        await s.commit()
    await _mint_token_and_invite(member_id)

    resp = await authed_admin_client.post(
        f"/admin/workspaces/members/{member_id}/role", data={"role": "member", **FORM}
    )

    assert resp.status_code == 303
    rows = await _audit("change_member_role")
    assert rows[0]["payload"] == {"from": "owner", "to": "member", "revoked_invitations": 1}
