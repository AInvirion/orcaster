"""Host CLI `orcaster-user`: instance-wide account lock (issue #97).

`disable` sets `users.disabled_at`, which blocks the session, the passkey login
and every PAT of the user in every workspace; `enable` clears it. Each change is
audited with one `admin_actions` row per workspace the user belongs to; without
memberships only a structured log line is written.
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

from orcaster_server.auth.service.passkey import complete_authentication
from orcaster_server.auth.service.session import create_session, resolve_session
from orcaster_server.cli import user as user_cli
from orcaster_server.pats.service import PatState, mint_pat, resolve_pat
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from orcaster_server.workspaces.service import add_member, create_workspace
from tests.auth.test_passkey_authentication import CFG, _assertion_for, _register
from tests.soft_webauthn_device import SoftWebauthnDevice


async def _user(db, *, email: str | None = "ada@example.com", name: str = "Ada") -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name, email) VALUES (:n, :e) RETURNING id"),
        {"n": name, "e": email},
    )
    return str(row.scalar_one())


async def _audit(db, action: str):
    res = await db.execute(
        text(
            "SELECT workspace_id::text AS workspace_id, target_kind, target_id, actor "
            "FROM admin_actions WHERE action = :a ORDER BY workspace_id"
        ),
        {"a": action},
    )
    return res.mappings().all()


async def test_disable_blocks_session_and_pats_and_audits_each_workspace(db_session) -> None:
    uid = await _user(db_session)
    other_ws = await create_workspace(db_session, name="Other", slug="other")
    await add_member(db_session, workspace_id=DEFAULT_WORKSPACE_ID, user_id=uid, role="owner")
    await add_member(db_session, workspace_id=other_ws, user_id=uid, role="member")
    session_token = await create_session(db_session, CFG, user_id=uid, user_agent=None, ip=None)
    pat = await mint_pat(db_session, user_id=uid, workspace_id=other_ws)
    await db_session.commit()

    result = await user_cli.set_user_lock(db_session, "ADA@example.com", disabled=True)
    await db_session.commit()

    assert result.user_id == uid
    assert result.changed is True
    assert sorted(result.workspace_ids) == sorted([DEFAULT_WORKSPACE_ID, other_ws])
    assert await resolve_session(db_session, session_token) is None
    assert (await resolve_pat(db_session, pat)).state is PatState.INVALID
    rows = await _audit(db_session, "disable_user")
    assert sorted(r["workspace_id"] for r in rows) == sorted([DEFAULT_WORKSPACE_ID, other_ws])
    assert {r["target_kind"] for r in rows} == {"user"}
    assert {r["target_id"] for r in rows} == {uid}
    assert {r["actor"] for r in rows} == {user_cli.CLI_ACTOR}


async def test_enable_by_id_restores_session_and_pats(db_session) -> None:
    uid = await _user(db_session)
    await add_member(db_session, workspace_id=DEFAULT_WORKSPACE_ID, user_id=uid, role="member")
    session_token = await create_session(db_session, CFG, user_id=uid, user_agent=None, ip=None)
    pat = await mint_pat(db_session, user_id=uid, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    result = await user_cli.set_user_lock(db_session, uid.upper(), disabled=False)
    await db_session.commit()

    assert result.changed is True
    assert (await resolve_session(db_session, session_token)).id == uid
    assert (await resolve_pat(db_session, pat)).state is PatState.OK
    rows = await _audit(db_session, "enable_user")
    assert [r["workspace_id"] for r in rows] == [DEFAULT_WORKSPACE_ID]


async def test_disable_blocks_passkey_login(db_session) -> None:
    device = SoftWebauthnDevice()
    uid = await _register(db_session, device)

    await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()
    cid, _, response = await _assertion_for(db_session, device, CFG.origin)

    assert (
        await complete_authentication(db_session, CFG, challenge_id=cid, response=response) is None
    )


async def test_disable_is_idempotent_and_audits_once(db_session) -> None:
    uid = await _user(db_session)
    await add_member(db_session, workspace_id=DEFAULT_WORKSPACE_ID, user_id=uid, role="member")
    await db_session.commit()
    await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    again = await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    assert again.changed is False
    assert len(await _audit(db_session, "disable_user")) == 1


async def test_disable_without_memberships_only_logs(db_session, caplog) -> None:
    uid = await _user(db_session)
    await db_session.commit()

    with caplog.at_level(logging.INFO, logger="orcaster_server.cli.user"):
        result = await user_cli.set_user_lock(db_session, uid, disabled=True)
        await db_session.commit()

    assert result.workspace_ids == []
    assert await _audit(db_session, "disable_user") == []
    records = [r for r in caplog.records if r.name == "orcaster_server.cli.user"]
    assert len(records) == 1
    assert records[0].action == "disable_user"
    assert records[0].user_id == uid


async def test_unknown_user_is_refused(db_session) -> None:
    with pytest.raises(user_cli.UserLookupError, match="not found"):
        await user_cli.set_user_lock(db_session, "nobody@example.com", disabled=True)


async def test_ambiguous_email_is_refused(db_session) -> None:
    await _user(db_session, email="dup@example.com", name="One")
    await _user(db_session, email="DUP@example.com", name="Two")
    await db_session.commit()

    with pytest.raises(user_cli.UserLookupError, match="ambiguous"):
        await user_cli.set_user_lock(db_session, "dup@example.com", disabled=True)


def test_parse_args() -> None:
    args = user_cli.parse_args(["disable", "ada@example.com"])
    assert (args.command, args.user) == ("disable", "ada@example.com")
    with pytest.raises(SystemExit):
        user_cli.parse_args(["delete", "ada@example.com"])
