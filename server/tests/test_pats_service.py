"""Tests for the Personal Access Token service.

They cover the contract of `orcaster_server/pats/service.py`:
- mint: plaintext token with the `orcaster_pat_` prefix, only the hash in the DB.
- resolve: dynamic role against `workspace_members`; invalid/non-member states;
  best-effort `last_used_at`.
- list/revoke/delete: role-asymmetric policy (mirrors enrollment).

They use the `db_session` fixture (no HTTP). The `Default` workspace is already seeded.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from orcaster_server.auth.config import hash_token
from orcaster_server.auth.rate_limit import KeyedBoundedWarning
from orcaster_server.pats import service as pats_service
from orcaster_server.pats.service import (
    PAT_TOKEN_PREFIX,
    PatState,
    delete_pat_by_id,
    list_pats,
    mint_pat,
    resolve_pat,
    revoke_pat_by_id,
)
from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from orcaster_server.workspaces.service import add_member

pytestmark = pytest.mark.asyncio


async def _make_user(db, display_name: str = "Member") -> str:
    row = await db.execute(
        text("INSERT INTO users (display_name) VALUES (:n) RETURNING id"),
        {"n": display_name},
    )
    return str(row.scalar_one())


async def _make_member(db, *, role: str = "member", display_name: str = "Member") -> str:
    user_id = await _make_user(db, display_name)
    await add_member(db, workspace_id=DEFAULT_WORKSPACE_ID, user_id=user_id, role=role)
    return user_id


async def _set_disabled(db, user_id: str, disabled: bool) -> None:
    """Disables (`disabled_at = now()`) or re-enables (`NULL`) the user and commits."""
    await db.execute(
        text("UPDATE users SET disabled_at = :d WHERE id = :u"),
        {"d": datetime.now(UTC) if disabled else None, "u": user_id},
    )
    await db.commit()


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def disabled_warning(monkeypatch):
    """Replaces the module's bounded WARNING with one using a controlled clock."""
    clock = _FakeClock()
    warn = KeyedBoundedWarning(
        pats_service.logger,
        pats_service._DISABLED_WARNING_TEMPLATE,
        interval=pats_service.DISABLED_WARNING_INTERVAL_S,
        max_keys=pats_service.DISABLED_WARNING_MAX_PATS,
        clock=clock,
    )
    monkeypatch.setattr(pats_service, "_disabled_warning", warn)
    yield clock, warn
    warn.reset()


def test_new_token_has_orcaster_prefix():
    from orcaster_server.pats.service import generate_pat_token

    assert PAT_TOKEN_PREFIX == "orcaster_pat_"
    assert generate_pat_token().startswith("orcaster_pat_")


# --- mint -----------------------------------------------------------------


async def test_mint_returns_prefixed_token_and_persists_only_hash(db_session):
    user_id = await _make_member(db_session, role="owner")
    token = await mint_pat(
        db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID, label="laptop"
    )
    await db_session.commit()

    assert token.startswith(PAT_TOKEN_PREFIX)
    # Only the hash lives in the DB, never the plaintext token.
    row = await db_session.execute(
        text("SELECT token_hash, label, expires_at FROM personal_access_tokens")
    )
    stored = row.one()
    assert stored.token_hash == hash_token(token)
    assert stored.token_hash != token
    assert stored.label == "laptop"
    assert stored.expires_at is None  # no expiry by default


async def test_mint_with_expiry_persists_expires_at(db_session):
    user_id = await _make_member(db_session, role="owner")
    exp = datetime.now(UTC) + timedelta(days=30)
    await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID, expires_at=exp)
    await db_session.commit()
    row = await db_session.execute(text("SELECT expires_at FROM personal_access_tokens"))
    assert row.scalar_one() is not None


# --- resolve --------------------------------------------------------------


async def test_resolve_ok_returns_user_workspace_and_dynamic_role(db_session):
    user_id = await _make_member(db_session, role="owner")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()

    res = await resolve_pat(db_session, token)
    assert res.state is PatState.OK
    assert res.user_id == user_id
    assert res.workspace_id == DEFAULT_WORKSPACE_ID
    assert res.role == "owner"


