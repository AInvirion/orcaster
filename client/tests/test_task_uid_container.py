"""Run with the worker image and disposable data/cache volumes.

Run once with ORCASTER_TEST_TASK_UID=off and the default worker flags to seed
the data volume. Run with ORCASTER_TEST_TASK_UID=uid and the opt-in worker
flags against the same data volume to check the upgrade.

This file calls worker helpers directly and is skipped unless the mode is set.
The upgrade through the normal entrypoint, with the flags `make up client`
generates, is exercised by client/scripts/task-uid-upgrade-smoke.sh, which CI
runs in rootless Podman.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import stat
import sys
import unittest

import httpx

from orcaster_worker.api import OrchestratorAPI
from orcaster_worker.config import Settings
from orcaster_worker.dispatcher import dispatch_run_batch
from orcaster_worker.main import BusyState, _run_external, ensure_credentials
from orcaster_worker.poll import PollTaskPayload
from orcaster_worker.state import Credentials, save, state_path
from orcaster_worker.task_user import check_task_uid

_MODE = os.environ.get("ORCASTER_TEST_TASK_UID")
_CREDS = Credentials("existing-worker", "test-credential")


class _Enrollment:
    def set_credentials(self, worker_id, api_key):
        assert Credentials(worker_id, api_key) == _CREDS


@unittest.skipUnless(_MODE in {"off", "uid"}, "requires a dedicated worker container")
class TaskUIDContainerTest(unittest.IsolatedAsyncioTestCase):
    async def test_task_permissions(self):
        settings = Settings(_env_file=None)
        self.assertEqual(settings.task_isolation, _MODE)
        cache_root = settings.resolved_cache_root()
        credential_file = state_path(settings.state_dir)
        inode_marker = settings.state_dir / "test-inode"

        if _MODE == "off":
            save(settings.state_dir, _CREDS)
            inode_marker.write_text(str(credential_file.stat().st_ino))
            command = shlex.join([sys.executable, "-c", "open(" + repr(str(credential_file)) + ")"])
            status, _ = await dispatch_run_batch({"commands": [command]}, settings)
            self.assertEqual(status, "ok")
            self.assertEqual(stat.S_IMODE(credential_file.stat().st_mode), 0o600)
            return

        await check_task_uid(cache_root, strict=settings.enforce_isolation)
        self.assertEqual(await ensure_credentials(_Enrollment(), settings), _CREDS)
        self.assertEqual(credential_file.stat().st_ino, int(inode_marker.read_text()))
        self.assertEqual(credential_file.stat().st_uid, 1000)
        self.assertEqual(stat.S_IMODE(credential_file.stat().st_mode), 0o600)
        program = """
import os, pathlib, sys

assert os.getresuid() == (1001, 1001, 1001)
assert os.getresgid() == (1001, 1001, 1001)
assert not os.getgroups()
status = pathlib.Path('/proc/self/status').read_text()
status = dict(line.split(':', 1) for line in status.splitlines())
for name in ('CapEff', 'CapPrm', 'CapInh', 'CapAmb'):
    assert int(status[name], 16) == 0, name
assert status['NoNewPrivs'].strip() == '1'
try:
    pathlib.Path(sys.argv[1]).read_bytes()
except PermissionError:
    pass
else:
    raise AssertionError('task could read worker state')
dirs = [pathlib.Path(os.environ[k]) for k in (
    'HOME', 'TMPDIR', 'ORCASTER_CACHE_DIR', 'ORCASTER_ARTIFACTS_DIR',
)]
for p in (pathlib.Path.cwd(), *dirs):
    (p / 'writable').write_text('task output')
(dirs[-1] / 'outside').symlink_to(sys.argv[1])
"""

        task = PollTaskPayload(
            task_id=88,
            command="run_batch",
            payload={
                "commands": [shlex.join(["python", "-c", program, str(credential_file)])],
                "requirements": [],
                "artifacts": {"required": True},
            },
            created_at="2026-05-19T00:00:00Z",
            delivery_mode="claim",
            signed=False,
            signature=None,
            idempotency_key=None,
            worker_id=_CREDS.worker_id,
            target_worker_id=None,
            lease_token="test-lease",
            lease_expires_at="2030-01-01T00:00:00Z",
        )
        requests = {}

        def respond(request):
            requests[request.url.path.rsplit("/", 1)[-1]] = request.content
            return httpx.Response(202)

        settings.egress_allow_file = settings.state_dir / "allow.txt"
        async with OrchestratorAPI(
            str(settings.server_url), transport=httpx.MockTransport(respond)
        ) as api:
            await ensure_credentials(api, settings)
            await _run_external(api, settings, BusyState(), asyncio.Event(), task)
        self.assertEqual(json.loads(requests["complete"])["status"], "completed", requests)
        self.assertIn(b"task output", requests["artifacts"])
        self.assertNotIn(b'filename="outside"', requests["artifacts"])
        self.assertFalse((cache_root / "tasks" / "task-88").exists())

    async def test_cancellation(self):
        if _MODE != "uid":
            self.skipTest("checks signalling across UIDs")
        settings = Settings(_env_file=None, cancel_grace_seconds=0.1)
        abandon = asyncio.Event()

        async def cancel_when_running(stdout=None, stderr=None, command=None):
            if stdout and "ready" in stdout:
                abandon.set()

        status, result = await dispatch_run_batch(
            {"commands": ["trap '' TERM; echo ready; sleep 60"], "timeout_seconds": 5},
            settings,
            env={"PATH": os.defpath},
            abandon_event=abandon,
            on_output=cancel_when_running,
        )
        self.assertEqual(status, "abandoned")
        self.assertEqual(result["exit_codes"], [-9])


if __name__ == "__main__":
    unittest.main()
