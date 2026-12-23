"""Validation and normalization of `WEBAUTHN_ORIGIN` when loading Settings.

Complements the CSRF check by `Origin`. `orcaster_server/auth/origin.py::same_origin`
compares the `Origin` header with `WEBAUTHN_ORIGIN` by exact equality, and a browser
sends the serialized origin: lowercase scheme and host, no default port for the
scheme, no path. A config value with `:443`, with uppercase letters or with a path
matches no real `Origin`, so every cookie-authenticated POST answers 403 and the
passkey login is broken as well.

Two kinds of assertion in this file:

- what can be normalized without guessing (uppercase, default port, trailing
  slash, whitespace) is normalized, and the proof that this works is that
  `same_origin` accepts a browser `Origin` against the normalized value;
- what cannot (path, query, fragment, userinfo, another scheme, missing host,
  invalid port) fails startup with an error that names the variable and the
  value received.
"""

from __future__ import annotations

import logging

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from starlette.requests import Request

from orcaster_server import main as main_module
from orcaster_server.auth.origin import same_origin
from orcaster_server.config import (
    Settings,
    canonical_origin,
    canonical_rp_id,
    webauthn_rp_id_is_ip_address,
    webauthn_rp_id_mismatch,
)
from orcaster_server.task_secrets import keyring

# (value written by the operator, canonical origin sent by the browser)
NORMALIZED = [
    ("http://localhost:8000", "http://localhost:8000"),
    ("http://localhost:8000/", "http://localhost:8000"),
    ("  https://orcaster.example.com  ", "https://orcaster.example.com"),
    ("https://Orcaster.Example.COM", "https://orcaster.example.com"),
    ("HTTPS://ORCASTER.EXAMPLE.COM/", "https://orcaster.example.com"),
    ("https://orcaster.example.com:443", "https://orcaster.example.com"),
    ("https://orcaster.example.com:443/", "https://orcaster.example.com"),
    ("http://orcaster.example.com:80", "http://orcaster.example.com"),
    # A port that is not the scheme default DOES appear in the `Origin`.
    ("https://orcaster.example.com:8443", "https://orcaster.example.com:8443"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    # IPv6: `hostname` returns it without brackets, and an origin includes them.
    ("http://[::1]:8000", "http://[::1]:8000"),
    ("http://[::1]:80", "http://[::1]"),
    ("HTTP://[::1]", "http://[::1]"),
    # An empty port is the scheme default.
    ("https://orcaster.example.com:", "https://orcaster.example.com"),
]
NORMALIZED_IDS = [value.strip() or "empty" for value, _ in NORMALIZED]

REFUSED = [
    ("", "empty"),
    ("   ", "whitespace"),
    ("/", "just-a-slash"),
    ("https://orcaster.example.com/dashboard", "path"),
    ("https://orcaster.example.com/dashboard/", "path-trailing-slash"),
    ("https://orcaster.example.com?next=/admin/", "query"),
    ("https://orcaster.example.com#top", "fragment"),
    ("https://user:pass@orcaster.example.com", "userinfo"),
    ("https://user@orcaster.example.com", "username"),
    ("orcaster.example.com", "no-scheme"),
    ("orcaster.example.com:8000", "host-port-no-scheme"),
    ("//orcaster.example.com", "scheme-relative"),
    ("ftp://orcaster.example.com", "other-scheme"),
    ("file:///srv/orcaster", "file-scheme"),
    ("https://", "no-host"),
    ("https:", "scheme-only"),
    ("https://orcaster.example.com:abc", "port-not-a-number"),
    ("https://orcaster.example.com:99999", "port-out-of-range"),
    ("https://orcaster.example.com:0", "port-zero"),
]
REFUSED_IDS = [name for _, name in REFUSED]


def _post_from(origin: str) -> Request:
    """A browser POST with the `Origin` header that browser sends."""
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/admin/workspaces/rename",
            "query_string": b"",
            "headers": [(b"origin", origin.encode())],
        }
    )


def test_webauthn_origin_default() -> None:
    """Without env, the default is still the dev one and is already canonical."""
    assert Settings().webauthn_origin == "http://localhost:8000"


@pytest.mark.parametrize(("value", "expected"), NORMALIZED, ids=NORMALIZED_IDS)
def test_webauthn_origin_normalized_at_load(monkeypatch, value: str, expected: str) -> None:
    monkeypatch.setenv("WEBAUTHN_ORIGIN", value)
    assert Settings().webauthn_origin == expected