async def test_resolve_unknown_token_is_invalid(db_session):
    res = await resolve_pat(db_session, "orcaster_pat_does-not-exist")
    assert res.state is PatState.INVALID


async def test_resolve_garbage_without_prefix_is_invalid(db_session):
    res = await resolve_pat(db_session, "not-a-pat")
    assert res.state is PatState.INVALID


async def test_resolve_unsupported_legacy_prefix_has_its_own_state(db_session):
    """The unsupported legacy prefix is rejected with a distinct state, so the
    caller can say why; it is never resolved against the database."""
    res = await resolve_pat(db_session, "taskor_pat_does-not-exist")
    assert res.state is PatState.LEGACY_PREFIX
    assert res.user_id is None


async def test_resolve_revoked_is_invalid(db_session):
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await db_session.execute(text("UPDATE personal_access_tokens SET revoked_at = now()"))
    await db_session.commit()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.INVALID


async def test_resolve_expired_is_invalid(db_session):
    user_id = await _make_member(db_session, role="member")
    past = datetime.now(UTC) - timedelta(seconds=1)
    token = await mint_pat(
        db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID, expires_at=past
    )
    await db_session.commit()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.INVALID


@pytest.mark.parametrize("state", ["revoked", "expired"])
async def test_resolve_revoked_or_expired_pat_of_disabled_user_writes_no_line(
    db_session, disabled_warning, caplog, state
):
    # Revoked and expired are checked before the owner: such a PAT of a
    # disabled user is a plain INVALID and writes no disabled-user line.
    user_id = await _make_member(db_session, role="member")
    expires_at = datetime.now(UTC) - timedelta(seconds=1) if state == "expired" else None
    token = await mint_pat(
        db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID, expires_at=expires_at
    )
    await db_session.commit()
    if state == "revoked":
        await db_session.execute(text("UPDATE personal_access_tokens SET revoked_at = now()"))
        await db_session.commit()
    await _set_disabled(db_session, user_id, True)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        assert (await resolve_pat(db_session, token)).state is PatState.INVALID
    assert not [r for r in caplog.records if r.name == "orcaster_server.pats.service"]


async def test_resolve_non_member_is_forbidden(db_session):
    # User with a PAT but no current membership (removed from the workspace).
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await db_session.execute(
        text("DELETE FROM workspace_members WHERE user_id = :u"), {"u": user_id}
    )
    await db_session.commit()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.NOT_MEMBER


@pytest.mark.parametrize("role", ["owner", "member"])
async def test_resolve_disabled_owner_is_invalid_and_leaves_pat_untouched(db_session, role):
    # A disabled owner invalidates the PAT whatever its role; the rejection does not
    # write anything (it neither revokes the token nor overwrites `last_used_at`).
    user_id = await _make_member(db_session, role=role)
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await _set_disabled(db_session, user_id, True)

    res = await resolve_pat(db_session, token)
    assert res.state is PatState.INVALID
    assert res.user_id is None and res.workspace_id is None and res.role is None

    await db_session.commit()
    row = (
        await db_session.execute(
            text("SELECT revoked_at, last_used_at FROM personal_access_tokens")
        )
    ).one()
    assert row.revoked_at is None
    assert row.last_used_at is None


async def test_resolve_disabled_owner_logs_one_bounded_warning_per_window(
    db_session, disabled_warning, caplog
):
    # A client using the PAT of a disabled user does not produce one line
    # per request: one per (PAT id) and window, and the suppressed count goes out in the
    # next one. Both ids, never the token.
    clock, _ = disabled_warning
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    pat_id = str(
        (await db_session.execute(text("SELECT id FROM personal_access_tokens"))).scalar_one()
    )
    await _set_disabled(db_session, user_id, True)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        for _ in range(50):
            assert (await resolve_pat(db_session, token)).state is PatState.INVALID
        first = [r for r in caplog.records if r.name == "orcaster_server.pats.service"]
        assert len(first) == 1
        msg = first[0].getMessage()
        assert user_id in msg and pat_id in msg
        assert token not in msg and hash_token(token) not in msg
        assert "; 1 request(s) since the last line" in msg

        # Within the window nothing more is emitted, even as requests keep arriving.
        clock.now += pats_service.DISABLED_WARNING_INTERVAL_S - 1
        await resolve_pat(db_session, token)
        assert len([r for r in caplog.records if r.name == "orcaster_server.pats.service"]) == 1

        # Once the window closes, the next request emits the suppressed count
        # (49 earlier + the one at the window boundary + this one = 51).
        clock.now += 2
        await resolve_pat(db_session, token)
    lines = [r.getMessage() for r in caplog.records if r.name == "orcaster_server.pats.service"]
    assert len(lines) == 2
    assert "; 51 request(s) since the last line" in lines[1]
    assert user_id in lines[1] and pat_id in lines[1] and token not in lines[1]


