"""Task secrets over a cleartext `ORCH_BASE_URL` (#70).

The server delivers stored secrets inside the `/poll` response. With an `http`
URL to a host that is not loopback, they cross the network in cleartext. In this
release the worker warns at startup and for each task that carries secrets; it
never logs the values, and loopback or container-host URLs log nothing.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from orcaster_worker.config import Settings
from orcaster_worker.poll import PollTaskPayload
from orcaster_worker.transport_security import secrets_sent_in_cleartext

SECRET = "hf_server_value_0123456789"
WID = "11111111-1111-1111-1111-111111111111"


@pytest.mark.parametrize(
    "url",
    [
        "http://orcaster.example.com",
        "http://orcaster.example.com:8000/",
        "http://10.0.0.5:8000",
        "http://192.168.1.10",
        "http://[2001:db8::1]:8000",
        "HTTP://Orcaster.Example.com",
        "http://localhost.example.com",
    ],
)
def test_http_to_remote_host_is_cleartext(url: str) -> None:
    assert secrets_sent_in_cleartext(url)


@pytest.mark.parametrize(
    "url",
    [
        "https://orcaster.example.com",
        "https://10.0.0.5:8443",
        "http://localhost:8000",
        "http://LOCALHOST",
        "http://worker.localhost:8000",
        "http://127.0.0.1:8000",
        "http://127.10.20.30",
        "http://[::1]:8000",
        "http://host.containers.internal:8000",
        "http://host.docker.internal:8000",
    ],
)
def test_https_loopback_and_container_host_are_not_cleartext(url: str) -> None:
    assert not secrets_sent_in_cleartext(url)


def _settings(tmp_path: Path, url: str, **extra: Any) -> Settings:
    return Settings(BASE_URL=url, state_dir=tmp_path, **extra)


def test_allow_insecure_secrets_reads_orch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORCH_ALLOW_INSECURE_SECRETS", "true")
    assert Settings(state_dir=tmp_path).allow_insecure_secrets is True
    monkeypatch.delenv("ORCH_ALLOW_INSECURE_SECRETS")
    assert Settings(state_dir=tmp_path, _env_file=None).allow_insecure_secrets is False


# --- Startup ------------------------------------------------------------------


def test_startup_warns_for_remote_http(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    from orcaster_worker.main import _warn_if_secrets_in_cleartext

    with caplog.at_level(logging.INFO):
        _warn_if_secrets_in_cleartext(_settings(tmp_path, "http://orcaster.example.com:8000"))
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    message = record.getMessage()
    assert "cleartext" in message
    assert "https://" in message
    assert "ORCH_ALLOW_INSECURE_SECRETS" in message


@pytest.mark.parametrize(
    "url",
    [
        "https://orcaster.example.com",
        "http://localhost:8000",
        "http://host.containers.internal:8000",
    ],
)
def test_startup_silent_for_https_and_local(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, url: str
) -> None:
    from orcaster_worker.main import _warn_if_secrets_in_cleartext

    with caplog.at_level(logging.DEBUG):
        _warn_if_secrets_in_cleartext(_settings(tmp_path, url))
    assert caplog.records == []


def test_startup_with_opt_in_logs_one_info_line(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from orcaster_worker.main import _warn_if_secrets_in_cleartext

    settings = _settings(tmp_path, "http://orcaster.example.com", ALLOW_INSECURE_SECRETS=True)
    with caplog.at_level(logging.INFO):
        _warn_if_secrets_in_cleartext(settings)
    [record] = caplog.records
    assert record.levelno == logging.INFO
    assert "ORCH_ALLOW_INSECURE_SECRETS=true" in record.getMessage()


async def test_run_calls_the_startup_check(tmp_path: Path) -> None:
    """`run()` wires the check right after the memory-cap guard."""
    from orcaster_worker import main as main_mod

    class _Stop(Exception):
        pass

    def _stop(settings: Settings) -> None:
        raise _Stop

    settings = _settings(tmp_path, "http://orcaster.example.com")
    with (
        patch.object(main_mod, "_warn_if_secrets_in_cleartext", side_effect=_stop) as check,
        patch.object(main_mod, "_warn_if_memory_cap_missing"),
        pytest.raises(_Stop),
    ):
        await main_mod.run(settings)
    check.assert_called_once_with(settings)


# --- Per task -----------------------------------------------------------------


def _task(secrets: dict[str, str]) -> PollTaskPayload:
    return PollTaskPayload(
        task_id=42,
        command="__run_batch__",
        payload={"requirements": [], "commands": ["echo hi"], "task_env": list(secrets)},
        created_at="2026-10-26T00:00:00Z",
        delivery_mode="claim",
        signed=True,
        signature=None,
        idempotency_key=None,
        worker_id=WID,
        target_worker_id=None,
        lease_token="lease-42",
        lease_expires_at="2030-01-01T00:00:00Z",
        secrets=secrets,
    )


async def _dispatch(settings: Settings, task: PollTaskPayload) -> list[PollTaskPayload]:
    """Run `_dispatch_poll_task` with a valid signature and a stubbed executor."""
    from orcaster_worker import main as main_mod

    ran: list[PollTaskPayload] = []

    async def _fake_run_external(api, settings, busy, stop, task):
        ran.append(task)

    with (
        patch.object(main_mod, "_verify_poll_task_signature", return_value=True),
        patch.object(main_mod, "_run_external", new=_fake_run_external),
    ):
        await main_mod._dispatch_poll_task(
            object(),  # type: ignore[arg-type]
            settings,
            main_mod.BusyState(),
            asyncio.Event(),
            task,
        )
    return ran


async def test_task_with_secrets_over_remote_http_warns_and_still_runs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings(tmp_path, "http://orcaster.example.com")
    with caplog.at_level(logging.DEBUG, logger="orcaster.worker"):
        ran = await _dispatch(settings, _task({"API_TOKEN": SECRET}))
    # This release only warns: the task runs.
    assert len(ran) == 1
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert "task_id=42" in message
    assert "cleartext" in message
    assert all(SECRET not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    ("url", "secrets", "extra"),
    [
        ("http://localhost:8000", {"API_TOKEN": SECRET}, {}),
        ("http://host.containers.internal:8000", {"API_TOKEN": SECRET}, {}),
        ("https://orcaster.example.com", {"API_TOKEN": SECRET}, {}),
        ("http://orcaster.example.com", {}, {}),
        ("http://orcaster.example.com", {"API_TOKEN": SECRET}, {"ALLOW_INSECURE_SECRETS": True}),
    ],
    ids=["loopback", "container-host", "https", "no-secrets", "opt-in"],
)
async def test_task_without_cleartext_risk_logs_no_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    url: str,
    secrets: dict[str, str],
    extra: dict[str, Any],
) -> None:
    settings = _settings(tmp_path, url, **extra)
    with caplog.at_level(logging.WARNING, logger="orcaster.worker"):
        ran = await _dispatch(settings, _task(secrets))
    assert len(ran) == 1
    assert not [r for r in caplog.records if "cleartext" in r.getMessage()]