@pytest.mark.parametrize(("value", "expected"), NORMALIZED, ids=NORMALIZED_IDS)
def test_browser_origin_matches_the_normalized_setting(
    monkeypatch, value: str, expected: str
) -> None:
    """The reason to normalize: the CSRF check accepts the POST from its own origin.

    This is the path the client takes (`require_session` and
    `AuthOriginCheckMiddleware` call this `same_origin` with
    `settings.webauthn_origin`), not just the shape of the string.
    """
    monkeypatch.setenv("WEBAUTHN_ORIGIN", value)
    settings = Settings()
    assert same_origin(_post_from(expected), settings.webauthn_origin) is True


@pytest.mark.parametrize(("value", "expected"), NORMALIZED, ids=NORMALIZED_IDS)
def test_a_foreign_origin_is_still_refused(monkeypatch, value: str, expected: str) -> None:
    """Control for the test above: `same_origin` does not accept just anything.

    Without this, a `same_origin` that always returned True would pass anyway.
    """
    monkeypatch.setenv("WEBAUTHN_ORIGIN", value)
    settings = Settings()
    assert same_origin(_post_from("https://evil.example"), settings.webauthn_origin) is False


@pytest.mark.parametrize(("value", "name"), REFUSED, ids=REFUSED_IDS)
def test_webauthn_origin_refused_at_load(monkeypatch, value: str, name: str) -> None:
    """A value that could never match an `Origin` fails startup."""
    monkeypatch.setenv("WEBAUTHN_ORIGIN", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    message = str(excinfo.value)
    assert "WEBAUTHN_ORIGIN" in message
    # The operator must be able to read which value was rejected and what is expected.
    assert repr(value.strip()) in message
    assert "scheme://host[:port]" in message


def test_canonical_origin_names_the_variable_it_was_given() -> None:
    """The error names the variable the caller passes, not a fixed one."""
    with pytest.raises(ValueError, match="SOME_OTHER_ORIGIN"):
        canonical_origin("https://host/path", env_name="SOME_OTHER_ORIGIN")


def test_canonical_origin_is_idempotent() -> None:
    """Normalizing an already canonical value does not change it."""
    for _, expected in NORMALIZED:
        assert canonical_origin(expected, env_name="WEBAUTHN_ORIGIN") == expected


@pytest.mark.parametrize(
    "value",
    [
        "https://Bücher.Example",
        "https://bücher.example",
        "https://xn--bcher-kva.example",
        "https://XN--BCHER-KVA.example:443/",
    ],
)
def test_internationalized_host_becomes_punycode(value: str) -> None:
    """Unicode and punycode spellings give the origin a browser sends."""
    assert canonical_origin(value, env_name="WEBAUTHN_ORIGIN") == "https://xn--bcher-kva.example"


def test_internationalized_host_keeps_port_and_non_transitional_sharp_s() -> None:
    """UTS 46 non-transitional: `ß` is kept (punycode), not mapped to `ss`."""
    assert (
        canonical_origin("http://Faß.de:8080", env_name="WEBAUTHN_ORIGIN")
        == "http://xn--fa-hia.de:8080"
    )


def test_internationalized_host_matches_browser_origin(monkeypatch) -> None:
    monkeypatch.setenv("WEBAUTHN_ORIGIN", "https://bücher.example")
    settings = Settings()
    assert same_origin(_post_from("https://xn--bcher-kva.example"), settings.webauthn_origin)


@pytest.mark.parametrize("value", ["https://ü..example", "https://-ü.example"])
def test_unconvertible_unicode_host_is_refused(monkeypatch, value: str) -> None:
    with pytest.raises(ValueError, match="WEBAUTHN_ORIGIN"):
        canonical_origin(value, env_name="WEBAUTHN_ORIGIN")
    monkeypatch.setenv("WEBAUTHN_ORIGIN", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert "WEBAUTHN_ORIGIN" in str(excinfo.value)


@pytest.mark.parametrize("value", ["https://host?", "https://host#"])
def test_empty_query_or_fragment_is_dropped(value: str) -> None:
    """An empty `?` or `#` is accepted and dropped (`urlsplit` reports it absent)."""
    assert canonical_origin(value, env_name="WEBAUTHN_ORIGIN") == "https://host"


# --- WEBAUTHN_RP_ID (#86) -----------------------------------------------------


def test_webauthn_rp_id_default() -> None:
    assert Settings().webauthn_rp_id == "localhost"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("orcaster.example.com", "orcaster.example.com"),
        ("  Orcaster.Example.COM. ", "orcaster.example.com"),
        ("bücher.example", "xn--bcher-kva.example"),
        ("Bücher.Example", "xn--bcher-kva.example"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("faß.de", "xn--fa-hia.de"),
        # U+3002 maps to "." only during the conversion: no trailing dot may remain.
        ("example.com\u3002", "example.com"),
        ("bücher.example\u3002", "xn--bcher-kva.example"),
    ],
)
def test_webauthn_rp_id_canonical_at_load(monkeypatch, value: str, expected: str) -> None:
    """The RP ID uses the same ASCII form as the origin host, so the rpIdHash matches."""
    monkeypatch.setenv("WEBAUTHN_RP_ID", value)
    assert Settings().webauthn_rp_id == expected
    assert canonical_rp_id(expected) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "https://orcaster.example.com",
        "orcaster.example.com:443",
        "orcaster.example.com/login",
        "user@orcaster.example.com",
        "ü..example",
        "-ü.example",
        # Empty labels in an ASCII value (#131).
        "a..b",
        "orcaster..example.com",
        ".example.com",
        "a..b.",
    ],
)
def test_webauthn_rp_id_refused_at_load(monkeypatch, value: str) -> None:
    monkeypatch.setenv("WEBAUTHN_RP_ID", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert "WEBAUTHN_RP_ID" in str(excinfo.value)


@pytest.mark.parametrize(
    "value",
    [
        # ASCII values that are no host name get the IDNA checks too (#226).
        "a b.com",
        "-a.com",
        "a.-b.com",
        "a-.com",
        "xn--.com",
        "a!b.com",
        "a" * 64 + ".com",
        "a_b.example.com",
        "xn--a.com",
        ".".join(["a" * 63] * 4) + ".com",
    ],
)
def test_webauthn_rp_id_ascii_non_host_name_refused_at_load(monkeypatch, value: str) -> None:
    """The startup error names the variable, the value and the reason."""
    monkeypatch.setenv("WEBAUTHN_RP_ID", value)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    message = str(excinfo.value)
    assert "WEBAUTHN_RP_ID" in message
    assert "not a valid host name" in message
    assert repr(value) in message


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("localhost", "localhost"),
        ("ORCASTER.example.com.", "orcaster.example.com"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("a" * 63 + ".com", "a" * 63 + ".com"),
        ("a-b.example.com", "a-b.example.com"),
        # Hyphens in the 3rd and 4th position of a non-`xn--` label: real hosts
        # (`r3---sn-...`) that browsers accept, so they must keep starting.
        ("r3---sn-abc.example.com", "r3---sn-abc.example.com"),
        ("ab--c.com", "ab--c.com"),
    ],
)
def test_webauthn_rp_id_ascii_host_names_still_accepted(
    monkeypatch, value: str, expected: str
) -> None:
    monkeypatch.setenv("WEBAUTHN_RP_ID", value)
    assert Settings().webauthn_rp_id == expected


