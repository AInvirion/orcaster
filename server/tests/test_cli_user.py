"""Host CLI `orcaster-user`: instance-wide account lock (issue #97).

`disable` sets `users.disabled_at`, which blocks the session, the passkey login
and every PAT of the user in every workspace; `enable` clears it. Each change is
audited with one `admin_actions` row per workspace the user belongs to; without
memberships only a structured log line is written. `disable` is refused when it
would leave a workspace without an enabled owner, unless `--force`.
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
    # Another enabled owner, so the last-owner rule allows the disable.
    ben = await _user(db_session, email="ben@example.com", name="Ben")
    await add_member(db_session, workspace_id=DEFAULT_WORKSPACE_ID, user_id=ben, role="owner")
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


# --- last enabled owner -------------------------------------------------------


async def _owner_of(db, uid: str, name: str) -> str:
    ws = await create_workspace(db, name=name, slug=name.lower())
    await add_member(db, workspace_id=ws, user_id=uid, role="owner")
    return ws


async def test_disable_of_the_last_enabled_owner_is_refused_and_names_the_workspaces(
    db_session,
) -> None:
    uid = await _user(db_session)
    alpha = await _owner_of(db_session, uid, "Alpha")
    beta = await _owner_of(db_session, uid, "Beta")
    shared = await _owner_of(db_session, uid, "Shared")
    ben = await _user(db_session, email="ben@example.com", name="Ben")
    await add_member(db_session, workspace_id=shared, user_id=ben, role="owner")
    # Beta's other owner cannot act: membership disabled, or account disabled.
    cara = await _user(db_session, email="cara@example.com", name="Cara")
    dan = await _user(db_session, email="dan@example.com", name="Dan")
    await add_member(db_session, workspace_id=beta, user_id=cara, role="owner")
    await add_member(db_session, workspace_id=beta, user_id=dan, role="owner")
    await db_session.execute(
        text("UPDATE workspace_members SET disabled_at = now() WHERE user_id = :u"), {"u": cara}
    )
    await db_session.execute(text("UPDATE users SET disabled_at = now() WHERE id = :u"), {"u": dan})
    await db_session.commit()

    with pytest.raises(user_cli.LastOwnerError) as exc:
        await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.rollback()

    assert sorted((w.workspace_id, w.name) for w in exc.value.workspaces) == sorted(
        [(alpha, "Alpha"), (beta, "Beta")]
    )
    disabled_at = await db_session.execute(
        text("SELECT disabled_at FROM users WHERE id = :u"), {"u": uid}
    )
    assert disabled_at.scalar_one() is None
    assert await _audit(db_session, "disable_user") == []


async def test_disable_of_a_member_or_a_disabled_owner_is_not_guarded(db_session) -> None:
    uid = await _user(db_session)
    owner = await _user(db_session, email="ben@example.com", name="Ben")
    alpha = await _owner_of(db_session, owner, "Alpha")
    beta = await _owner_of(db_session, owner, "Beta")
    await add_member(db_session, workspace_id=alpha, user_id=uid, role="member")
    await add_member(db_session, workspace_id=beta, user_id=uid, role="owner")
    await db_session.execute(
        text("UPDATE workspace_members SET disabled_at = now() WHERE user_id = :u"), {"u": owner}
    )
    await db_session.execute(
        text(
            "UPDATE workspace_members SET disabled_at = now() "
            "WHERE user_id = :u AND workspace_id = :w"
        ),
        {"u": uid, "w": beta},
    )
    await db_session.commit()

    result = await user_cli.set_user_lock(db_session, uid, disabled=True)
    await db_session.commit()

    assert result.changed is True
    assert result.orphaned_workspaces == []


async def test_force_disables_the_last_owner_and_records_it(db_session) -> None:
    uid = await _user(db_session)
    alpha = await _owner_of(db_session, uid, "Alpha")
    await db_session.commit()

    result = await user_cli.set_user_lock(db_session, uid, disabled=True, force=True)
    await db_session.commit()

    assert result.changed is True
    assert [(w.workspace_id, w.name) for w in result.orphaned_workspaces] == [(alpha, "Alpha")]
    res = await db_session.execute(
        text("SELECT payload FROM admin_actions WHERE action = 'disable_user'")
    )
    assert res.scalar_one()["force"] is True


async def test_last_owner_disable_waits_for_a_concurrent_demote_of_the_other_owner(
    db_session,
) -> None:
    """Ben demotes himself while the host disables Ada. The demote counted Ada as
    an enabled owner under `FOR SHARE` on her `users` row: the CLI update waits
    for it, then sees Ben as a member and refuses."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from orcaster_server.workspaces.members import change_member_role

    ada = await _user(db_session)
    alpha = await _owner_of(db_session, ada, "Alpha")
    ben = await _user(db_session, email="ben@example.com", name="Ben")
    await add_member(db_session, workspace_id=alpha, user_id=ben, role="owner")
    await db_session.commit()

    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as first, maker() as second:
        await change_member_role(
            first, workspace_id=alpha, user_id=ben, role="member", actor_user_id=ben
        )
        blocked = asyncio.create_task(user_cli.set_user_lock(second, ada, disabled=True))
        await asyncio.sleep(0.3)
        assert not blocked.done(), "the account update must wait for the demote"

        await first.commit()
        with pytest.raises(user_cli.LastOwnerError):
            await asyncio.wait_for(blocked, timeout=5)
        await second.rollback()


async def test_amain_refuses_with_a_non_zero_exit_and_lists_the_workspaces(
    db_session, monkeypatch
) -> None:
    uid = await _user(db_session)
    alpha = await _owner_of(db_session, uid, "Alpha")
    await db_session.commit()
    monkeypatch.setattr(
        user_cli.settings,
        "database_url",
        str(db_session.bind.url.render_as_string(hide_password=False)),
    )

    with pytest.raises(SystemExit) as exc:
        await user_cli.amain(["disable", uid])

    message = str(exc.value.code)
    assert "nothing changed" in message
    assert f"{alpha} (Alpha)" in message
    assert "--force" in message
    res = await db_session.execute(text("SELECT disabled_at FROM users WHERE id = :u"), {"u": uid})
    assert res.scalar_one() is None


def test_parse_args_force() -> None:
    args = user_cli.parse_args(["disable", "--force", "ada@example.com"])
    assert args.force is True
    assert user_cli.parse_args(["disable", "ada@example.com"]).force is False
    with pytest.raises(SystemExit):
        user_cli.parse_args(["enable", "--force", "ada@example.com"])
