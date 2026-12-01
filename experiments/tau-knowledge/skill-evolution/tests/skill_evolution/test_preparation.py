"""Preparation locks and timeout handling work across actual local processes."""

from __future__ import annotations

import multiprocessing
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from tau_skill_evolution.preparation import preparation_lock, run_preparation


def _locked_child(root, entered, release):
    with preparation_lock("same-task", daemon_id="same-daemon", lock_root=root, timeout=5):
        entered.set()
        release.wait(timeout=5)


def test_daemon_task_lock_serializes_processes_but_not_other_daemons(tmp_path):
    root = tmp_path / "locks"
    context = multiprocessing.get_context("fork")
    entered, release = context.Event(), context.Event()
    process = context.Process(target=_locked_child, args=(root, entered, release))
    process.start()
    try:
        assert entered.wait(timeout=3)
        with (
            pytest.raises(TimeoutError, match="lock_timeout"),
            preparation_lock("same-task", daemon_id="same-daemon", lock_root=root, timeout=0.1),
        ):
            pytest.fail("a second process entered the first daemon's task lock")
        with preparation_lock("same-task", daemon_id="other-daemon", lock_root=root, timeout=0.1):
            pass
        with preparation_lock("other-task", daemon_id="same-daemon", lock_root=root, timeout=0.1):
            pass
    finally:
        release.set()
        process.join(timeout=3)
        if process.is_alive():
            process.kill()
            process.join()
    assert process.exitcode == 0


def test_daemon_identity_probe_is_bounded_and_no_output_path_is_part_of_key(tmp_path, monkeypatch):
    import tau_skill_evolution.preparation as preparation

    calls = []
    monkeypatch.setattr(
        preparation.subprocess,
        "check_output",
        lambda command, **kwargs: calls.append((command, kwargs)) or "engine-id\n",
    )
    with preparation_lock("task", lock_root=tmp_path / "locks"):
        pass
    assert calls[0][0] == ["docker", "info", "--format", "{{.ID}}"]
    assert calls[0][1]["timeout"] == 10


@pytest.mark.parametrize("identity", ["", "\n", "not one identity"])
def test_missing_or_invalid_daemon_identity_fails_closed(tmp_path, identity):
    with (
        pytest.raises(ValueError, match="daemon_identity_missing"),
        preparation_lock("task", daemon_id=identity, lock_root=tmp_path / "locks"),
    ):
        pass


def test_preparation_lock_refuses_shared_or_symlink_directory(tmp_path):
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    with (
        pytest.raises(ValueError, match="not_private"),
        preparation_lock("task", daemon_id="engine", lock_root=public),
    ):
        pass
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    linked = tmp_path / "link"
    linked.symlink_to(private, target_is_directory=True)
    with (
        pytest.raises(ValueError, match="not_private"),
        preparation_lock("task", daemon_id="engine", lock_root=linked),
    ):
        pass


def test_successful_preparation_returns_output_and_checks_errors():
    result = run_preparation(
        [sys.executable, "-c", "print('prepared')"],
        timeout=3,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout == "prepared\n" and result.returncode == 0
    with pytest.raises(subprocess.CalledProcessError):
        run_preparation([sys.executable, "-c", "raise SystemExit(2)"], timeout=3, check=True)


def test_timeout_terminates_the_owned_descendant_group(tmp_path):
    child_pid = tmp_path / "child.pid"
    source = (
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        "open(sys.argv[1], 'w').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    with pytest.raises(subprocess.TimeoutExpired):
        run_preparation([sys.executable, "-c", source, str(child_pid)], timeout=0.3)
    pid = int(child_pid.read_text())
    # An orphan may briefly be a zombie until init reaps it; it must not be running.
    status = Path(f"/proc/{pid}/status")
    if status.exists():
        assert "State:\tZ" in status.read_text()
    else:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, signal.SIGCONT)


def test_runtime_preparation_rechecks_within_same_daemon_task_lock(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from tau_skill_evolution import preparation, skillsbench_runtime

    locked, dispatches = [], []
    monkeypatch.setattr(skillsbench_runtime.shutil, "which", lambda _: "docker")
    monkeypatch.setattr(
        skillsbench_runtime.subprocess,
        "check_output",
        lambda *args, **kwargs: "same-engine",
    )

    @contextmanager
    def tracked_lock(task, **kwargs):
        assert not locked
        locked.append((task, kwargs["daemon_id"]))
        try:
            yield
        finally:
            locked.clear()

    def unlocked(root, task, **kwargs):
        assert locked == [("task", "same-engine")]
        dispatches.append(kwargs["runtime_lock_path"])
        return {"prepared": True, "ready": False}

    monkeypatch.setattr(preparation, "preparation_lock", tracked_lock)
    monkeypatch.setattr(skillsbench_runtime, "_prepare_docker_unlocked", unlocked)
    first, second = tmp_path / "skillsbench-docker-a.json", tmp_path / "skillsbench-docker-b.json"
    skillsbench_runtime.prepare_docker(tmp_path, "task", runtime_lock_path=first)
    skillsbench_runtime.prepare_docker(tmp_path, "task", runtime_lock_path=second)
    assert dispatches == [first, second]


@pytest.mark.parametrize("output", [False, True])
def test_short_runtime_probe_timeout_removes_exactly_its_container(monkeypatch, output):
    from types import SimpleNamespace

    from tau_skill_evolution import skillsbench_runtime

    commands = []

    def execute(command, **kwargs):
        commands.append(command)
        if command[1] == "run":
            assert kwargs["timeout"] == 30
            raise subprocess.TimeoutExpired(command, 30)
        assert command[1:3] == ["rm", "--force"] and kwargs["timeout"] == 10
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(skillsbench_runtime.subprocess, "run", execute)
    monkeypatch.setattr(skillsbench_runtime.subprocess, "check_output", execute)
    with pytest.raises(subprocess.TimeoutExpired):
        skillsbench_runtime._preparation_container_probe(
            ["docker", "run", "--rm", "--network", "none", "image", "python"],
            output=output,
        )
    name = commands[0][commands[0].index("--name") + 1]
    assert commands[-1] == ["docker", "rm", "--force", name]
    assert name.startswith("tau-sb-prepare-")