@pytest.mark.parametrize("value", ["1.2.3.4", "127.0.0.1"])
def test_ip_address_rp_id_is_reported_but_starts(monkeypatch, value: str) -> None:
    """An IP address is a startup WARNING that names the reason, never a startup error."""
    monkeypatch.setenv("WEBAUTHN_RP_ID", value)
    monkeypatch.setenv("WEBAUTHN_ORIGIN", f"http://{value}:8000")
    s = Settings()
    assert s.webauthn_rp_id == value
    problem = webauthn_rp_id_is_ip_address(s.webauthn_rp_id)
    assert problem is not None
    assert "WEBAUTHN_RP_ID" in problem and "IP address" in problem


@pytest.mark.parametrize("value", ["127.1", "0x7f.0.0.1", "1.2.3.04", "999.1.1.1", "a.123"])
def test_rp_id_ending_in_a_number_is_reported(value: str) -> None:
    """Browsers read a host whose last label is a number as an IPv4 address."""
    assert canonical_rp_id(value) == value
    problem = webauthn_rp_id_is_ip_address(value)
    assert problem is not None
    assert "IP address" in problem


@pytest.mark.parametrize(
    "value", ["localhost", "orcaster.example.com", "1.2.3.example", "a.0xz", "123.example"]
)
def test_domain_rp_id_is_not_reported_as_ip_address(value: str) -> None:
    assert webauthn_rp_id_is_ip_address(value) is None


