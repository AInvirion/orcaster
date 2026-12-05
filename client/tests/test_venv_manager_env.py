from pathlib import Path

from orcaster_worker.venv_manager import _build_env


def _src(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("ORCH_API_KEY", "orch_x")
    monkeypatch.setenv("HOME", "/home/orcaster")


def test_build_env_legacy_none_keeps_secrets(monkeypatch):
    _src(monkeypatch)
    env = _build_env(Path("/tmp/venv"), None)
    assert env["GITHUB_TOKEN"] == "ghp_x"
    assert env["ORCH_API_KEY"] == "orch_x"
    assert env["VIRTUAL_ENV"] == "/tmp/venv"
    assert env["PATH"].startswith("/tmp/venv/bin")


def test_build_env_strict_scrubs_secrets(monkeypatch):
    _src(monkeypatch)
    env = _build_env(Path("/tmp/venv"), ["GITHUB_TOKEN"])
    assert env["GITHUB_TOKEN"] == "ghp_x"  # declared
    assert "ORCH_API_KEY" not in env  # denylist
    assert env["VIRTUAL_ENV"] == "/tmp/venv"
    assert env["PATH"].startswith("/tmp/venv/bin")


def test_build_env_strict_empty_has_no_secrets(monkeypatch):
    _src(monkeypatch)
    env = _build_env(Path("/tmp/venv"), [])
    assert "GITHUB_TOKEN" not in env
    assert "ORCH_API_KEY" not in env
    assert env["HOME"] == "/home/orcaster"


def _proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://proxy-a:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("http_proxy", "http://proxy-b:3128")


def test_build_env_strict_injects_proxy_both_cases(monkeypatch):
    _proxy(monkeypatch)
    env = _build_env(Path("/tmp/venv"), [])
    assert env["HTTPS_PROXY"] == env["https_proxy"] == "http://proxy-a:3128"
    assert env["HTTP_PROXY"] == env["http_proxy"] == "http://proxy-a:3128"
    assert env["NO_PROXY"] == env["no_proxy"] == "localhost"


def test_build_env_legacy_unchanged_with_proxy(monkeypatch):
    _proxy(monkeypatch)
    env = _build_env(Path("/tmp/venv"), None)
    assert env["http_proxy"] == "http://proxy-b:3128"
    assert "https_proxy" not in env


def test_build_env_no_proxy_without_worker_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "http_proxy"):
        monkeypatch.delenv(name, raising=False)
    env = _build_env(Path("/tmp/venv"), [])
    assert not any(k.lower().endswith("_proxy") for k in env)


def test_uv_setup_env_matches_task_env(monkeypatch):
    # `_spawn_uv` builds its env with the same function as the task commands.
    from orcaster_worker.task_env import build_scrubbed_base_env

    _proxy(monkeypatch)
    base = build_scrubbed_base_env([])
    task = _build_env(Path("/tmp/venv"), [])
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy"):
        assert base[name] == task[name]
