"""Process and filesystem access for the Linux task UID."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from pathlib import Path
from typing import BinaryIO

log = logging.getLogger(__name__)

TASK_UID = 1001
TASK_GID = 1001
_SET_PRIVILEGES = (
    "/usr/bin/setpriv",
    f"--reuid={TASK_UID}",
    f"--regid={TASK_GID}",
    "--clear-groups",
    "--inh-caps=-all",
    "--ambient-caps=-all",
    "--no-new-privs",
)

# This interpreter starts after dropping privileges. Only then can the task's
# environment, executable lookup and working directory affect execution.
_EXEC_TASK = """
import json, os, sys
with os.fdopen(int(sys.argv[1]), 'rb') as source:
    environment = json.load(source)
os.chdir(sys.argv[2])
os.execvpe(sys.argv[3], sys.argv[3:], environment)
"""


async def start_task(
    *argv: str, env: dict[str, str] | None, cwd: str | None = None
) -> asyncio.subprocess.Process:
    if env is None:
        raise ValueError("UID isolation requires a scrubbed task environment")
    # Keep task secrets off the wrapper's command line. Closing the inherited
    # descriptor before exec also keeps it out of the task's open files.
    with os.fdopen(os.memfd_create("orcaster-task-env", os.MFD_CLOEXEC), "w+b") as source:
        source.write(json.dumps(env).encode())
        source.seek(0)
        return await asyncio.create_subprocess_exec(
            *_SET_PRIVILEGES,
            sys.executable,
            "-I",
            "-S",
            "-c",
            _EXEC_TASK,
            str(source.fileno()),
            cwd or os.getcwd(),
            *argv,
            env={},
            cwd="/",
            pass_fds=(source.fileno(),),
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )


async def _signal_group(pid: int, signal_name: str) -> bool:
    proc = await asyncio.create_subprocess_exec(
        *_SET_PRIVILEGES,
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import os, signal, sys; os.killpg(int(sys.argv[1]), getattr(signal, sys.argv[2]))",
        str(pid),
        f"SIG{signal_name}",
        env={},
        cwd="/",
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    return await proc.wait() == 0


async def stop_task(proc: asyncio.subprocess.Process, grace_seconds: float) -> None:
    """Signal the task's session as its UID, without granting CAP_KILL."""
    signalled = await _signal_group(proc.pid, "TERM")
    if not signalled and proc.returncode is not None:
        return
    await asyncio.sleep(grace_seconds)
    if not await _signal_group(proc.pid, "KILL") and proc.returncode is None:
        log.warning("could not kill UID-isolated task process group pid=%d", proc.pid)


@cache
def _load_fs_id(name: str) -> Callable[[int], int]:
    function = getattr(ctypes.CDLL(None), name)
    function.argtypes = [ctypes.c_uint]
    function.restype = ctypes.c_int
    return function


@contextmanager
def task_filesystem(isolated: bool) -> Iterator[None]:
    """Use task filesystem IDs for a synchronous operation on this thread.

    Never await inside this scope. Linux checks access with these IDs, while
    the worker retains its real identities for its own process and credentials.
    """
    if not isolated:
        yield
        return
    set_gid = _load_fs_id("setfsgid")
    set_uid = _load_fs_id("setfsuid")
    previous_gid = set_gid(TASK_GID)
    previous_uid = set_uid(TASK_UID)
    try:
        if set_uid(-1) != TASK_UID or set_gid(-1) != TASK_GID:
            raise PermissionError("cannot set task filesystem IDs; check SETUID and SETGID")
        yield
    finally:
        set_uid(previous_uid)
        set_gid(previous_gid)
        if set_uid(-1) != previous_uid or set_gid(-1) != previous_gid:
            log.critical("cannot restore worker filesystem IDs")
            os._exit(1)


def task_fs_call[**P, T](
    isolated: bool, function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    with task_filesystem(isolated):
        return function(*args, **kwargs)


class ArtifactRejectedError(PermissionError):
    """The path is not a regular file owned by the task UID.

    This is a refusal, not a read failure: the collector skips the path, as it
    skips symlinks and directories."""


def open_task_artifact(path: Path) -> BinaryIO:
    """Open a task-owned regular file without following any symlink.

    Raises :class:`ArtifactRejectedError` for a path that is not a regular
    file owned by the task UID. Any other ``OSError`` comes from the kernel
    (missing path, symlink, I/O error) and is classified by the caller."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("artifact path must be absolute and normalized")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with task_filesystem(True), ExitStack() as stack:
        directory_fd = os.open("/", flags)
        stack.callback(os.close, directory_fd)
        for part in path.parts[1:-1]:
            directory_fd = os.open(part, flags, dir_fd=directory_fd)
            stack.callback(os.close, directory_fd)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != TASK_UID:
                raise ArtifactRejectedError("artifact must be a task-owned regular file")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise


def check_uid_uv_cache(uv_cache_dir: Path | None, cache_root: Path) -> None:
    """Require an explicit uv cache to live inside the task cache.

    Dependency builds write the uv cache and a cache flush deletes it, both with
    the task's filesystem IDs. The comparison is lexical, so a ``..`` component
    is refused: ``<cache>/../shared/uv`` starts with the cache path and names a
    tree outside it."""
    if uv_cache_dir is None:
        return
    if (
        not uv_cache_dir.is_absolute()
        or ".." in uv_cache_dir.parts
        or not uv_cache_dir.is_relative_to(cache_root)
    ):
        raise ValueError(
            "the uv cache must be an absolute, normalized path inside the UID-isolated task cache"
        )


async def check_task_uid(cache_root: Path, *, strict: bool) -> None:
    if sys.platform != "linux" or os.geteuid() in {0, TASK_UID}:
        raise RuntimeError("UID isolation requires Linux and a non-root worker with a distinct UID")
    if not strict:
        raise RuntimeError("UID isolation requires ORCH_ENFORCE_ISOLATION=true")
    if not cache_root.is_absolute() or ".." in cache_root.parts:
        raise ValueError("UID isolation requires an absolute, normalized cache directory")
    info = cache_root.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != TASK_UID:
        raise PermissionError(f"task cache must be an absolute directory owned by UID {TASK_UID}")
    with task_filesystem(True):
        if not os.access(cache_root, os.W_OK | os.X_OK, effective_ids=True):
            raise PermissionError(f"task cache is not writable: {cache_root}")
    probe = await start_task("/usr/bin/id", "-u", env={})
    stdout, stderr = await probe.communicate()
    if probe.returncode or stdout.strip() != str(TASK_UID).encode():
        raise RuntimeError(
            f"cannot start task UID {TASK_UID}: {stderr.decode(errors='replace').strip()}"
        )
