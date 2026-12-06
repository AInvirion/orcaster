from __future__ import annotations

import stat
from pathlib import Path

import pytest

from orcaster_worker.config import Settings
from orcaster_worker.main import ensure_credentials
from orcaster_worker.state import Credentials, load, protect_existing_state, save


def test_task_uid_isolation_defaults_to_off(monkeypatch):
    monkeypatch.delenv("ORCH_TASK_ISOLATION", raising=False)
    settings = Settings(_env_file=None)
    assert settings.task_isolation == "off"
    assert settings.resolved_cache_root() == Path("/var/cache/orcaster")


def test_task_uid_isolation_uses_a_separate_cache_volume(monkeypatch):
    monkeypatch.setenv("ORCH_TASK_ISOLATION", "uid")
    settings = Settings(_env_file=None)
    assert settings.resolved_cache_root() == Path("/var/cache/orcaster-task")


async def test_opt_in_keeps_the_existing_enrollment(tmp_path):
    class API:
        def set_credentials(self, worker_id, api_key):
            self.creds = Credentials(worker_id, api_key)

    api = API()
    state_dir = tmp_path / "state"
    creds = Credentials("existing-worker", "test-key")
    save(state_dir, creds)
    path = state_dir / "state.json"
    path.chmod(0o644)
    before = path.stat()

    settings = Settings(_env_file=None, state_dir=state_dir, task_isolation="uid")
    assert await ensure_credentials(api, settings) == creds
    assert load(state_dir) == api.creds == creds
    assert path.stat().st_ino == before.st_ino
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


async def test_default_does_not_change_existing_state_permissions(tmp_path):
    class API:
        def set_credentials(self, worker_id, api_key):
            self.creds = Credentials(worker_id, api_key)

    api = API()
    state_dir = tmp_path / "state"
    creds = Credentials("existing-worker", "test-key")
    save(state_dir, creds)
    path = state_dir / "state.json"
    path.chmod(0o644)
    before = path.stat()

    assert await ensure_credentials(api, Settings(_env_file=None, state_dir=state_dir)) == creds
    assert path.stat().st_uid == before.st_uid
    assert path.stat().st_gid == before.st_gid
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


def test_uid_migration_refuses_a_symlink_as_state_file(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    target = tmp_path / "unrelated"
    target.write_text("unrelated")
    target.chmod(0o644)
    (state_dir / "state.json").symlink_to(target)

    with pytest.raises(OSError):
        protect_existing_state(state_dir)

    assert target.read_text() == "unrelated"
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
