"""Browser regression test for the Environment variables field of the new-task form.

The form used to pre-filter `ORCH_` lines and write the whole typed line into
the field error (`ORCH_ names are reserved ...: ORCH_X=secret`). A line can be a
`NAME=value` holding a secret, and the pre-filter also disagreed with the server
order (token prefix, then name shape, then `ORCH_`). The form now sends the
lines and shows the server 422, which names only the index `payload.task_env[N]`.

The real `_new_task_modal.html` and `app.js` are served next to the create and
fork POST routes, which use the real `AdminCreateTaskRequest` and 422 handler.
Headless Chromium checks the field error and focus, validation result, console
and page URL.

Playwright is NOT a project dependency: without it (or without its Chromium)
the whole module is skipped. To run it:

    uv run --with playwright python -m pytest tests/test_task_env_form_browser.py
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402

from orcaster_server.api.admin_ui import templates  # noqa: E402
from orcaster_server.env_names import TASK_ENV_MAX_ENTRIES  # noqa: E402
from orcaster_server.main import _validation_exception_handler  # noqa: E402
from orcaster_server.schemas.tasks import AdminCreateTaskRequest  # noqa: E402

SERVER_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = SERVER_DIR / "orcaster_server" / "static"

MARK = "SECRETMARK123"
FORK_SOURCE_ID = 42
CREATE_PATH = "/admin/tasks"
FORK_PATH = f"{CREATE_PATH}/{FORK_SOURCE_ID}/fork"


def _build_app(received: list[dict[str, Any]]) -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(RequestValidationError, _validation_exception_handler)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request) -> Any:
        modal = templates.get_template("_new_task_modal.html").render(request=request)
        return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/app.css">
<script>window.htmx = {{ trigger() {{}} }};</script>
<script defer src="/static/app.js"></script></head>
<body><main>{modal}</main></body></html>"""

    @app.post(CREATE_PATH)
    @app.post(FORK_PATH)
    def create(body: AdminCreateTaskRequest) -> dict[str, Any]:
        received.append(body.model_dump(mode="json"))
        return {"task_id": 1, "status": "pending"}

    return app


@pytest.fixture(scope="module")
def received() -> list[dict[str, Any]]:
    return []


@pytest.fixture(scope="module")
def base_url(received: list[dict[str, Any]]) -> Iterator[str]:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(_build_app(received), host="127.0.0.1", port=port, log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("the harness server did not start")
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=5)


@pytest.fixture(scope="module")
def browser() -> Iterator[Any]:
    with sync_api.sync_playwright() as pw:
        try:
            instance = pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - Chromium binary missing
            pytest.skip(f"Playwright Chromium not available: {exc}")
        yield instance
        instance.close()


@pytest.fixture
def page(browser: Any, base_url: str, received: list[dict[str, Any]]) -> Iterator[Any]:
    received.clear()
    context = browser.new_context(viewport={"width": 1100, "height": 900})
    pg = context.new_page()
    errors: list[str] = []
    pg.on("pageerror", lambda exc: errors.append(str(exc)))
    pg.goto(base_url)
    pg.evaluate("() => document.getElementById('new-task-modal').showModal()")
    yield pg
    context.close()
    assert errors == [], errors


def _submit_env(pg: Any, env_text: str, *, close_isolation: bool = False) -> str:
    """Fills a valid task with `env_text` as Environment variables and submits it."""
    pg.fill("#nt-commands", "echo hi")
    pg.evaluate("""() => {
      const iso = document.getElementById('nt-isolation-enabled');
      iso.closest('details').open = true;
      if (!iso.checked) iso.click();
    }""")
    pg.fill("#nt-task-env", env_text)
    if close_isolation:
        pg.locator("details.isolation > summary").click()
    initial_url = pg.url
    pg.click("#nt-submit")
    # A native form submission navigates away. Finish the wait in that case too
    # so the URL assertion catches it directly.
    pg.wait_for_function(
        """initialUrl => {
          if (location.href !== initialUrl) return true;
          return !document.getElementById('nt-submit').hasAttribute('aria-busy');
        }""",
        arg=initial_url,
        timeout=10_000,
    )
    assert pg.url == initial_url
    return pg.text_content("#nt-result") or ""


