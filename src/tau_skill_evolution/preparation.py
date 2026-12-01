"""Host-only locks and bounded child processes for local runtime preparation."""

from __future__ import annotations

import fcntl
import hashlib
import math
import os
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any


def run_preparation(
    command: Sequence[str], *, timeout: float, check: bool = False, **kwargs: Any
) -> subprocess.CompletedProcess:
    """Run one owned process group; a timeout also terminates descendants."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("preparation_timeout_must_be_positive")
    if "start_new_session" in kwargs:
        raise ValueError("preparation_owns_process_group")
    capture_output = kwargs.pop("capture_output", False)
    if capture_output:
        if "stdout" in kwargs or "stderr" in kwargs:
            raise ValueError("stdout and stderr conflict with capture_output")
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    input_data = kwargs.pop("input", None)
    if input_data is not None:
        if "stdin" in kwargs:
            raise ValueError("stdin and input cannot both be supplied")
        kwargs["stdin"] = subprocess.PIPE
    process = subprocess.Popen(list(command), start_new_session=True, **kwargs)
    try:
        stdout, stderr = process.communicate(input_data, timeout=timeout)
    except BaseException:
        # The leader may already have exited while a grandchild still holds a pipe.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=1)
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate(timeout=5)
        raise
    completed = subprocess.CompletedProcess(list(command), process.returncode, stdout, stderr)
    if check:
        completed.check_returncode()
    return completed


@contextmanager
def preparation_lock(
    task_id: str,
    *,
    docker: str = "docker",
    env: Mapping[str, str] | None = None,
    lock_root: Path | None = None,
    daemon_id: str | None = None,
    timeout: float = 21600,
) -> Iterator[None]:
    """Serialize a daemon's task builds, including different lock output paths."""
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("preparation_timeout_must_be_positive")
    if daemon_id is None:
        daemon_id = subprocess.check_output(
            [docker, "info", "--format", "{{.ID}}"],
            text=True,
            env=None if env is None else dict(env),
            timeout=10,
        ).strip()
    if (
        not isinstance(daemon_id, str)
        or not daemon_id.strip()
        or any(char.isspace() for char in daemon_id)
    ):
        raise ValueError("preparation_docker_daemon_identity_missing")
    if not task_id:
        raise ValueError("preparation_task_identity_missing")
    root = lock_root or Path(tempfile.gettempdir()) / f"tau-preparation-{os.getuid()}"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mode = root.lstat()
    if not stat.S_ISDIR(mode.st_mode) or mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise ValueError("preparation_lock_directory_not_private")
    key = hashlib.sha256((daemon_id + "\0" + task_id).encode()).hexdigest()
    descriptor = os.open(root / f"{key}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "a") as lock:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("preparation_lock_timeout") from None
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
