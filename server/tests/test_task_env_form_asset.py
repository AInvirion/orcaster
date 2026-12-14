"""Environment variables field of the new-task form: static surface.

`test_task_env_form_browser.py` covers the position-only field feedback and
server 422 in Chromium. The static checks cover the textarea's error description
and guard against echoing a typed Environment variables line during client-side
validation (#24).
"""

from __future__ import annotations

import re
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
APP_JS = SERVER_DIR / "orcaster_server" / "static" / "app.js"
MODAL_HTML = SERVER_DIR / "orcaster_server" / "templates" / "_new_task_modal.html"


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
    assert "taskEnvField = document.getElementById('nt-task-env')" in body
    assert "taskEnvText = isolationEnabled ? taskEnvField.value : ''" in body
    assert "taskEnv = parseLines(taskEnvText)" in body
    assert "payload.task_env = taskEnv" in body


def test_environment_variables_textarea_describes_its_error() -> None:
    template = MODAL_HTML.read_text(encoding="utf-8")
    textarea = re.search(r'<textarea\b[^>]*\bid="nt-task-env"[^>]*>', template)
    assert textarea is not None
    assert 'aria-describedby="nt-task-env-err"' in textarea.group()