async def test_resolve_disabled_owner_warning_is_per_pat(db_session, disabled_warning, caplog):
    # The window is per PAT id: two tokens of the same disabled user
    # yield one line each (the operator sees how many clients are still in use).
    user_id = await _make_member(db_session, role="member")
    t1 = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    t2 = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await _set_disabled(db_session, user_id, True)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        for _ in range(5):
            await resolve_pat(db_session, t1)
            await resolve_pat(db_session, t2)
    lines = [r.getMessage() for r in caplog.records if r.name == "orcaster_server.pats.service"]
    assert len(lines) == 2
    assert len({line for line in lines}) == 2  # distinct PAT ids


async def test_resolve_disabled_owner_warning_state_is_bounded(
    db_session, disabled_warning, caplog, monkeypatch
):
    # The bounded WARNING's memory has a cap of distinct PATs (LRU).
    clock, _ = disabled_warning
    small = KeyedBoundedWarning(
        pats_service.logger,
        pats_service._DISABLED_WARNING_TEMPLATE,
        interval=pats_service.DISABLED_WARNING_INTERVAL_S,
        max_keys=2,
        clock=clock,
    )
    monkeypatch.setattr(pats_service, "_disabled_warning", small)
    user_id = await _make_member(db_session, role="member")
    tokens = [
        await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
        for _ in range(5)
    ]
    await db_session.commit()
    await _set_disabled(db_session, user_id, True)

    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        for token in tokens:
            await resolve_pat(db_session, token)
            assert len(small._entries) <= 2
    small.reset()


async def test_disabled_warning_above_the_pat_cap_evicts_and_relogs(disabled_warning, caplog):
    # Accepted behavior (#54): memory stays at DISABLED_WARNING_MAX_PATS keys; above
    # that the least recent PAT is evicted and its pending count is flushed, and a
    # PAT that comes back after eviction opens a new window and logs at once. The
    # per-token 5-minute bound therefore holds only with at most 1024 PATs tracked.
    _, warn = disabled_warning
    cap = pats_service.DISABLED_WARNING_MAX_PATS
    assert cap == 1024

    def hit(i: int) -> None:
        # Same call shape as resolve_pat: key and args are server ids.
        warn.hit(f"pat-{i}", f"user-{i}", f"pat-{i}")

    def lines() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.name == "orcaster_server.pats.service"]

    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        hit(0)  # first line of pat-0
        hit(0)  # same window: suppressed, pending 1
        for i in range(1, cap):
            hit(i)
        assert len(warn._entries) == cap
        assert len(lines()) == cap  # one line per PAT, pat-0's second hit pending

        caplog.clear()
        hit(cap)  # PAT number 1025: evicts pat-0 (least recent) and flushes it
        assert len(warn._entries) == cap
        assert "pat-0" not in warn._entries
        assert lines() == [
            "PAT rejected: user user-0 is disabled (pat pat-0); 1 request(s) since the last line",
            f"PAT rejected: user user-{cap} is disabled (pat pat-{cap}); "
            "1 request(s) since the last line",
        ]

        caplog.clear()
        hit(0)  # returns within the old window: new window, logs at once
        assert len(warn._entries) == cap
        assert "pat-1" not in warn._entries  # evicted with nothing pending: no line
        assert lines() == [
            "PAT rejected: user user-0 is disabled (pat pat-0); 1 request(s) since the last line"
        ]


