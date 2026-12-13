"""Build the environment of a task subprocess (env isolation).

Tri-state semantics:
- ``declared is None``  -> LEGACY: full copy of the worker environment
  (compatible with tasks without ``task_env``; all secrets pass through as before).
- ``declared`` is a list  -> STRICT: minimal environment built from scratch
  (allowlist of non-secret vars) PLUS the declared names that exist,
  EXCEPT those with a denylisted prefix (ORCH_*), which are never injected.

Server secrets: in strict mode each declared name takes
the value from ``secrets`` first and, if absent, from the worker environment,
except reserved names (``is_reserved_env_name``), where the server value is
always discarded and the worker value applies. In legacy mode ``secrets`` is
ignored (the server does not send them without ``task_env``).
``describe_env_sources`` reports the origin of each name, names only, for
the per-task log. That precedence lives in ``_value_origin``: ``missing_declared_names``
and ``warn_missing_declared`` use it too, so a name the server supplies is not
reported as missing. Which entry is listed and which is only counted is decided by
``_listable_name``, also shared: a declared entry that is not a valid variable name
(``API_TOKEN=hf_abc123``, or containing newlines) or that starts with a known token
prefix (``hf_...``) is only counted (missing warning, ``invalid_missing``,
``invalid_denied``) and its text is not printed. A name is printed when it is a valid
identifier without that prefix or when it really exists in the worker environment or
in the server secrets: then ``describe_env_sources`` lists it (``server``,
``worker_env`` or ``ignored``, with ``repr`` if it does not look like a name), because
that filter does not decide injection.

Pure unit without side effects: takes ``source`` (default os.environ) for tests.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger("orcaster.worker.task_env")

# Never injectable into the task, even if declared. They are worker
# control-plane secrets.
ENV_DENYLIST_PREFIXES: tuple[str, ...] = ("ORCH_",)

# Non-secret vars that a legitimate task needs and that ALWAYS pass through
# in strict mode if present in the worker environment. PATH is handled
# separately (the venv prepends it). Deliberately EXCLUDED: PYTHONPATH (points to
# the worker /app/src), HOST_HOSTNAME, and every ORCH_*/token.
BASE_ENV_PASSTHROUGH: tuple[str, ...] = (
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TZ",
    "TMPDIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "CURL_CA_BUNDLE",
    "PYTHONDONTWRITEBYTECODE",
    "PYTHONUNBUFFERED",
)

# Egress proxy names. With egress isolation (`make up client` sets
# ORCH_EGRESS_ISOLATION=1) the worker environment carries the sidecar proxy in the
# uppercase names; a strict task gets all six names (both cases) injected from those
# uppercase values, declared or not. Without that marker an ordinary proxy of the
# worker (possibly with credentials) reaches a strict task only when declared.
# ALL_PROXY and GIT_* are never injected.
PROXY_ENV_NAMES: tuple[str, ...] = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
PROXY_ENV_NAMES_LOWER: tuple[str, ...] = tuple(n.lower() for n in PROXY_ENV_NAMES)
_PROXY_NAMES_ALL = frozenset(PROXY_ENV_NAMES + PROXY_ENV_NAMES_LOWER)


# Bounds of the missing-names warning. The server limits neither how many names
# `task_env` carries nor their length, so the warning cannot list them all: it lists at
# most `MISSING_NAMES_LOG_LIMIT` and counts the rest. A name longer than
# `TASK_ENV_NAME_MAX_LEN` characters is never written, only counted. 128 is the
# same limit the server applies to secret names
# (`SECRET_NAME_MAX_LEN` in `server/orcaster_server/env_names.py`); it is repeated here
# because the client does not import server code. `cap_names_for_log` applies both.
MISSING_NAMES_LOG_LIMIT = 50
TASK_ENV_NAME_MAX_LEN = 128


# Valid variable name: the ENTIRE string. `fullmatch` is used instead of `match`
# with `$`, because `$` accepts a trailing newline ("FOO\n").
_VALID_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# Known token prefixes (Hugging Face, GitHub, GitLab, Slack, OpenAI/OpenRouter).
# An entry that STARTS with one is almost certainly a secret pasted in place of the
# name: it is not listed as missing or denied, only counted (`_listable_name`).
# It is anchored at the start (used with `match`) and case-sensitive, so it does not touch
# `API_TOKEN`, `GITHUB_TOKEN` or `http_proxy`. It is a prefix guard, not a secret
# detector. It only affects logs: injection does not consult it. It is the same
# pattern as `_TOKEN_PREFIX_RE` in `server/orcaster_server/env_names.py` (the server
# applies it when creating the task); a parity test compares the two.
_TOKEN_PREFIX_RE = re.compile(r"(?:hf_|gh[opsur]_|github_pat_|glpat-|xox[bp]-|sk-)")

# Names whose value is NEVER taken from the server ``secrets``, even if the task
# declares them. The denylist only prevents a workspace owner (who controls the
# stored secrets) from overriding, through the server delivery, a variable the task
# declares in ``task_env`` with a value that changes how the shell, the dynamic
# loader, interpreters and runtimes, build tools, installers, git, PATH and the base
# environment, the TLS trust store, proxy routing (owned by the worker) or helper
# programs behave, or where the task writes (the cache and artifacts directory
# names, which the worker sets itself). It is not a sandbox: the task already runs
# arbitrary code with what it receives. The list is closed; a new name is added only
# with a concrete case. For these names the worker environment value applies; the
# server value is discarded and reported by name (``refused_server``). The server
# also rejects them when storing them: this is defense in depth.
# The comparison is case-insensitive (``name.upper()``): lowercase ``http_proxy`` is
# also read by curl and others. The lists are uppercase and literal: the parity test
# reads them with ``ast`` and requires them to be identical to those in
# ``server/orcaster_server/env_names.py``. That is why PATH and
# ``BASE_ENV_PASSTHROUGH`` are repeated here instead of derived.
RESERVED_ENV_NAMES: frozenset[str] = frozenset(
    {
        # Worker base environment (``BASE_ENV_PASSTHROUGH``) and PATH.
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONUNBUFFERED",
        # Shell startup and behavior.
        "BASH_ENV",
        "ENV",
        "IFS",
        "CDPATH",
        "SHELLOPTS",
        "BASHOPTS",
        "PS4",
        "PROMPT_COMMAND",
        # glibc loader. GLIBC_TUNABLES: CVE-2023-4911.
        "GCONV_PATH",
        "LOCPATH",
        "GLIBC_TUNABLES",
        # Interpreters and runtimes (NODE_* is a prefix).
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        "JDK_JAVA_OPTIONS",
        "PERLLIB",
        "CLASSPATH",
        "PHPRC",
        # Compilers and build tools.
        "CC",
        "CXX",
        "CPP",
        "LDSHARED",
        "CFLAGS",
        "LDFLAGS",
        "MAKEFLAGS",
        "GOFLAGS",
        "RUSTC_WRAPPER",
        # Helper programs that other tools invoke.
        "LESSOPEN",
        "PAGER",
        "EDITOR",
        "VISUAL",
        "SHELL",
        # Configuration files of network and version-control clients.
        "CURL_HOME",
        "WGETRC",
        "HGRCPATH",
        # TLS destination and keys of a client. HF_ENDPOINT changes the
        # host to which `huggingface_hub` sends the task token, and TLS
        # then validates the new host; SSLKEYLOGFILE makes Python `ssl`
        # write the TLS session keys to the path it names.
        "HF_ENDPOINT",
        "SSLKEYLOGFILE",
        # Proxy routing: set by the worker.
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        # Task directories: the worker sets them itself. The TASKORCH_* names are
        # deprecated aliases kept for tasks written before the rename.
        "ORCASTER_CACHE_DIR",
        "ORCASTER_ARTIFACTS_DIR",
        "TASKORCH_CACHE_DIR",
        "TASKORCH_ARTIFACTS_DIR",
    }
)
RESERVED_ENV_PREFIXES: tuple[str, ...] = (
    "LD_",
    "DYLD_",
    "PYTHON",
    "UV_",
    "PIP_",
    "SSL_CERT_",
    # GIT_ covers GIT_CONFIG_*, GIT_SSH_COMMAND and GIT_EXEC_PATH; GITHUB_TOKEN
    # does not start with GIT_ and stays allowed.
    "GIT_",
    "PERL5",
    "PERL_",
    "RUBY",
    "GEM_",
    "BUNDLE_",
    "NPM_CONFIG_",
    "JAVA_",
    "DOTNET_",
    "CORECLR_",
    "NODE_",
    "CARGO_",
    "OPENSSL_",
    "XDG_",
    # ORCH_ in any case: the server value never takes a control-plane name.
    # ``ENV_DENYLIST_PREFIXES`` (declared names) stays separate and
    # case-sensitive.
    "ORCH_",
)
RESERVED_ENV_SUFFIXES: tuple[str, ...] = ("_CA_BUNDLE",)

# Names the worker removes from, or sets itself in, the command environment after
# the required-names preflight: ``_build_env`` always removes ``PYTHONHOME``, and
# ``main._prepare_cache_env`` overwrites the cache and artifacts names or drops
# them when the cache directory cannot be prepared. A task cannot require them.
# The server rejects them at write time; a parity test requires the list to be
# identical to ``WORKER_REMOVABLE_ENV_NAMES`` in
# ``server/orcaster_server/env_names.py``. The worker checks it again for rows
# stored before that rule.
WORKER_REMOVABLE_ENV_NAMES: frozenset[str] = frozenset(
    {
        "PYTHONHOME",
        "ORCASTER_CACHE_DIR",
        "TASKORCH_CACHE_DIR",
        "HF_HOME",
        "PIP_CACHE_DIR",
        "XDG_CACHE_HOME",
        "ORCASTER_ARTIFACTS_DIR",
        "TASKORCH_ARTIFACTS_DIR",
    }
)
# Names ``_build_env`` sets for every batch. A required one is always satisfied.
WORKER_GENERATED_ENV_NAMES: frozenset[str] = frozenset({"PATH", "VIRTUAL_ENV"})


def _denylisted(name: str) -> bool:
    return any(name.startswith(p) for p in ENV_DENYLIST_PREFIXES)


def _listable_name(entry: str) -> str | None:
    """The name that may be written to a log for ``entry``, or ``None``.

    Single rule for what is listed and what is only counted. A denylist entry is
    evaluated by the part before the first ``=``: what follows may be a value
    (``ORCH_X=secret``, written as ``podman -e``). Any other entry is evaluated whole.
    If that is not a valid variable name (``_VALID_NAME``) or starts with a known
    token prefix (``_TOKEN_PREFIX_RE``; ``hf_...`` looks like a name but is almost
    certainly a secret) it returns ``None``: the entry may be a secret or contain
    newlines, so it is only counted and the caller does not write its text as missing
    or denied. Used by ``warn_reserved_env``, ``missing_declared_names`` and
    ``describe_env_sources``. Outside the denylist, the last two consult it only when
    ``_value_origin`` does not locate the name: one that exists in the worker
    environment or in the server secrets is reported by origin without going through
    here. It only decides what is logged: what is injected is decided by
    ``_value_origin``."""
    candidate = entry.split("=", 1)[0] if _denylisted(entry) else entry
    if _VALID_NAME.fullmatch(candidate) is None or _TOKEN_PREFIX_RE.match(candidate) is not None:
        return None
    return candidate


def render_names(names: Iterable[str], sep: str = ",") -> str:
    """Join names for a log so that none can forge a line.

    A valid variable name is emitted as is. Any other (for example the key of a
    server secret or of the worker environment containing a newline) is emitted
    with ``repr``, which escapes newlines and quotes it."""
    return sep.join(
        name if _VALID_NAME.fullmatch(name) is not None else repr(name) for name in names
    )


def cap_names_for_log(
    names: Sequence[str],
    *,
    limit: int = MISSING_NAMES_LOG_LIMIT,
    max_len: int = TASK_ENV_NAME_MAX_LEN,
) -> tuple[list[str], int, int]:
    """Bound a list of names for a log: ``(listed, not_listed, too_long)``.

    ``listed`` are the first ``limit`` names of at most ``max_len``
    characters, in the order received. ``too_long`` counts the names longer than
    ``max_len`` characters: they are never listed and take no slot of the limit.
    ``not_listed`` counts the short names left out because of the limit.
    Pure and linear: it neither deduplicates nor validates, whoever builds the list does."""
    listed: list[str] = []
    left_out = 0
    too_long = 0
    for name in names:
        if len(name) > max_len:
            too_long += 1
        elif len(listed) < limit:
            listed.append(name)
        else:
            left_out += 1
    return listed, left_out, too_long


def is_reserved_env_name(name: str) -> bool:
    """True if the value of ``name`` cannot come from the server ``secrets``.

    Case-insensitive: compares ``name.upper()`` against the lists."""
    upper = name.upper()
    return (
        upper in RESERVED_ENV_NAMES
        or upper.startswith(RESERVED_ENV_PREFIXES)
        or upper.endswith(RESERVED_ENV_SUFFIXES)
    )


def egress_proxy_active(src: Mapping[str, str]) -> bool:
    """The launcher enabled the sidecar and supplied a routing proxy."""
    return src.get("ORCH_EGRESS_ISOLATION") == "1" and bool(
        src.get("HTTPS_PROXY") or src.get("HTTP_PROXY")
    )


def proxy_env(src: Mapping[str, str]) -> dict[str, str]:
    """Proxy variables injected into every strict task, both cases.

    Empty without the sidecar marker and a proxy in ``src``. The lowercase values come from the
    uppercase worker values, never from a lowercase name in ``src``: on a host with
    several workers each has its own proxy while ``EXTRA_ENV`` is shared, so a
    lowercase value could point a task to the proxy (and allowlist) of another worker."""
    if not egress_proxy_active(src):
        return {}
    out: dict[str, str] = {}
    for upper in PROXY_ENV_NAMES:
        if upper in src:
            out[upper] = src[upper]
            out[upper.lower()] = src[upper]
    return out


def _worker_value(name: str, src: Mapping[str, str]) -> str:
    """Worker value of ``name``; a lowercase proxy name without its own value uses
    the uppercase one."""
    return src[name] if name in src else src[name.upper()]


def warn_lowercase_proxy_mismatch(*, source: Mapping[str, str] | None = None) -> list[str]:
    """Startup warning, one record per lowercase proxy name of the worker environment
    whose value differs from its uppercase name. Names only, never values."""
    src = os.environ if source is None else source
    differing = [n for n in PROXY_ENV_NAMES_LOWER if n in src and src[n] != src.get(n.upper())]
    for name in differing:
        if egress_proxy_active(src) and name.upper() in src:
            behavior = f"strict tasks use {name.upper()} unless they declare {name}"
        else:
            behavior = f"strict tasks receive {name} only if they declare it"
        log.warning(
            "startup: %s differs from %s in the worker environment. %s",
            name,
            name.upper(),
            behavior,
        )
    return differing


def warn_undeclared_proxy(
    declared: list[str] | None,
    *,
    task_id: str,
    source: Mapping[str, str] | None = None,
) -> bool:
    """Once per execution: warn when a strict task declares none of the proxy names
    while the worker injects them. Informative only; no value is logged."""
    src = os.environ if source is None else source
    if declared is None or not egress_proxy_active(src):
        return False
    if _PROXY_NAMES_ALL.intersection(declared):
        return False
    log.warning(
        "task_id=%s the worker supplied the undeclared egress proxy variables",
        task_id,
    )
    return True


def _value_origin(
    name: str, src: Mapping[str, str], server: Mapping[str, str]
) -> Literal["server", "worker"] | None:
    """Where the value of a declared name comes from, or ``None`` if it is not injected.

    Single precedence rule: ``server`` first, except reserved names
    (``is_reserved_env_name``), whose server value is discarded; otherwise the
    worker environment. It does not evaluate the ``ORCH_*`` denylist: the caller
    checks it. Shared by ``build_scrubbed_base_env`` (injects),
    ``missing_declared_names`` (warns) and ``describe_env_sources`` (reports), so
    they cannot drift apart. It only asks about names, never reads a value."""
    if name in server and not is_reserved_env_name(name):
        return "server"
    if name in src:
        return "worker"
    if name in PROXY_ENV_NAMES_LOWER and name.upper() in proxy_env(src):
        return "worker"
    return None


def build_scrubbed_base_env(
    declared: list[str] | None,
    *,
    source: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the base environment for the task (without the venv PATH/VIRTUAL_ENV).

    ``secrets`` takes precedence over ``source`` for the declared names,
    except reserved ones (``is_reserved_env_name``), where the server value is
    discarded; the ORCH_* denylist applies to both origins. Execution-level
    warnings are emitted separately because the environment is built several times."""
    src = os.environ if source is None else source
    if declared is None:
        return dict(src)
    server = secrets or {}

    env: dict[str, str] = {}
    for name in BASE_ENV_PASSTHROUGH:
        if name in src:
            env[name] = src[name]
    if "PATH" in src:
        env["PATH"] = src["PATH"]
    env.update(proxy_env(src))
    for name in declared:
        if _denylisted(name):
            continue
        origin = _value_origin(name, src, server)
        if origin == "server":
            env[name] = server[name]
        elif origin == "worker":
            env[name] = _worker_value(name, src)
    return env


