from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig, hash_token
from orcaster_server.auth.models import Invitation
from orcaster_server.auth.service.invitation import (
    InvitationState,
    consume_invitation,
    create_invitation,
    invitation_state,
    is_expired,
    peek_invitation,
    revoke_invitation,
)

CFG = AuthConfig(rp_id="t", rp_name="T", origin="http://t", invitation_ttl_seconds=3600)


async def _make_user(db_session) -> str:
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Inviter') RETURNING id")
    )
    uid = str(row.scalar_one())
    await db_session.commit()
    return uid


@pytest.mark.asyncio
async def test_create_then_peek_returns_payload(db_session):
    inviter = await _make_user(db_session)
    token = await create_invitation(
        db_session,
        CFG,
        payload={"workspace_id": "ws1"},
        label="x@y.cl",
        created_by_user_id=inviter,
    )
    await db_session.commit()
    inv = await peek_invitation(db_session, token)
    assert inv is not None
    assert inv.payload == {"workspace_id": "ws1"}


@pytest.mark.asyncio
async def test_peek_unknown_returns_none(db_session):
    assert await peek_invitation(db_session, "nope") is None


@pytest.mark.asyncio
async def test_consume_marks_accepted_and_is_single_use(db_session):
    acceptor = await _make_user(db_session)
    token = await create_invitation(
        db_session, CFG, payload={}, label=None, created_by_user_id=None
    )
    await db_session.commit()
    state1, inv = await consume_invitation(db_session, token, user_id=acceptor)
    await db_session.commit()
    assert state1 == InvitationState.OK
    assert inv.accepted_by_user_id == acceptor
    state2, _ = await consume_invitation(db_session, token, user_id=acceptor)
    assert state2 == InvitationState.ALREADY_ACCEPTED


@pytest.mark.asyncio
async def test_consume_rejects_revoked(db_session):
    acceptor = await _make_user(db_session)
    token = await create_invitation(
        db_session, CFG, payload={}, label=None, created_by_user_id=None
    )
    await db_session.commit()
    await revoke_invitation(db_session, token)
    await db_session.commit()
    state, _ = await consume_invitation(db_session, token, user_id=acceptor)
    assert state == InvitationState.REVOKED


@pytest.mark.asyncio
async def test_consume_rejects_expired(db_session):
    acceptor = await _make_user(db_session)
    token = await create_invitation(
        db_session, CFG, payload={}, label=None, created_by_user_id=None
    )
    await db_session.execute(
        text("UPDATE invitations SET expires_at = :e"),
        {"e": datetime.now(UTC) - timedelta(seconds=1)},
    )
    await db_session.commit()
    state, _ = await consume_invitation(db_session, token, user_id=acceptor)
    assert state == InvitationState.EXPIRED


def test_is_expired_handles_infinity_boundaries_and_naive_datetimes():
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)

    def _inv(expires_at: datetime) -> Invitation:
        return Invitation(token_hash="h", payload={}, expires_at=expires_at)

    # PostgreSQL infinity / -infinity decoded by asyncpg as naive datetime.max / datetime.min
    assert is_expired(_inv(datetime.max), now) is False
    assert is_expired(_inv(datetime.min), now) is True

    # Timezone-aware finite timestamps
    assert is_expired(_inv(now + timedelta(seconds=1)), now) is False
    assert is_expired(_inv(now - timedelta(seconds=1)), now) is True

    # Exact boundary (`expires_at <= now`)
    assert is_expired(_inv(now), now) is True
    assert is_expired(_inv(now.astimezone(timezone(timedelta(hours=2)))), now) is True

    # Non-UTC timezone-aware `now` and `expires_at`
    plus_five = timezone(timedelta(hours=5))
    assert is_expired(_inv(datetime(2026, 6, 15, 17, 0, 1, tzinfo=plus_five)), now) is False
    assert is_expired(_inv(datetime(2026, 6, 15, 17, 0, 0, tzinfo=plus_five)), now) is True
    assert is_expired(_inv(datetime.max), now.astimezone(plus_five)) is False
    assert is_expired(_inv(datetime.min), now.astimezone(plus_five)) is True

    # Timezone-naive finite timestamps treated as UTC
    assert is_expired(_inv(datetime(2026, 6, 15, 12, 0, 1)), now) is False
    assert is_expired(_inv(datetime(2026, 6, 15, 12, 0, 0)), now) is True
    assert is_expired(_inv(datetime(2026, 6, 15, 11, 59, 59)), now) is True
    assert (
        is_expired(_inv(datetime(2026, 6, 15, 11, 59, 59)), datetime(2026, 6, 15, 12, 0, 0)) is True
    )


@pytest.mark.asyncio
async def test_invitation_state_and_consume_with_postgres_infinity(db_session):
    acceptor = await _make_user(db_session)

    # Positive infinity: never expires
    live_token = await create_invitation(
        db_session, CFG, payload={}, label=None, created_by_user_id=None
    )
    await db_session.execute(
        text("UPDATE invitations SET expires_at = 'infinity'::timestamptz WHERE token_hash = :h"),
        {"h": hash_token(live_token)},
    )
    await db_session.commit()
    live_inv = await peek_invitation(db_session, live_token)
    assert live_inv is not None
    assert invitation_state(live_inv) == InvitationState.OK
    state_ok, accepted_inv = await consume_invitation(db_session, live_token, user_id=acceptor)
    await db_session.commit()
    assert state_ok == InvitationState.OK
    assert accepted_inv is not None
    assert accepted_inv.accepted_by_user_id == acceptor

    # Negative infinity: always expired
    dead_token = await create_invitation(
        db_session, CFG, payload={}, label=None, created_by_user_id=None
    )
    await db_session.execute(
        text("UPDATE invitations SET expires_at = '-infinity'::timestamptz WHERE token_hash = :h"),
        {"h": hash_token(dead_token)},
    )
    await db_session.commit()
    dead_inv = await peek_invitation(db_session, dead_token)
    assert dead_inv is not None
    assert invitation_state(dead_inv) == InvitationState.EXPIRED
    state_exp, _ = await consume_invitation(db_session, dead_token, user_id=acceptor)
    assert state_exp == InvitationState.EXPIRED
