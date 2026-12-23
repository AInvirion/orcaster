"""Shared invitation acceptance test helpers: the register/join HTTP calls, a
pause inside the acceptance transaction and a probe of the row locks it waits on.

The acceptance routes run on the app's engine, so these helpers need the
`app_client` fixture (it calls `init_engine`).
"""

from __future__ import annotations

import asyncio

from sqlalchemy import text

from tests.auth.passkey_helpers import attestation_to_json, to_soft_create_options
from tests.soft_webauthn_device import SoftWebauthnDevice

WAIT = 5.0


def _sm():
    from orcaster_server import db as app_db

    return app_db.get_sessionmaker()


async def register_begin(client, token: str):
    """`POST /auth/accept/{token}/register/begin`; asserts a 200."""
    res = await client.post(f"/auth/accept/{token}/register/begin")
    assert res.status_code == 200, res.text
    return res


async def attest(client, begin_res) -> tuple[str, str]:
    """Valid attestation for the `begin_res` challenge; returns (body, cookie)."""
    from orcaster_server.main import _auth

    device = SoftWebauthnDevice()
    att = device.create(
        {"publicKey": to_soft_create_options(begin_res.json())}, _auth.config.origin
    )
    return attestation_to_json(att), client.cookies["webauthn_challenge"]


async def post_join(client, token: str, sess: str):
    """`POST /auth/accept/{token}/join` with the session token `sess`."""
    from orcaster_server.config import settings

    return await client.post(
        f"/auth/accept/{token}/join",
        headers={
            "HX-Request": "false",
            "Origin": settings.webauthn_origin,
            "Cookie": f"session={sess}",
        },
        follow_redirects=False,
    )


def pause_on_accepted(monkeypatch) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause the acceptance in the host callback, inside its open transaction
    (after the refusal check and the consumption, before the membership insert
    and the commit). Returns (paused, release)."""
    from orcaster_server.main import _auth

    paused, release = asyncio.Event(), asyncio.Event()
    real = _auth.config.on_invitation_accepted

    async def accepted_after_release(*args):
        paused.set()
        await release.wait()
        await real(*args)

    monkeypatch.setattr(_auth.config, "on_invitation_accepted", accepted_after_release)
    return paused, release


async def backend_pid(s) -> int:
    return (await s.execute(text("SELECT pg_backend_pid()"))).scalar_one()


async def _waiting_tuple_lock(pid: int) -> list[str]:
    """Relations on which backend `pid` holds a row (tuple) lock while it waits."""
    async with _sm()() as s:
        res = await s.execute(
            text(
                "SELECT relation::regclass::text FROM pg_locks "
                "WHERE pid = :p AND locktype = 'tuple'"
            ),
            {"p": pid},
        )
        return list(res.scalars())


async def wait_for_tuple_lock(pid: int) -> list[str]:
    """`_waiting_tuple_lock(pid)` once it is not empty, or `[]` after `WAIT` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT
    while True:
        rels = await _waiting_tuple_lock(pid)
        if rels or loop.time() > deadline:
            return rels
        await asyncio.sleep(0.05)


async def wait_for_workspace_waiter(*excluded_pids: int) -> None:
    """Return once a backend not in `excluded_pids` waits on a `workspaces` row
    lock (a tuple lock in `pg_locks`); fail after `WAIT` seconds.

    For a transaction that runs in the app's own DB session (an HTTP request),
    whose backend PID the test does not know. A backend that holds a row lock
    without waiting has no tuple lock.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + WAIT
    while True:
        async with _sm()() as s:
            res = await s.execute(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'tuple' "
                    "AND relation = 'workspaces'::regclass AND NOT (pid = ANY(:p))"
                ),
                {"p": list(excluded_pids)},
            )
            if res.scalar_one():
                return
        assert loop.time() < deadline, "no other backend waits on the workspace row"
        await asyncio.sleep(0.05)
