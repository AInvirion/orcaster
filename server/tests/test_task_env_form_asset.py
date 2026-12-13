"""Environment variables field of the new-task form: static surface.

The real behaviour (the form sends the lines and shows only the server 422,
which names `payload.task_env[N]` and never the line) is covered by
`test_task_env_form_browser.py`, which needs Playwright and is skipped without
it. What is pinned here always runs: `submitNewTask` must not write a typed
Environment variables line into a client-side error (#24).
"""

from __future__ import annotations

import re
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
APP_JS = SERVER_DIR / "orcaster_server" / "static" / "app.js"


def _balanced(source: str, start: int, open_ch: str, close_ch: str) -> str:
    """The text from `source[start]` (an `open_ch`) to its matching `close_ch`."""
    depth = 0
    for i in range(start, len(source)):
        if source[i] == open_ch:
            depth += 1
        elif source[i] == close_ch:
            depth -= 1
            if depth == 0:
                return source[start : i + 1]
    raise AssertionError(f"no closing {close_ch!r} after offset {start}")


def _submit_new_task() -> str:
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function submitNewTask(")
    return _balanced(source, source.index("{", start), "{", "}")


def _fail_calls(body: str) -> list[str]:
    return [_balanced(body, m.end() - 1, "(", ")") for m in re.finditer(r"\bfail\(", body)]


def test_fail_calls_are_found() -> None:
    # Guards the guard: if the helper is renamed, the checks below must not pass empty.
    assert len(_fail_calls(_submit_new_task())) >= 3


def test_no_client_error_repeats_an_environment_variables_line() -> None:
    for call in _fail_calls(_submit_new_task()):
        assert "taskEnv" not in call, call
        assert "nt-task-env').value" not in call, call
        if "nt-task-env-err" in call:
            # A fixed text is fine; an interpolated one can carry a NAME=value secret.
            assert "${" not in call and "+" not in call, call


def test_environment_variables_lines_are_sent_unfiltered() -> None:
    body = _submit_new_task()
    assert "taskEnv = parseLines(document.getElementById('nt-task-env').value)" in body
    assert "payload.task_env = taskEnv" in body
