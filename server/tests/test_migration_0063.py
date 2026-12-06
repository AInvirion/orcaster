"""Share link provenance survives an upgrade from 0062."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from orcaster_server.workspaces.constants import DEFAULT_WORKSPACE_ID
from tests.conftest import _alembic

_PREV = "0062_workspace_member_disable"
_MIGRATION = "0063_share_token_creator"


@pytest.mark.asyncio
async def test_share_token_creator_backfilled_from_mint_audit(
    migrated_db_url, clean_db_for_downgrade
) -> None:
    down = _alembic(["downgrade", _PREV], migrated_db_url)
    assert down.returncode == 0, down.stderr
    engine = create_async_engine(migrated_db_url)
    try:
        async with engine.begin() as conn:
            creator_id = (
                await conn.execute(
                    text("INSERT INTO users (display_name) VALUES ('Old Owner') RETURNING id")
                )
            ).scalar_one()
            audited_id = (
                await conn.execute(
                    text(
                        "INSERT INTO workspace_share_token (workspace_id, token_hash) "
                        "VALUES (:ws, 'audited') RETURNING id::text"
                    ),
                    {"ws": DEFAULT_WORKSPACE_ID},
                )
            ).scalar_one()
            await conn.execute(
                text(
                    "INSERT INTO workspace_share_token (workspace_id, token_hash) "
                    "VALUES (:ws, 'unaudited')"
                ),
                {"ws": DEFAULT_WORKSPACE_ID},
            )
            await conn.execute(
                text(
                    "INSERT INTO admin_actions "
                    "(workspace_id, action, target_kind, target_id, actor) "
                    "VALUES (:ws, 'mint_share_token', 'share_token', :id, :actor)"
                ),
                {"ws": DEFAULT_WORKSPACE_ID, "id": audited_id, "actor": str(creator_id)},
            )

        up = _alembic(["upgrade", _MIGRATION], migrated_db_url)
        assert up.returncode == 0, up.stderr
        async with engine.connect() as conn:
            rows = await conn.execute(
                text("SELECT token_hash, created_by_user_id FROM workspace_share_token")
            )
            assert dict(rows.tuples().all()) == {"audited": creator_id, "unaudited": None}

        down = _alembic(["downgrade", _PREV], migrated_db_url)
        assert down.returncode == 0, down.stderr
        async with engine.connect() as conn:
            assert (
                await conn.execute(text("SELECT count(*) FROM workspace_share_token"))
            ).scalar_one() == 2
    finally:
        await engine.dispose()
        up = _alembic(["upgrade", "head"], migrated_db_url)
        assert up.returncode == 0, up.stderr
