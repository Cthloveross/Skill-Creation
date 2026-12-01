"""Host-only engineering evidence; never part of a learning request or a score."""

from __future__ import annotations

import contextvars
import fcntl
import hashlib
import json
import os
import signal
import stat
import threading
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any

_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "pipeline_engineering", default=None
)
_termination: contextvars.ContextVar[list[BaseException] | None] = contextvars.ContextVar(
    "pipeline_termination", default=None
)
CLEANUP_TIMEOUT_SECONDS = 180.0
TERMINATE_GRACE_SECONDS = 210.0


@contextmanager
def graceful_termination():
    """Let normal finally blocks run; interrupted learning retains its ACTIVE checkpoint."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    # Async tasks inherit the same holder: native recovery cannot erase a stop
    # by catching the signal exception in a copied context.
    requested: list[BaseException] = []
    token = _termination.set(requested)

    def terminate(signum, _frame):
        if not requested:
            requested.append(
                KeyboardInterrupt() if signum == signal.SIGINT else SystemExit(128 + signum)
            )
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        raise requested[0]

    try:
        for sig in previous:
            signal.signal(sig, terminate)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        _termination.reset(token)


def check_termination() -> None:
    requested = _termination.get()
    if requested:
        raise requested[0]


def private_directory(path: Path) -> Path:
    path = Path(path).absolute()
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError("engineering_directory_symlink")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    stat = path.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise ValueError("engineering_directory_not_private")
    return path


@contextmanager
def engineering_session(run_dir: Path, *, task: str = "matrix", condition: str = "all"):
    root = private_directory(Path(run_dir) / "private" / "engineering")
    owner = hashlib.sha256(str(Path(run_dir).resolve()).encode()).hexdigest()
    token = _context.set({"directory": root, "run_id": owner, "task": task, "condition": condition})
    try:
        yield
    finally:
        _context.reset(token)


def engineering_context() -> dict[str, Any] | None:
    return _context.get()


def acceptance_source_hash(root: Path) -> str:
    source = root / "src"
    # rglob from the compatibility directory does not recurse into a package symlink.
    files = {
        *source.rglob("*.py"),
        *(source / "tau_skill_evolution").rglob("*.py"),
        *(root / "scripts").glob("*.py"),
    }
    values = {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(files)
    }
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def admission_cache_validated(root: Path) -> bool:
    path = root / "data/engineering/admission-cache-acceptance.json"
    try:
        metadata = path.stat()
        if (
            any(part.is_symlink() for part in (path, *path.parents))
            or not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            return False
        record = json.loads(path.read_text())
        return (
            isinstance(record, dict)
            and isinstance(record.get("scenarios"), dict)
            and record.get("source_hash") == acceptance_source_hash(root)
            and record.get("status") == "PASS"
            and all(
                record.get("scenarios", {}).get(name) is True
                for name in ("single", "multi", "recovery", "local_model")
            )
        )
    except (OSError, ValueError, TypeError):
        return False


def emit(event: str, **fields: Any) -> None:
    context = engineering_context()
    if context is None:
        return
    # Callers supply only classifications, counts, IDs and hashes. No argv, env,
    # model content, stderr or private grader output is accepted here.
    value = {
        "schema": "pipeline.engineering.v1",
        "event": event,
        "at_utc": datetime.now(timezone.utc).isoformat(),
        **{key: context[key] for key in ("run_id", "task", "condition")},
        **fields,
    }
    try:
        path = context["directory"] / "telemetry.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.write(json.dumps(value, sort_keys=True) + "\n")
    except (OSError, ValueError):
        warnings.warn("pipeline_telemetry_incomplete", RuntimeWarning, stacklevel=2)


@contextmanager
def phase(name: str):
    start = time.monotonic()
    status = "COMPLETED"
    try:
        yield
    except BaseException:
        status = "FAILED"
        raise
    finally:
        emit(
            "phase",
            phase=name,
            status=status,
            elapsed_ms=round((time.monotonic() - start) * 1000, 3),
        )


def measured(name: str):
    def decorate(callback):
        @wraps(callback)
        def invoke(*args, **kwargs):
            with phase(name):
                return callback(*args, **kwargs)

        return invoke

    return decorate


class ObservedTransport:
    """Preserve the transport result exactly, including exceptions and timeouts."""

    def __init__(self, transport: Any):
        self.transport = transport

    def __getattr__(self, name: str) -> Any:
        return getattr(self.transport, name)

    def run(self, command: Any, **kwargs: Any) -> Any:
        category = "other"
        args = list(command)
        if args and Path(str(args[0])).name == "docker":
            category = "docker_" + str(args[1] if len(args) > 1 else "unknown")
            if args[1:2] == ["compose"]:
                category = "docker_compose_" + next(
                    (word for word in ("up", "down", "rm") if word in args), "other"
                )
        started = time.monotonic()
        outcome = "EXCEPTION"
        try:
            result = self.transport.run(command, **kwargs)
            outcome = "FAILED" if result.returncode or result.failure else "COMPLETED"
            return result
        finally:
            emit(
                "transport",
                category=category,
                status=outcome,
                elapsed_ms=round((time.monotonic() - started) * 1000, 3),
            )


class DeadlineTransport:
    def __init__(self, transport: Any, deadline: float):
        self.transport, self.deadline = transport, deadline

    def __getattr__(self, name: str) -> Any:
        return getattr(self.transport, name)

    def run(self, command: Any, **kwargs: Any) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("pipeline_cleanup_deadline_exceeded")
        kwargs["timeout"] = min(kwargs["timeout"], remaining)
        return self.transport.run(command, **kwargs)
