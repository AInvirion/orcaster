"""Shared passkey test helpers: soft-authenticator glue and a registered user.

`register` and `assertion_for` take the `AuthConfig` to use, so a test that
logs in through the app registers with the app's config (`_auth.config`), not
with the fixed `CFG` of the service-level tests.
"""

import base64
import json

from sqlalchemy import text

from orcaster_server.auth.config import AuthConfig
from orcaster_server.auth.service.passkey import (
    begin_authentication,
    begin_registration,
    complete_registration,
)
from tests.soft_webauthn_device import SoftWebauthnDevice

CFG = AuthConfig(rp_id="localhost", rp_name="Test", origin="https://localhost")


def _b64url(x: bytes) -> str:
    return base64.urlsafe_b64encode(x).decode().rstrip("=")


def _b64url_to_bytes(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def to_soft_create_options(options: dict) -> dict:
    """Adapt the py_webauthn JSON to the shape SoftWebauthnDevice consumes."""
    opts = dict(options)
    opts["challenge"] = _b64url_to_bytes(options["challenge"])
    opts["user"] = dict(options["user"])
    opts["user"]["id"] = _b64url_to_bytes(options["user"]["id"])
    return opts


def to_soft_get_options(options: dict) -> dict:
    opts = dict(options)
    opts["challenge"] = _b64url_to_bytes(options["challenge"])
    return opts


def attestation_to_json(att: dict) -> str:
    """Serialize the SoftWebauthnDevice attestation to the JSON py_webauthn expects."""
    return json.dumps(
        {
            "id": _b64url(att["rawId"]),
            "rawId": _b64url(att["rawId"]),
            "type": att["type"],
            "response": {
                "clientDataJSON": _b64url(att["response"]["clientDataJSON"]),
                "attestationObject": _b64url(att["response"]["attestationObject"]),
            },
            "clientExtensionResults": {},
        }
    )


def assertion_to_json(ass: dict) -> str:
    user_handle = ass["response"]["userHandle"]
    return json.dumps(
        {
            "id": _b64url(ass["rawId"]),
            "rawId": _b64url(ass["rawId"]),
            "type": ass["type"],
            "response": {
                "clientDataJSON": _b64url(ass["response"]["clientDataJSON"]),
                "authenticatorData": _b64url(ass["response"]["authenticatorData"]),
                "signature": _b64url(ass["response"]["signature"]),
                "userHandle": _b64url(user_handle) if user_handle is not None else None,
            },
            "clientExtensionResults": {},
        }
    )


async def register(db_session, device: SoftWebauthnDevice, config: AuthConfig) -> str:
    """Create a user and register `device` for it with `config`; returns the user id."""
    row = await db_session.execute(
        text("INSERT INTO users (display_name) VALUES ('Ada') RETURNING id")
    )
    uid = str(row.scalar_one())
    await db_session.commit()
    opts_json, cid = await begin_registration(db_session, config, user_id=uid, user_name="Ada")
    await db_session.commit()
    att = device.create({"publicKey": to_soft_create_options(json.loads(opts_json))}, config.origin)
    await complete_registration(
        db_session,
        config,
        challenge_id=cid,
        user_id=uid,
        response=attestation_to_json(att),
        label=None,
    )
    await db_session.commit()
    return uid


async def assertion_for(db_session, device: SoftWebauthnDevice, origin: str, config: AuthConfig):
    """Start a ceremony with `config` and sign the assertion with the given origin.

    `config` is required, as in `register`: a test that logs in over HTTP must
    pass the app's config (`_auth.config`), not `CFG`.
    """
    opts_json, cid = await begin_authentication(db_session, config)
    await db_session.commit()
    options = json.loads(opts_json)
    assertion = device.get({"publicKey": to_soft_get_options(options)}, origin)
    return cid, options["challenge"], assertion_to_json(assertion)