async def test_resolve_enabled_owner_and_unknown_pat_write_no_warning(
    db_session, disabled_warning, caplog
):
    # Only the rejection for a disabled owner writes the line.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    with caplog.at_level(logging.WARNING, logger="orcaster_server.pats.service"):
        assert (await resolve_pat(db_session, token)).state is PatState.OK
        assert (await resolve_pat(db_session, PAT_TOKEN_PREFIX + "nope")).state is PatState.INVALID
    assert not [r for r in caplog.records if r.name == "orcaster_server.pats.service"]


async def test_resolve_disabled_non_member_is_invalid_not_forbidden(db_session):
    # The disabled-user check goes BEFORE the membership one. A disabled owner
    # who is also no longer a member gets INVALID (generic 401), not
    # NOT_MEMBER (403); the same case with an enabled user is still NOT_MEMBER.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await db_session.execute(
        text("DELETE FROM workspace_members WHERE user_id = :u"), {"u": user_id}
    )
    await db_session.commit()

    await _set_disabled(db_session, user_id, True)
    assert (await resolve_pat(db_session, token)).state is PatState.INVALID

    await _set_disabled(db_session, user_id, False)
    assert (await resolve_pat(db_session, token)).state is PatState.NOT_MEMBER


async def test_resolve_reenabled_user_restores_pat_and_sets_last_used_at(db_session):
    # Disabling leaves no trace on the PAT, so when the user is re-enabled
    # the same token resolves OK and only then is `last_used_at` recorded.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()

    await _set_disabled(db_session, user_id, True)
    assert (await resolve_pat(db_session, token)).state is PatState.INVALID

    await _set_disabled(db_session, user_id, False)
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.OK
    assert res.user_id == user_id
    assert res.token_last_used_at is None  # no previous use (the rejection did not write it)
    await db_session.commit()
    row = await db_session.execute(text("SELECT last_used_at FROM personal_access_tokens"))
    assert row.scalar_one() is not None


async def test_resolve_reflects_role_demotion_dynamically(db_session):
    # The role is not frozen; lowering owner->member shows up instantly.
    user_id = await _make_member(db_session, role="owner")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await db_session.execute(
        text("UPDATE workspace_members SET role = 'member' WHERE user_id = :u"),
        {"u": user_id},
    )
    await db_session.commit()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.OK
    assert res.role == "member"


async def test_resolve_updates_last_used_at(db_session):
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.OK
    await db_session.commit()
    row = await db_session.execute(text("SELECT last_used_at FROM personal_access_tokens"))
    assert row.scalar_one() is not None


# --- list / revoke / delete (role asymmetry) ------------------------------