@pytest.mark.parametrize(
    ("rp_id", "origin"),
    [
        ("localhost", "http://localhost:8000"),
        ("orcaster.example.com", "https://orcaster.example.com"),
        ("example.com", "https://orcaster.example.com"),
        ("bücher.example", "https://login.bücher.example"),
    ],
)
def test_rp_id_matching_the_origin_has_no_mismatch(monkeypatch, rp_id: str, origin: str) -> None:
    monkeypatch.setenv("WEBAUTHN_RP_ID", rp_id)
    monkeypatch.setenv("WEBAUTHN_ORIGIN", origin)
    s = Settings()
    assert webauthn_rp_id_mismatch(s.webauthn_rp_id, s.webauthn_origin) is None


@pytest.mark.parametrize(
    ("rp_id", "origin"),
    [
        ("localhost", "http://127.0.0.1:8000"),
        ("orcaster.example.com", "https://example.com"),
        ("ample.com", "https://example.com"),
        ("other.example", "https://orcaster.example.com"),
    ],
)
def test_rp_id_not_serving_the_origin_is_reported_but_starts(
    monkeypatch, rp_id: str, origin: str
) -> None:
    """A mismatch is reported (a startup WARNING), never a startup error."""
    monkeypatch.setenv("WEBAUTHN_RP_ID", rp_id)
    monkeypatch.setenv("WEBAUTHN_ORIGIN", origin)
    s = Settings()
    problem = webauthn_rp_id_mismatch(s.webauthn_rp_id, s.webauthn_origin)
    assert problem is not None
    assert "WEBAUTHN_RP_ID" in problem and "WEBAUTHN_ORIGIN" in problem


# --- Startup log of the RP ID checks (#246) ------------------------------------


@pytest.fixture
def rp_id_lifespan_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real lifespan without a database, migrations, signing key or background tasks."""
    monkeypatch.setattr(main_module.settings, "database_url", None)
    monkeypatch.setattr(main_module.settings, "task_secrets_keys_path", None)
    monkeypatch.setattr(main_module.settings, "migrate_on_startup", False)
    monkeypatch.setattr(main_module.settings, "housekeeping_enabled", False)
    monkeypatch.setattr(main_module.settings, "sse_enabled", False)
    monkeypatch.setattr(main_module.signing, "is_signing_configured", lambda: True)
    monkeypatch.setattr(main_module.signing, "validate_signing_config", lambda: None)
    monkeypatch.setattr(main_module.storage, "ensure_artifacts_root", lambda p: None)
    keyring.reset_keyring_cache()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rp_id", "origin", "ip_warning", "mismatch_warning"),
    [
        ("127.0.0.1", "http://127.0.0.1:8000", True, False),
        ("other.example", "https://orcaster.example.com", False, True),
        ("localhost", "http://localhost:8000", False, False),
    ],
    ids=["ip-address", "mismatch", "matching"],
)
async def test_lifespan_logs_the_rp_id_warnings(
    rp_id_lifespan_env: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rp_id: str,
    origin: str,
    ip_warning: bool,
    mismatch_warning: bool,
) -> None:
    """The lifespan logs each RP ID problem as a WARNING and still starts."""
    monkeypatch.setenv("WEBAUTHN_RP_ID", rp_id)
    monkeypatch.setenv("WEBAUTHN_ORIGIN", origin)
    loaded = Settings()
    monkeypatch.setattr(main_module.settings, "webauthn_rp_id", loaded.webauthn_rp_id)
    monkeypatch.setattr(main_module.settings, "webauthn_origin", loaded.webauthn_origin)
    ip_problem = webauthn_rp_id_is_ip_address(loaded.webauthn_rp_id)
    mismatch_problem = webauthn_rp_id_mismatch(loaded.webauthn_rp_id, loaded.webauthn_origin)
    assert (ip_problem is not None) is ip_warning
    assert (mismatch_problem is not None) is mismatch_warning

    started = False
    with caplog.at_level(logging.INFO, logger="orcaster_server.main"):
        async with main_module.lifespan(FastAPI()):
            started = True
    assert started

    rp_id_warnings = [
        r.getMessage()
        for r in caplog.records
        if r.name == "orcaster_server.main"
        and r.levelno == logging.WARNING
        and "WEBAUTHN_RP_ID" in r.getMessage()
    ]
    expected = [f"lifespan: {p}" for p in (ip_problem, mismatch_problem) if p is not None]
    assert rp_id_warnings == expected
