"""`TaskSecretsKeyring` wraps a `MultiFernet` instead of subclassing it.

cryptography 51 reimplemented Fernet in Rust and `MultiFernet` can no longer be
subclassed. The keyring holds one and delegates to it; these tests pin that it
behaves like a plain `MultiFernet` with the same keys, and that tokens written
by the previous implementation (a `MultiFernet` subclass, cryptography 50.0.2)
still decrypt.
"""

from __future__ import annotations

import base64

import pytest
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from orcaster_server.task_secrets.keyring import TaskSecretsKeyring, open_secret, seal_secret

# Fixed, non-secret test keys: bytes 0..31 (primary) and 32..63 (older key).
_KEY_A = base64.urlsafe_b64encode(bytes(range(32)))
_KEY_B = base64.urlsafe_b64encode(bytes(range(32, 64)))
_WS = "00000000-0000-0000-0000-000000000001"
_TS = 1700000000

# Produced by the previous `TaskSecretsKeyring([_KEY_A, _KEY_B])` (a
# `MultiFernet` subclass) on cryptography 50.0.2, with `encrypt_at_time(..., _TS)`.
_OLD_PRIMARY_TOKEN = (
    b"gAAAAABlU_EAnAoeKmxwIlPTHHMn6gtXsjhVkHOy2lONWaiFsjalbyd7HnR_5gx-5gqfeG4KH2JIS2gF"
    b"_bgFi89eYSbes1Oeiw=="
)
# `Fernet(_KEY_B).encrypt_at_time(b"old-key-secret", _TS)` on cryptography 50.0.2.
_OLD_SECONDARY_TOKEN = (
    b"gAAAAABlU_EAs8Zze7XxYe66gTCbyYK-aXdskqre2gKtCsJJcic0aG0gVX7CacUSxrGPVfuGJplGzEwH"
    b"nDgrbc-oKvmDXTtzNA=="
)
# `seal_secret(<previous keyring>, workspace_id=_WS, name="API_TOKEN",
# value="s3cret-value")` on cryptography 50.0.2.
_OLD_SEALED_TOKEN = (
    b"gAAAAABrGtUDFh9HDKVZ_GxkFu9ATHj8t9w6p8GTjT-v72M7uVIpX3YUsQURCrDylZDvs_J_oymtMqV2"
    b"cqJA3H7kVwBCNj-TAj7IfrB3sfS9Z28uObqCZxIJ7unVB95JzEk9v4ei5TdY3bRAxtjkoCBt_krnjosD"
    b"4VIgUG0LN9d8UBHdZTp3O6bEg1GxvuKzZbUDdbICuX4i"
)


def _pair() -> tuple[TaskSecretsKeyring, MultiFernet]:
    keys = [_KEY_A, _KEY_B]
    return TaskSecretsKeyring(keys), MultiFernet([Fernet(k) for k in keys])


def test_keyring_does_not_subclass_multifernet() -> None:
    ring, _ = _pair()
    assert not isinstance(ring, MultiFernet)
    assert MultiFernet not in type(ring).__mro__


def test_encrypt_matches_multifernet() -> None:
    ring, plain = _pair()
    assert plain.decrypt(ring.encrypt(b"value")) == b"value"
    assert ring.decrypt(plain.encrypt(b"value")) == b"value"
    # The primary alone opens what the keyring encrypts.
    assert Fernet(_KEY_A).decrypt(ring.encrypt(b"value")) == b"value"


def test_decrypt_with_ttl_matches_multifernet() -> None:
    ring, plain = _pair()
    token = Fernet(_KEY_B).encrypt(b"recent")
    assert ring.decrypt(token, ttl=3600) == plain.decrypt(token, ttl=3600) == b"recent"
    assert ring.decrypt(token.decode("ascii")) == b"recent"


def test_at_time_methods_match_multifernet() -> None:
    ring, plain = _pair()
    token = ring.encrypt_at_time(b"timed", _TS)
    assert plain.extract_timestamp(token) == ring.extract_timestamp(token) == _TS
    assert ring.decrypt_at_time(token, ttl=60, current_time=_TS + 10) == b"timed"
    assert plain.decrypt_at_time(token, ttl=60, current_time=_TS + 10) == b"timed"
    with pytest.raises(InvalidToken):
        ring.decrypt_at_time(token, ttl=60, current_time=_TS + 120)
    with pytest.raises(InvalidToken):
        plain.decrypt_at_time(token, ttl=60, current_time=_TS + 120)


def test_rotate_matches_multifernet() -> None:
    ring, plain = _pair()
    old = Fernet(_KEY_B).encrypt(b"rotate-me")
    for rotated in (ring.rotate(old), plain.rotate(old)):
        assert Fernet(_KEY_A).decrypt(rotated) == b"rotate-me"


def test_unknown_key_raises_invalid_token() -> None:
    ring, _ = _pair()
    with pytest.raises(InvalidToken):
        ring.decrypt(Fernet(Fernet.generate_key()).encrypt(b"x"))


def test_tokens_from_previous_implementation_still_decrypt() -> None:
    ring, _ = _pair()
    assert ring.decrypt(_OLD_PRIMARY_TOKEN) == b"stored-secret"
    assert ring.extract_timestamp(_OLD_PRIMARY_TOKEN) == _TS
    assert ring.decrypt(_OLD_SECONDARY_TOKEN) == b"old-key-secret"
    assert Fernet(_KEY_A).decrypt(ring.rotate(_OLD_SECONDARY_TOKEN)) == b"old-key-secret"
    assert (
        open_secret(ring, _OLD_SEALED_TOKEN, workspace_id=_WS, name="API_TOKEN") == "s3cret-value"
    )


def test_seal_and_open_accept_keyring_and_multifernet() -> None:
    ring, plain = _pair()
    sealed = seal_secret(ring, workspace_id=_WS, name="N", value="v")
    assert open_secret(plain, sealed, workspace_id=_WS, name="N") == "v"
    sealed = seal_secret(plain, workspace_id=_WS, name="N", value="v")
    assert open_secret(ring, sealed, workspace_id=_WS, name="N") == "v"


def test_public_attributes_are_kept() -> None:
    ring, _ = _pair()
    assert isinstance(ring.share_links, MultiFernet)
    assert len(ring.key_ids) == 2
    assert ring.primary_key_id == ring.key_ids[0]
    assert ring.fingerprint("v", workspace_id=_WS, name="N").startswith("hmac-sha256:")