async def test_list_member_sees_only_own_owner_sees_all(db_session):
    owner_id = await _make_member(db_session, role="owner", display_name="Owner")
    member_id = await _make_member(db_session, role="member", display_name="Member")
    await mint_pat(db_session, user_id=owner_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await mint_pat(db_session, user_id=member_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()

    # Member: filters by their user_id -> sees only their own.
    member_view = await list_pats(db_session, DEFAULT_WORKSPACE_ID, user_id=member_id)
    assert len(member_view) == 1
    assert member_view[0].user_id == member_id

    # Owner: no filter -> sees all of the workspace's.
    owner_view = await list_pats(db_session, DEFAULT_WORKSPACE_ID)
    assert len(owner_view) == 2


async def test_revoke_member_cannot_revoke_others(db_session):
    owner_id = await _make_member(db_session, role="owner", display_name="Owner")
    member_id = await _make_member(db_session, role="member", display_name="Member")
    await mint_pat(db_session, user_id=owner_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    pat_id = (await db_session.execute(text("SELECT id FROM personal_access_tokens"))).scalar_one()

    # Member tries to revoke the owner's PAT -> False (handler responds 404).
    ok = await revoke_pat_by_id(
        db_session,
        token_id=str(pat_id),
        workspace_id=DEFAULT_WORKSPACE_ID,
        user_id=member_id,
    )
    assert ok is False

    # Owner can revoke any in the workspace.
    ok_owner = await revoke_pat_by_id(
        db_session, token_id=str(pat_id), workspace_id=DEFAULT_WORKSPACE_ID
    )
    assert ok_owner is True


async def test_delete_only_revoked_pat(db_session):
    user_id = await _make_member(db_session, role="member")
    await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    pat_id = (await db_session.execute(text("SELECT id FROM personal_access_tokens"))).scalar_one()

    # Live PAT (not revoked, not expired) is NOT deletable -> False.
    assert (
        await delete_pat_by_id(
            db_session, token_id=str(pat_id), workspace_id=DEFAULT_WORKSPACE_ID, user_id=user_id
        )
        is False
    )

    # After revoking, it is deletable.
    await db_session.execute(text("UPDATE personal_access_tokens SET revoked_at = now()"))
    await db_session.commit()
    assert (
        await delete_pat_by_id(
            db_session, token_id=str(pat_id), workspace_id=DEFAULT_WORKSPACE_ID, user_id=user_id
        )
        is True
    )


# --- owner resolved with the token (issue #50) ----------------------------


class _StatementCounter:
    """Counts the SQL statements a session sends to the DB."""

    def __init__(self) -> None:
        self.statements: list[str] = []

    def __call__(self, conn, cursor, statement, *args):  # noqa: ARG002
        self.statements.append(statement)


@pytest.fixture
def statements(db_session):
    from sqlalchemy import event

    counter = _StatementCounter()
    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", counter)
    yield counter
    event.remove(engine, "before_cursor_execute", counter)


async def test_resolve_disabled_owner_is_rejected_by_a_single_statement(db_session, statements):
    # The token and its owner's disabled state come from one JOIN: rejecting
    # the PAT of a disabled user takes exactly one statement.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    await _set_disabled(db_session, user_id, True)

    await db_session.execute(text("SELECT 1"))  # connection already open: no setup queries
    statements.statements.clear()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.INVALID
    assert res.user is None
    assert len(statements.statements) == 1
    assert "FROM personal_access_tokens JOIN users" in statements.statements[0]


async def test_resolve_ok_returns_the_loaded_owner(db_session, statements):
    # Token+owner (1), membership (2), `last_used_at` (3): no separate user read.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()

    await db_session.execute(text("SELECT 1"))  # connection already open: no setup queries
    statements.statements.clear()
    res = await resolve_pat(db_session, token)
    assert res.state is PatState.OK
    assert res.user is not None
    assert str(res.user.id) == user_id
    assert res.user.disabled_at is None
    assert len(statements.statements) == 3


async def test_resolve_sees_disable_of_an_owner_already_in_the_session(db_session):
    # The owner loaded by a previous resolution sits in the identity map; a later
    # disable must still be seen (the JOIN refreshes it), and re-enabling restores it.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    assert (await resolve_pat(db_session, token)).state is PatState.OK
    await db_session.commit()

    await _set_disabled(db_session, user_id, True)
    assert (await resolve_pat(db_session, token)).state is PatState.INVALID
    await _set_disabled(db_session, user_id, False)
    assert (await resolve_pat(db_session, token)).state is PatState.OK


async def test_resolve_pat_without_owner_row_is_invalid(db_session):
    # A token whose owner row is gone (the FK normally cascades) gives the same
    # generic INVALID as an unknown token: the inner JOIN finds no row.
    user_id = await _make_member(db_session, role="member")
    token = await mint_pat(db_session, user_id=user_id, workspace_id=DEFAULT_WORKSPACE_ID)
    await db_session.commit()
    # Dropping the PAT -> users FK (inside a transaction rolled back below)
    # leaves the token behind without its owner, a state the FK otherwise
    # forbids. Table ownership is enough: no superuser needed (unlike
    # `DISABLE TRIGGER ALL`, which touches the system FK triggers).
    fk = (
        await db_session.execute(
            text(
                "SELECT conname FROM pg_constraint "
                "WHERE conrelid = 'personal_access_tokens'::regclass "
                "AND confrelid = 'users'::regclass AND contype = 'f'"
            )
        )
    ).scalar_one()
    await db_session.execute(text(f'ALTER TABLE personal_access_tokens DROP CONSTRAINT "{fk}"'))
    try:
        await db_session.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})
        left = await db_session.execute(text("SELECT count(*) FROM personal_access_tokens"))
        assert left.scalar_one() == 1
        res = await resolve_pat(db_session, token)
    finally:
        await db_session.rollback()
    assert res.state is PatState.INVALID
    assert res.user is None


# --- require_pat_workspace with resolve_pat patched -----------------------


class _NoQueryDb:
    """Fake session: counts commits and fails on any user lookup."""

    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> None:
        self.commits += 1

    async def get(self, *args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("require_pat_workspace must not query the user again")

    async def execute(self, *args, **kwargs):  # pragma: no cover - must not be reached
        raise AssertionError("require_pat_workspace must not query the user again")


def _bearer_request(token: str = "orcaster_pat_x"):
    from starlette.requests import Request

    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/tasks",
            "headers": [(b"authorization", f"Bearer {token}".encode())],
        }
    )