def _visible_text(pg: Any) -> str:
    """All the text the form shows: field errors and the result line."""
    return pg.evaluate("""() => Array.from(
      document.querySelectorAll('#new-task-form .err, #nt-result'))
      .map(e => e.textContent).join('\\n')""")


@pytest.mark.parametrize(
    ("line", "message", "submit_path"),
    [
        (f"ORCH_X={MARK}", "is not a valid environment variable name", CREATE_PATH),
        (f"glpat-{MARK}", "looks like a credential (known token prefix)", CREATE_PATH),
        (f"A {MARK}", "is not a valid environment variable name", CREATE_PATH),
        (f"ORCH_{MARK}", "may not declare ORCH_ vars", CREATE_PATH),
        (f"ORCH_X={MARK}", "is not a valid environment variable name", FORK_PATH),
    ],
    ids=["orch-eq-value", "token-prefix", "space", "orch-name", "fork-orch-eq-value"],
)
def test_invalid_env_line_names_server_index_without_echo(
    page: Any, received: list[dict[str, Any]], line: str, message: str, submit_path: str
) -> None:
    if submit_path == FORK_PATH:
        page.locator("#new-task-modal").evaluate(
            """(modal, sourceId) => {
              modal.dataset.forkMode = '1';
              modal.dataset.forkSourceId = sourceId;
            }""",
            str(FORK_SOURCE_ID),
        )
    console_messages: list[str] = []
    requests: list[Any] = []
    page.on("console", lambda msg: console_messages.append(msg.text))
    page.on("request", requests.append)
    expected_url = page.url.rstrip("/") + submit_path

    # Blank lines are dropped before sending, so textarea line 4 becomes list index 1.
    env_text = f"\n  API_TOKEN  \n  \n   {line}   \nHOME\n"
    result = _submit_env(page, env_text, close_isolation=True)
    assert all(MARK not in text for text in console_messages), console_messages
    assert [request.url for request in requests if request.method == "POST"] == [expected_url]
    assert result.startswith("Error 422:"), result
    assert f"payload.task_env[1] {message}" in result, result
    shown = _visible_text(page)
    assert MARK not in shown, shown
    assert line.split(MARK)[0] + MARK not in shown
    sync_api.expect(page.locator("#nt-task-env-err")).to_have_text(
        "Check line 4. See the error below."
    )
    sync_api.expect(page.locator("#nt-task-env-err")).to_be_visible()
    field = page.locator("#nt-task-env")
    sync_api.expect(field).to_have_attribute("aria-invalid", "true")
    sync_api.expect(field).to_be_focused()
    sync_api.expect(field).to_have_value(env_text)
    assert received == []


def test_valid_env_retry_clears_field_error_and_sends_trimmed_lines(
    page: Any, received: list[dict[str, Any]]
) -> None:
    _submit_env(page, f"TOKEN={MARK}")
    sync_api.expect(page.locator("#nt-task-env-err")).to_have_text(
        "Check line 1. See the error below."
    )

    result = _submit_env(page, "\n  API_TOKEN  \n\nHOME\n")
    assert result == ""
    assert page.get_attribute("#nt-task-env", "aria-invalid") is None
    assert page.text_content("#nt-task-env-err") == ""
    assert len(received) == 1
    assert received[0]["payload"]["task_env"] == ["API_TOKEN", "HOME"]


def test_env_list_limit_marks_field_without_a_line_number(page: Any) -> None:
    env_text = "\n".join(f"VAR_{index}" for index in range(TASK_ENV_MAX_ENTRIES + 1))
    result = _submit_env(page, env_text)

    assert f"payload.task_env may have at most {TASK_ENV_MAX_ENTRIES} entries" in result
    sync_api.expect(page.locator("#nt-task-env-err")).to_have_text("See the error below.")
    field = page.locator("#nt-task-env")
    sync_api.expect(field).to_have_attribute("aria-invalid", "true")
    sync_api.expect(field).to_be_focused()
