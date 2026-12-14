"""Encryption keys for task secrets.

The `TASK_SECRETS_KEYS_PATH` file holds one Fernet key per line; the first is
the primary (it encrypts), all of them decrypt (`MultiFernet`). Empty lines and
lines starting with `#` are ignored. The path expands environment variables to
allow `$CREDENTIALS_DIRECTORY` (systemd `LoadCredentialEncrypted=`).

States:
- unset (or empty): `get_keyring()` returns `None`; setting a secret answers
  503, deleting works and the poll leaves queued the tasks that declare stored
  secrets;
- set but unreadable, empty or with an invalid key: `KeyringError`, which stops
  the server at startup (same criterion as the Ed25519 key);
- set and valid: `TaskSecretsKeyring` (wraps a `MultiFernet`) cached by path and file
  signature (inode, mtime, ctime and size); `reload_keyring_if_changed` reloads
  it when it changed on disk, and `get_keyring_fresh` checks that signature in
  the uses that are not the poll.

The fingerprint of a secret is an HMAC-SHA256, with a key derived from the
primary by HKDF, over `workspace_id 0x00 name 0x00 value`: without the key, a DB
dump does not allow guessing the value offline, and equal values in two
workspaces (or under two names) show different fingerprints. It changes with the
primary, so `rotate` recomputes it together with the re-encryption.

The ciphertext of a secret is a Fernet token over an envelope bound to
`(workspace_id, name)`: `seal_secret` and `open_secret`. Rows written before the
envelope hold the bare UTF-8 value and stay readable.

No error message includes key material.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from collections.abc import Sequence
from typing import NamedTuple, Protocol

from cryptography.fernet import Fernet, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from orcaster_server.config import settings

logger = logging.getLogger(__name__)

# Unexpanded variable that `os.path.expandvars` leaves literal.
_UNEXPANDED_VAR_RE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?")


class KeyringError(RuntimeError):
    """Keys file configured but unusable."""


# FROZEN WIRE CONSTANTS: the three HKDF labels below derive keys for data
# already persisted (stored fingerprints,
# `workspace_share_token.token_ciphertext`, the key ids that
# `rotate --keys-file` compares). Changing any of them changes every derived key
# and silently breaks that data; `tests/test_task_secrets_hkdf_vectors.py` pins
# them. A new label needs a new version suffix and a migration.

# Label of the fingerprint key derivation. Changing it changes all the
# fingerprints: it is versioned.
_FINGERPRINT_HKDF_INFO = b"orcaster task secret fingerprint v1"
FINGERPRINT_PREFIX = "hmac-sha256:"
_FINGERPRINT_HEX_LEN = 12

# Domain separation for share links: their tokens are encrypted with keys
# derived by HKDF from each key in the file, not with the raw keys. A share-link
# ciphertext is not opened by the secrets keyring nor vice versa, so copying one
# into the other's column does not yield its value. It is versioned.
_SHARE_LINK_HKDF_INFO = b"orcaster share link token v1"


# Non-secret id of a key: it allows comparing the file used by
# `rotate --keys-file` with the keys the server loaded. It is versioned.
_KEY_ID_HKDF_INFO = b"orcaster task secret key id v1"
_KEY_ID_HEX_LEN = 12


def key_id(key: bytes) -> str:
    """Non-secret id of a Fernet key: 12 hexadecimal characters.

    It is the beginning of an HKDF-SHA256 derivation of the key with its own
    label: it identifies the key in logs and messages without revealing anything
    usable about it, and it does not coincide with the fingerprint key nor with
    the share-link ones.
    """
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_KEY_ID_HKDF_INFO).derive(
        base64.urlsafe_b64decode(key)
    )
    return raw.hex()[:_KEY_ID_HEX_LEN]


def _derive_fernet_key(key: bytes, info: bytes) -> bytes:
    raw = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(
        base64.urlsafe_b64decode(key)
    )
    return base64.urlsafe_b64encode(raw)


class SecretCipher(Protocol):
    """What `seal_secret`, `open_secret` and the service need: a `MultiFernet` or the keyring."""

    def encrypt(self, msg: bytes) -> bytes: ...

    def decrypt(self, msg: bytes | str, ttl: int | None = None) -> bytes: ...


class TaskSecretsKeyring:
    """Holds a `MultiFernet` (primary first) and also computes the fingerprint of a value.

    It wraps the `MultiFernet` instead of subclassing it: from cryptography 51
    `MultiFernet` is a Rust type that cannot be subclassed. The Fernet methods
    delegate to it unchanged, so the tokens are the same as before.

    `share_links` is a separate `MultiFernet`, with keys derived in the same
    order, for the share-link token. `key_ids` holds the non-secret id of each
    key in file order.
    """

    def __init__(self, keys: Sequence[bytes]) -> None:
        if not keys:
            raise KeyringError("task secrets keyring needs at least one key")
        self._fernet = MultiFernet([Fernet(k) for k in keys])
        self._fingerprint_key = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_FINGERPRINT_HKDF_INFO,
        ).derive(base64.urlsafe_b64decode(keys[0]))
        self.share_links = MultiFernet(
            [Fernet(_derive_fernet_key(k, _SHARE_LINK_HKDF_INFO)) for k in keys]
        )
        self.key_ids: tuple[str, ...] = tuple(key_id(k) for k in keys)

    def encrypt(self, msg: bytes) -> bytes:
        """Fernet token of `msg` with the primary key."""
        return self._fernet.encrypt(msg)

    def encrypt_at_time(self, msg: bytes, current_time: int) -> bytes:
        return self._fernet.encrypt_at_time(msg, current_time)

    def decrypt(self, msg: bytes | str, ttl: int | None = None) -> bytes:
        """Plaintext of a token encrypted with any key; `InvalidToken` otherwise."""
        return self._fernet.decrypt(msg, ttl)

    def decrypt_at_time(self, msg: bytes | str, ttl: int, current_time: int) -> bytes:
        return self._fernet.decrypt_at_time(msg, ttl, current_time)

    def rotate(self, msg: bytes | str) -> bytes:
        """Re-encrypt with the primary a token encrypted with any key."""
        return self._fernet.rotate(msg)

    def extract_timestamp(self, msg: bytes | str) -> int:
        return self._fernet.extract_timestamp(msg)

    @property
    def primary_key_id(self) -> str:
        """Non-secret id of the primary key (the first in the file)."""
        return self.key_ids[0]

    def describe_key_ids(self) -> str:
        """`primary key id=<id>, key ids=<id1>,<id2>,...` for the logs."""
        return f"primary key id={self.primary_key_id}, key ids={','.join(self.key_ids)}"

    def fingerprint(self, value: str, *, workspace_id: str, name: str) -> str:
        """`hmac-sha256:<12 hex>` of the secret, with the fingerprint key.

        The HMAC covers `workspace_id 0x00 name 0x00 value`: the same value
        stored in two workspaces, or under two names, has different
        fingerprints, so a user of both cannot compare them. It includes no
        character of the value. It stays the same as long as the primary key,
        the workspace, the name and the value do not change.
        """
        message = b"\x00".join(
            (
                _canonical_workspace_id(workspace_id).encode("ascii"),
                name.encode("utf-8"),
                value.encode("utf-8"),
            )
        )
        digest = hmac.new(self._fingerprint_key, message, hashlib.sha256)
        return FINGERPRINT_PREFIX + digest.hexdigest()[:_FINGERPRINT_HEX_LEN]


# FROZEN FORMAT: the envelope of a task secret. The plaintext of the Fernet token
# is `_ENVELOPE_V1` followed by the UTF-8 JSON `{"ws": ..., "name": ..., "v": ...}`.
# 0xFF never appears in UTF-8, so a legacy row (the bare value, always valid
# UTF-8) can never start with it, and a server prior to the envelope fails its
# `decode("utf-8")` and refuses the delivery instead of handing out the JSON as
# the value. The format is told apart only by this byte, never by parsing the
# plaintext: a legacy value that is itself JSON stays a legacy value. A new
# format needs a new prefix byte (also outside UTF-8: 0xF8..0xFE).
_ENVELOPE_V1 = b"\xff"


class SecretBindingError(ValueError):
    """The envelope does not belong to the expected `(workspace_id, name)`, or is malformed.

    The message never includes the value.
    """


def _canonical_workspace_id(workspace_id: str) -> str:
    """Workspace id in canonical UUID form (lowercase with hyphens).

    The service and `rotate` read it from different queries; both must bind
    and compare the same text.
    """
    return str(uuid.UUID(str(workspace_id)))


def seal_secret(fernet: SecretCipher, *, workspace_id: str, name: str, value: str) -> bytes:
    """Fernet token of the envelope that binds `value` to `(workspace_id, name)`."""
    body = json.dumps(
        {"ws": _canonical_workspace_id(workspace_id), "name": name, "v": value},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return fernet.encrypt(_ENVELOPE_V1 + body)


def is_sealed(plaintext: bytes) -> bool:
    """`True` if the decrypted plaintext is an envelope, `False` if it is a legacy bare value."""
    return plaintext.startswith(_ENVELOPE_V1)


def open_plaintext(plaintext: bytes, *, workspace_id: str, name: str) -> str:
    """Value of an already decrypted plaintext, envelope or legacy.

    Legacy (no prefix byte): the bare UTF-8 value, returned as is even if it
    looks like JSON. Envelope: its `ws` and `name` must match; otherwise
    `SecretBindingError`. A legacy plaintext that is not UTF-8 raises
    `UnicodeDecodeError`, as before the envelope.
    """
    if not is_sealed(plaintext):
        return plaintext.decode("utf-8")
    try:
        envelope = json.loads(plaintext[len(_ENVELOPE_V1) :].decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise SecretBindingError("task secret envelope is malformed") from None
    if (
        not isinstance(envelope, dict)
        or not isinstance(envelope.get("v"), str)
        or not isinstance(envelope.get("ws"), str)
        or not isinstance(envelope.get("name"), str)
    ):
        raise SecretBindingError("task secret envelope is malformed")
    if envelope["ws"] != _canonical_workspace_id(workspace_id) or envelope["name"] != name:
        raise SecretBindingError("task secret is bound to another workspace or name")
    return envelope["v"]


def open_secret(fernet: SecretCipher, ciphertext: bytes, *, workspace_id: str, name: str) -> str:
    """Decrypt a stored secret and check that it belongs to `(workspace_id, name)`.

    Raises `InvalidToken` (no key decrypts it), `UnicodeDecodeError` (legacy
    plaintext that is not UTF-8) or `SecretBindingError` (envelope of another
    workspace or name, or malformed).
    """
    return open_plaintext(fernet.decrypt(ciphertext), workspace_id=workspace_id, name=name)


def expand_keys_path(raw: str) -> str:
    """Expand environment variables in the path; fail if any is not defined.

    An undefined variable would stay literal in the path and the error would be a
    misleading "file not found"; the variable is named instead.
    """
    expanded = os.path.expandvars(raw)
    missing = _UNEXPANDED_VAR_RE.search(expanded)
    if missing is not None:
        raise KeyringError(
            f"TASK_SECRETS_KEYS_PATH references ${missing.group(1)}, which is not set"
        )
    return expanded


def load_keyring(raw_path: str) -> TaskSecretsKeyring:
    """Read the keys file and build the keyring (primary first)."""
    path = expand_keys_path(raw_path)
    try:
        with open(path, encoding="ascii") as fh:
            lines = fh.read().splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise KeyringError(
            f"cannot read TASK_SECRETS_KEYS_PATH file {path}: {type(exc).__name__}"
        ) from None
    keys: list[bytes] = []
    for lineno, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            Fernet(stripped.encode("ascii"))
            keys.append(stripped.encode("ascii"))
        except (ValueError, TypeError):
            # `from None`: the original exception could carry the line.
            raise KeyringError(
                f"TASK_SECRETS_KEYS_PATH file {path}: line {lineno} is not a valid Fernet key"
            ) from None
    if not keys:
        raise KeyringError(f"TASK_SECRETS_KEYS_PATH file {path} has no keys")
    return TaskSecretsKeyring(keys)


# Signature of a file to detect changes: (`st_ino`, `st_mtime_ns`,
# `st_ctime_ns`, `st_size`). All Fernet keys have the same length, so the size
# almost never changes, and `cp -p` or `rsync -t` preserve the mtime: such a
# replacement is only revealed by the inode (the new file is renamed over the
# old one) or by the ctime, which the kernel sets on modification and cannot be
# restored with `utime`. A change of only permissions or owner also moves the
# ctime and causes a harmless reload: it loads the same content. A file that
# cannot be queried has the signature `_MISSING_SIG`, which no real file
# produces (its size is not negative).
_FileSig = tuple[int, int, int, int]
_MISSING_SIG: _FileSig = (-1, -1, -1, -1)


class _CachedKeyring(NamedTuple):
    raw: str
    ring: TaskSecretsKeyring
    sig: _FileSig


# Lazy cache. It is invalidated if the path changes, or if
# `reload_keyring_if_changed` finds the file changed.
_KEYRING_CACHE: _CachedKeyring | None = None
# Advances whenever the cached keyring may be replaced: a successful reload, a
# load under a new path and `reset_keyring_cache`. The first lazy load into an
# empty cache does not advance it: the first poll of a process loads the ring
# after capturing the generation, and its refusal memory must stay valid.
_KEYRING_GENERATION = 0
# Signature of the last file that `reload_keyring_if_changed` could not load. It
# avoids repeating the ERROR on every poll while the file stays the same.
_REJECTED_SIG: _FileSig | None = None


def keyring_generation() -> int:
    """Process-wide generation of the cached keyring.

    It advances on a successful `reload_keyring_if_changed`, on a successful
    load under a changed `TASK_SECRETS_KEYS_PATH` and on `reset_keyring_cache`;
    a refusal memory captured under an older generation is discarded.
    """
    return _KEYRING_GENERATION


def _stat_sig(raw: str) -> _FileSig:
    """Signature of the keys file; `_MISSING_SIG` if it cannot be queried."""
    try:
        st = os.stat(expand_keys_path(raw))
    except (OSError, KeyringError):
        return _MISSING_SIG
    return (st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size)


def is_configured() -> bool:
    """`True` if `TASK_SECRETS_KEYS_PATH` is set and non-empty."""
    return bool(settings.task_secrets_keys_path)


def get_keyring() -> TaskSecretsKeyring | None:
    """Cached keyring, or `None` if the store is not configured.

    Configured but invalid raises `KeyringError`; startup already validates it
    with `validate_keys_config`, so in steady state it does not happen.
    """
    global _KEYRING_CACHE, _KEYRING_GENERATION
    raw = settings.task_secrets_keys_path
    if not raw:
        return None
    if _KEYRING_CACHE is not None and _KEYRING_CACHE.raw == raw:
        return _KEYRING_CACHE.ring
    # Signature before reading: if the file changes between both steps, the
    # cached signature is stale and the next check reloads it.
    sig = _stat_sig(raw)
    ring = load_keyring(raw)
    if _KEYRING_CACHE is not None:
        # A ring loaded from another path replaces the cached one.
        _KEYRING_GENERATION += 1
    _KEYRING_CACHE = _CachedKeyring(raw, ring, sig)
    return ring


def get_keyring_fresh() -> TaskSecretsKeyring | None:
    """Keyring after checking whether the file changed on disk, or `None` if unconfigured.

    For the uses that are not the poll: setting a secret (the service's
    `require_keyring`) and the share-link URLs. They are rare and the check
    costs one `stat`, so they do not wait for a poll to refuse a delivery to
    notice a changed file: a process that did not reload would encrypt with the
    previous primary, and once that key is retired the row would stop
    decrypting. The poll's hot path keeps using `get_keyring()` (cache, no
    `stat`).

    `reload_keyring_if_changed` does not raise and keeps the loaded keyring if
    the new file is unreadable or invalid; configured and invalid with nothing
    cached raises `KeyringError` like `get_keyring`.
    """
    reload_keyring_if_changed()
    return get_keyring()


def reset_keyring_cache() -> None:
    """Invalidate the cache (tests, or after rotating the file with the server running).

    It advances the generation: what was remembered under the dropped keyring
    is not trusted under the one loaded next.
    """
    global _KEYRING_CACHE, _KEYRING_GENERATION, _REJECTED_SIG
    _KEYRING_CACHE = None
    _KEYRING_GENERATION += 1
    _REJECTED_SIG = None


def reload_keyring_if_changed() -> bool:
    """Reload the keys file if it changed on disk since it was loaded.

    In the poll it is called only when a delivery is refused because of a secret
    that does not decrypt, or while it remembers such a refusal: never in a poll
    without a refusal. Outside the poll `get_keyring_fresh` calls it (setting a
    secret and the share-link URLs). Returns `True` only if a new, valid file
    (or a valid file under a changed `TASK_SECRETS_KEYS_PATH`) replaced the
    cached keyring. If the file cannot be read or is not valid, it
    keeps the previous keyring, logs an ERROR (without key material) and returns
    `False`; it never raises. An invalid file already reported is not logged
    again while its signature does not change.
    """
    global _KEYRING_CACHE, _KEYRING_GENERATION, _REJECTED_SIG
    raw = settings.task_secrets_keys_path
    if not raw or _KEYRING_CACHE is None:
        return False
    if _KEYRING_CACHE.raw != raw:
        # A new path: load it as `get_keyring` does, which advances the
        # generation. Without this, a refusal memory would stay valid until
        # something else loaded the new path. An unusable new path keeps the
        # cache; `get_keyring` raises it where the keyring is used.
        try:
            get_keyring()
        except KeyringError:
            return False
        return True
    sig = _stat_sig(raw)
    if sig == _KEYRING_CACHE.sig or sig == _REJECTED_SIG:
        return False
    try:
        ring = load_keyring(raw)
    except KeyringError as exc:
        _REJECTED_SIG = sig
        logger.error(
            "task_secrets.keys_reload_failed: TASK_SECRETS_KEYS_PATH changed on disk but "
            "cannot be loaded (%s); keeping the keyring already loaded",
            exc,
        )
        return False
    _KEYRING_CACHE = _CachedKeyring(raw, ring, sig)
    _KEYRING_GENERATION += 1
    _REJECTED_SIG = None
    logger.info(
        "task_secrets.keys_reloaded: TASK_SECRETS_KEYS_PATH changed on disk; keyring reloaded; %s",
        ring.describe_key_ids(),
    )
    return True


def validate_keys_config() -> bool:
    """Load and cache the keys if configured (lifespan).

    Returns `False` if unset; raises `KeyringError` if set and unusable.
    """
    return get_keyring() is not None