def _ok_resolution(user):
    from orcaster_server.pats.service import PatResolution

    return PatResolution(
        PatState.OK,
        user_id="u-1",
        workspace_id=DEFAULT_WORKSPACE_ID,
        role="member",
        user=user,
    )


@pytest.mark.parametrize("owner", ["disabled", "missing"])
async def test_require_pat_workspace_rejects_disabled_or_missing_owner(monkeypatch, owner):
    from fastapi import HTTPException

    from orcaster_server.auth.models import User
    from orcaster_server.pats import deps as pats_deps

    user = User(id="u-1", display_name="x", disabled_at=datetime.now(UTC))
    resolution = _ok_resolution(user if owner == "disabled" else None)

    async def fake_resolve(db, token):  # noqa: ARG001
        return resolution

    monkeypatch.setattr(pats_deps, "resolve_pat", fake_resolve)
    db = _NoQueryDb()
    with pytest.raises(HTTPException) as exc:
        await pats_deps.require_pat_workspace(_bearer_request(), db)
    # Same generic 401 as a revoked or expired token; `last_used_at` not committed.
    assert exc.value.status_code == 401
    assert exc.value.detail == "authentication required"
    assert exc.value.headers is None
    assert db.commits == 0


async def test_require_pat_workspace_reuses_the_loaded_user(monkeypatch):
    from orcaster_server.auth.models import User
    from orcaster_server.pats import deps as pats_deps

    user = User(id="u-1", display_name="x", disabled_at=None)

    async def fake_resolve(db, token):  # noqa: ARG001
        return _ok_resolution(user)

    monkeypatch.setattr(pats_deps, "resolve_pat", fake_resolve)
    db = _NoQueryDb()
    ctx = await pats_deps.require_pat_workspace(_bearer_request(), db)
    assert ctx.user is user
    assert ctx.role == "member"
    assert db.commits == 1


# --- require_pat_workspace against the production session factory --------


async def test_require_pat_workspace_user_is_readable_after_the_real_commit(app_client):
    # `require_pat_workspace` commits `last_used_at` and then hands out the owner
    # loaded by resolve_pat. That only works because the production session
    # factory (`orcaster_server.db`) uses `expire_on_commit=False`: with `True`,
    # reading these attributes would need lazy IO and fail in async code. (#175)
    from orcaster_server import db as app_db
    from orcaster_server.pats import deps as pats_deps
    from tests.conftest import mint_pat_via_app

    token, user_id = await mint_pat_via_app(role="member", display_name="Real Commit")
    sm = app_db.get_sessionmaker()
    assert sm is not None
    async with sm() as s:
        ctx = await pats_deps.require_pat_workspace(_bearer_request(token), s)
        assert str(ctx.user.id) == user_id
        assert ctx.user.display_name == "Real Commit"
        assert ctx.user.disabled_at is None
        assert ctx.role == "member"
    async with sm() as s:
        used = await s.execute(
            text("SELECT last_used_at FROM personal_access_tokens WHERE user_id = :u"),
            {"u": user_id},
        )
        assert used.scalar_one() is not None