def missing_declared_names(
    declared: list[str] | None,
    *,
    source: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> tuple[list[str], int]:
    """Return ``(valid_missing, n_invalid)`` for the declared names.

    Pure: it only checks presence, never reads values (``secrets`` is only
    consulted by name). A name is present exactly when
    ``build_scrubbed_base_env`` injects it (``_value_origin``: server secret
    above the worker environment, except reserved names). ``None``
    (legacy) discards nothing. Evaluated in this order:

    - denylisted names are excluded first (they already have their own warning);
    - the empty string is skipped without being counted;
    - ``WORKER_GENERATED_ENV_NAMES`` are skipped: ``_build_env`` sets them for
      every batch, so they are never missing from the command environment;
    - a name that is injected (from the server or the worker) is not reported,
      whether or not it is a valid variable name;
    - what is not a valid variable name (the ENTIRE ``[A-Za-z_][A-Za-z0-9_]*``,
      for example ``API_TOKEN=hf_abc123`` written as ``podman -e``) or starts with
      a known token prefix (``hf_abc123``) is only counted: its text may be a
      secret and is never returned;
    - a valid name that is not injected is listed, without duplicates (first
      occurrence) and in declared order. The list is complete: bounding it for a
      log is the job of ``cap_names_for_log``.

    Linear in the length of ``declared``: duplicates are detected with a
    ``set`` next to the list, not by searching the list.
    """
    if declared is None:
        return [], 0
    src = os.environ if source is None else source
    server = secrets or {}
    missing: list[str] = []
    seen: set[str] = set()
    invalid = 0
    for name in declared:
        if _denylisted(name) or name == "" or name in WORKER_GENERATED_ENV_NAMES:
            continue
        if _value_origin(name, src, server) is not None:
            continue
        if _listable_name(name) is None:
            invalid += 1
            continue
        if name in seen:
            continue
        seen.add(name)
        missing.append(name)
    return missing, invalid


def required_env_names(payload: Mapping[str, object]) -> list[str] | None:
    """Return the required names the preflight must find, or ``None`` if invalid.

    Absent ``task_env_required`` returns ``[]``. The server validates the field at
    write time, but rows stored before that rule are still delivered as-is, so the
    worker applies the same rule: a list of strings, ``task_env`` a list of strings
    too, and each entry a listable name (``_listable_name``: valid, without a token
    prefix), outside the ``ORCH_*`` denylist and ``WORKER_REMOVABLE_ENV_NAMES``,
    and declared in ``task_env``. Strict mode only injects declared names, so an
    undeclared requirement would pass the preflight and still be absent from the
    batch. ``WORKER_GENERATED_ENV_NAMES`` are accepted: ``missing_declared_names``
    never reports them. The caller reports ``None`` without echoing any entry."""
    if "task_env_required" not in payload:
        return []
    required = payload["task_env_required"]
    declared = payload.get("task_env")
    if not isinstance(required, list) or not isinstance(declared, list):
        return None
    if not all(isinstance(name, str) for name in [*required, *declared]):
        return None
    declared_set = set(declared)
    for name in required:
        if (
            _listable_name(name) != name
            or _denylisted(name)
            or name in WORKER_REMOVABLE_ENV_NAMES
            or name not in declared_set
        ):
            return None
    return list(required)


def _warn_reserved_names(task_id: str, message: str, names: Sequence[str], unlistable: int) -> None:
    if not names and not unlistable:
        return
    listed, left_out, too_long = cap_names_for_log(names)
    details = ": " + ", ".join(repr(name) for name in listed) if listed else ""
    if left_out:
        details += f"; {left_out} more name(s) not listed"
    if too_long:
        details += (
            f"; {too_long} name(s) longer than {TASK_ENV_NAME_MAX_LEN} characters (text omitted)"
        )
    if unlistable:
        details += f"; {unlistable} unlistable entry(ies) (text omitted)"
    log.warning("task_id=%s %s (%d total)%s", task_id, message, len(names) + unlistable, details)


def warn_reserved_env(
    declared: list[str] | None,
    *,
    task_id: str,
    secrets: Mapping[str, str] | None = None,
) -> None:
    """Emit at most one warning each for denied names and refused reserved keys.

    The names come from ``describe_env_sources`` (the same classification as the
    ``task_env sources`` line), so both report the same ``denied`` and
    ``refused_server`` sets. The warnings use the same name limits as the
    missing-names warning. Only names are read, never secret values; an entry or
    key that ``_listable_name`` rejects is only counted."""
    sources = describe_env_sources(declared, source={}, secrets=secrets)
    if sources.legacy:
        return
    _warn_reserved_names(
        task_id,
        "task declared denylisted env vars; refusing to inject",
        sources.denied,
        sources.invalid_denied,
    )
    refused = [name for key in sources.refused_server if (name := _listable_name(key)) is not None]
    _warn_reserved_names(
        task_id,
        "refused server secrets with reserved env names; worker values apply",
        refused,
        len(sources.refused_server) - len(refused),
    )


def warn_missing_declared(
    declared: list[str] | None,
    *,
    task_id: str,
    source: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
) -> tuple[list[str], int]:
    """Emit ONE warning for the missing names and invalid entries; return the pair.

    Returns the same as ``missing_declared_names``. It is called once per
    execution (not from ``build_scrubbed_base_env``, which is invoked several times)
    with the same ``secrets`` as ``build_scrubbed_base_env``: a name the server
    supplies is not missing. ``task_id`` is the task id (the one shown by
    ``orcaster task``): the worker receives no other per-execution id. Names
    only, never values (``secrets`` is only consulted by name). Each valid
    name is escaped with ``%r`` (like the denylist warning). For entries that are
    not valid names only the count is reported: their text may contain a secret
    or newlines and is never logged.

    The record is bounded (``cap_names_for_log``): it lists at most
    ``MISSING_NAMES_LOG_LIMIT`` names and says how many it left out; a name longer
    than ``TASK_ENV_NAME_MAX_LEN`` characters is only counted. ``declares %d
    name(s)`` is always the total of missing names. The returned value is not bounded.
    """
    missing, invalid = missing_declared_names(declared, source=source, secrets=secrets)
    if missing:
        listed, left_out, too_long = cap_names_for_log(missing)
        message = (
            "task_id=%s task_env declares %d name(s) absent from the worker "
            "environment and not provided by the task's stored secrets; not injected"
        )
        args: tuple[object, ...] = (task_id, len(missing))
        if listed:
            message += ": %s"
            args += (", ".join(repr(name) for name in listed),)
        if left_out:
            message += "; %d more name(s) not listed"
            args += (left_out,)
        if too_long:
            message += "; %d name(s) longer than %d characters (text omitted)"
            args += (too_long, TASK_ENV_NAME_MAX_LEN)
        if invalid:
            message += "; %d entry(ies) are not valid variable names (text omitted)"
            args += (invalid,)
        log.warning(message, *args)
    elif invalid:
        log.warning(
            "task_id=%s task_env has %d entry(ies) that are not valid variable "
            "names (text omitted, not injected)",
            task_id,
            invalid,
        )
    return missing, invalid


@dataclass(frozen=True)
class EnvSources:
    """Origin of each ``task_env`` name for a task. Names only.

    ``ignored``: server-supplied secrets that are not injected (not
    declared, or the task is in legacy mode).
    ``refused_server``: server secrets with a reserved name
    (``is_reserved_env_name``), discarded even if declared.
    ``invalid_missing`` / ``invalid_denied``: declared entries that are not a valid
    variable name or start with a known token prefix
    (``_listable_name``) and that would have gone to ``missing`` / ``denied``. They are
    only counted: their text may be a secret or contain newlines and is not stored.
    An empty string is not counted.
    ``server_worker_scoped``: subset of ``server`` whose value came from a
    row of the worker itself on the server. It is only shown when it is not
    empty, as a separate token at the end of the line.

    ``render`` bounds only ``missing`` with ``cap_names_for_log``, the same
    rules as the missing-names warning: it lists at most ``MISSING_NAMES_LOG_LIMIT``
    names and adds ``missing_not_listed=N``; a name longer than
    ``TASK_ENV_NAME_MAX_LEN`` characters is not written and is counted in
    ``missing_too_long=N``. The two tokens only appear when above zero,
    so the line stays byte for byte identical up to that limit. The dataclass keeps
    the full tuple; the rest of the line (``server=[...]`` included) is not bounded."""

    legacy: bool
    server: tuple[str, ...] = ()
    worker_env: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    denied: tuple[str, ...] = ()
    ignored: tuple[str, ...] = ()
    refused_server: tuple[str, ...] = ()
    invalid_missing: int = 0
    invalid_denied: int = 0
    server_worker_scoped: tuple[str, ...] = ()

    def render(self) -> str:
        def _names(names: tuple[str, ...]) -> str:
            return "[" + render_names(names) + "]"

        def _count(label: str, n: int) -> str:
            # Only appears when there is something to count: without invalid entries the
            # line stays as it always was.
            return f" {label}={n}" if n else ""

        if self.legacy:
            return f"legacy (full worker env) ignored_server_secrets={_names(self.ignored)}"
        listed, not_listed, too_long = cap_names_for_log(self.missing)
        return (
            f"server={_names(self.server)} worker_env={_names(self.worker_env)} "
            f"missing={_names(tuple(listed))}{_count('missing_not_listed', not_listed)}"
            f"{_count('missing_too_long', too_long)}"
            f"{_count('invalid_missing', self.invalid_missing)} "
            f"denied={_names(self.denied)}{_count('invalid_denied', self.invalid_denied)} "
            f"ignored_server_secrets={_names(self.ignored)} "
            f"refused_server={_names(self.refused_server)}"
            # Separate token at the end, only if there is any. The line
            # stays byte for byte identical without worker secrets, and the token does
            # not contain `server=[`, so existing greps keep matching.
            + (
                f" server_worker_scoped={_names(self.server_worker_scoped)}"
                if self.server_worker_scoped
                else ""
            )
        )


def describe_env_sources(
    declared: list[str] | None,
    *,
    source: Mapping[str, str] | None = None,
    secrets: Mapping[str, str] | None = None,
    worker_scoped: Iterable[str] = (),
) -> EnvSources:
    """Classify the declared names by where their value comes from, with the
    same precedence as ``build_scrubbed_base_env``. Never reads values beyond
    checking presence.

    ``worker_scoped``: names the server supplied from a row of the worker
    itself. Only those that actually come from the server (``server``) are
    reported, in the same order.

    ``missing`` and ``denied`` follow the ``_listable_name`` rule (the same as
    ``missing_declared_names``): only valid names are listed, without duplicates and
    in order; the remaining entries are only counted (``invalid_missing``,
    ``invalid_denied``), once per occurrence, and the empty string is skipped."""
    src = os.environ if source is None else source
    server = secrets or {}
    if declared is None:
        return EnvSources(legacy=True, ignored=tuple(sorted(server)))
    # dict as an ordered set: no duplicates, in declared order.
    from_server: dict[str, None] = {}
    from_worker: dict[str, None] = {}
    missing: dict[str, None] = {}
    denied: dict[str, None] = {}
    invalid_missing = 0
    invalid_denied = 0
    for name in declared:
        if name == "":
            continue
        if _denylisted(name):
            bare = _listable_name(name)
            if bare is None:
                invalid_denied += 1
            else:
                denied[bare] = None
            continue
        origin = _value_origin(name, src, server)
        if origin == "server":
            from_server[name] = None
        elif origin == "worker":
            from_worker[name] = None
        elif _listable_name(name) is None:
            invalid_missing += 1
        else:
            missing[name] = None
    declared_set = set(declared)
    for name in proxy_env(src):
        # Injected whether or not declared: reported as coming from the worker.
        from_worker.setdefault(name, None)
    refused = sorted(n for n in server if is_reserved_env_name(n) and not _denylisted(n))
    refused_set = set(refused)
    ignored = sorted(
        n for n in server if n not in refused_set and (n not in declared_set or _denylisted(n))
    )
    scoped_set = set(worker_scoped)
    return EnvSources(
        legacy=False,
        server=tuple(from_server),
        server_worker_scoped=tuple(n for n in from_server if n in scoped_set),
        worker_env=tuple(from_worker),
        missing=tuple(missing),
        denied=tuple(denied),
        ignored=tuple(ignored),
        refused_server=tuple(refused),
        invalid_missing=invalid_missing,
        invalid_denied=invalid_denied,
    )
