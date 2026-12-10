from __future__ import annotations

import errno
import stat
from pathlib import Path

import pytest

from orcaster_worker import artifacts, main
from orcaster_worker.config import Settings
from orcaster_worker.main import ensure_credentials
from orcaster_worker.state import Credentials, load, protect_existing_state, save
from orcaster_worker.task_user import ArtifactRejectedError, check_uid_uv_cache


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


# --- Artifact collection in UID mode -----------------------------------------
#
# `open_task_artifact` needs the Linux filesystem IDs, so these tests replace it
# and check only how its errors are classified.


def _artifact_opener(failures: dict[str, BaseException]):
    def opener(path: Path):
        failure = failures.get(path.name)
        if failure is not None:
            raise failure
        return path.open("rb")

    return opener


def _artifacts(tmp_path: Path, *names: str) -> Path:
    directory = tmp_path / "artifacts"
    directory.mkdir()
    for name in names:
        (directory / name).write_text(name)
    return directory


@pytest.mark.parametrize(
    "failure",
    [
        ArtifactRejectedError("artifact must be a task-owned regular file"),
        OSError(errno.ELOOP, "symlink"),
        OSError(errno.ENOENT, "vanished"),
        OSError(errno.ENOTDIR, "parent replaced"),
        OSError(errno.ENXIO, "replaced by a socket"),
    ],
)
def test_uid_collection_skips_rejected_or_replaced_paths(tmp_path, monkeypatch, failure):
    directory = _artifacts(tmp_path, "kept.txt", "replaced.txt")
    monkeypatch.setattr(
        artifacts, "open_task_artifact", _artifact_opener({"replaced.txt": failure})
    )

    files = artifacts.collect_artifacts(directory, include=["**/*"], exclude=[], task_owned=True)

    assert [f.rel_path for f in files] == ["kept.txt"]


@pytest.mark.parametrize(
    "failure",
    [
        OSError(errno.EIO, "Input/output error"),
        PermissionError(errno.EACCES, "Permission denied"),
        PermissionError("cannot set task filesystem IDs; check SETUID and SETGID"),
    ],
)
def test_uid_collection_reports_a_selected_file_it_cannot_read(tmp_path, monkeypatch, failure):
    directory = _artifacts(tmp_path, "kept.txt", "unreadable.txt")
    monkeypatch.setattr(
        artifacts, "open_task_artifact", _artifact_opener({"unreadable.txt": failure})
    )

    with pytest.raises(artifacts.ArtifactReadError) as raised:
        artifacts.collect_artifacts(directory, include=["**/*"], exclude=[], task_owned=True)

    assert raised.value.rel_paths == ["unreadable.txt"]
    assert [f.rel_path for f in raised.value.readable] == ["kept.txt"]


def test_uid_collection_ignores_an_unreadable_file_that_is_not_selected(tmp_path, monkeypatch):
    directory = _artifacts(tmp_path, "kept.txt", "unreadable.log")
    monkeypatch.setattr(
        artifacts,
        "open_task_artifact",
        _artifact_opener({"unreadable.log": OSError(errno.EIO, "Input/output error")}),
    )

    files = artifacts.collect_artifacts(
        directory, include=["**/*"], exclude=["*.log"], task_owned=True
    )

    assert [f.rel_path for f in files] == ["kept.txt"]


class _RecordingAPI:
    def __init__(self):
        self.uploaded: list[str] = []

    async def upload_artifacts(self, task_id, *, lease_token, files, timeout, task_owned):
        self.uploaded += [rel_path for rel_path, _, _ in files]


async def _upload_with_read_error(tmp_path, monkeypatch, *, names, required):
    directory = _artifacts(tmp_path, *names)
    monkeypatch.setattr(
        artifacts,
        "open_task_artifact",
        _artifact_opener({"unreadable.txt": OSError(errno.EIO, "Input/output error")}),
    )
    # The filesystem IDs are Linux-only; the classification under test is not.
    monkeypatch.setattr(
        main, "task_fs_call", lambda _isolated, function, *a, **kw: function(*a, **kw)
    )
    api = _RecordingAPI()
    ok = await main._upload_artifacts(
        api,
        task_id=88,
        lease_token="lease",
        artifacts_dir=directory,
        spec=artifacts.ArtifactsSpec(enabled=True, required=required),
        max_request_bytes=1024,
        task_owned=True,
    )
    return ok, api.uploaded


async def test_unreadable_only_output_fails_a_required_artifact_task(tmp_path, monkeypatch):
    ok, uploaded = await _upload_with_read_error(
        tmp_path, monkeypatch, names=["unreadable.txt"], required=True
    )

    assert ok is False
    assert uploaded == []
    assert main._finalize_status("completed", artifacts_ok=ok, required=True) == "failed"


async def test_unreadable_output_fails_a_required_artifact_task_with_other_outputs(
    tmp_path, monkeypatch
):
    ok, _ = await _upload_with_read_error(
        tmp_path, monkeypatch, names=["kept.txt", "unreadable.txt"], required=True
    )

    assert ok is False


async def test_unreadable_output_is_best_effort_when_artifacts_are_optional(tmp_path, monkeypatch):
    ok, uploaded = await _upload_with_read_error(
        tmp_path, monkeypatch, names=["kept.txt", "unreadable.txt"], required=False
    )

    assert ok is True
    assert uploaded == ["kept.txt"]


# --- uv cache containment in UID mode ------------------------------------------


@pytest.mark.parametrize(
    "uv_cache",
    [
        "/srv/task-cache/../shared/uv",
        "/srv/task-cache/uv/../../shared/uv",
        "/srv/shared/uv",
        "/srv/task-cache-other/uv",
        "uv",
    ],
)
def test_uid_mode_refuses_a_uv_cache_outside_the_task_cache(uv_cache):
    with pytest.raises(ValueError, match="uv cache"):
        check_uid_uv_cache(Path(uv_cache), Path("/srv/task-cache"))


@pytest.mark.parametrize("uv_cache", [None, "/srv/task-cache/uv", "/srv/task-cache/a/b"])
def test_uid_mode_accepts_a_uv_cache_inside_the_task_cache(uv_cache):
    check_uid_uv_cache(Path(uv_cache) if uv_cache else None, Path("/srv/task-cache"))
