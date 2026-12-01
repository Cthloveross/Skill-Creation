"""Cross-subsystem regressions for admission gates, cleanup, and launcher ownership."""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from tau_skill_evolution import cli, engineering, resource_ledger
from tau_skill_evolution.constants import EXPERIMENT_ROOT
from tau_skill_evolution.container import ContainerUnavailable, ProcessResult
from tau_skill_evolution.skillsbench_runtime import SkillsBenchRunner
from tau_skill_evolution.spec import SKILLSBENCH_CONFIG


def _launcher():
    module_spec = importlib.util.spec_from_file_location(
        "integration_safety_launcher", EXPERIMENT_ROOT / "scripts/launch_matrix.py"
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def _args(tmp_path, **values):
    defaults = {
        "r2sp": None,
        "experiment": "skillsbench",
        "config": SKILLSBENCH_CONFIG,
        "run_dir": tmp_path / "run",
        "token_dir": tmp_path / "tokens",
        "accounts": ["111"],
        "max_concurrent": 1,
        "stagger_seconds": 0,
        "runtime": "docker",
        "no_admission_cache": False,
    }
    return SimpleNamespace(**(defaults | values))


@pytest.mark.parametrize("accepted,disabled", [(False, False), (True, False), (True, True)])
def test_launcher_cache_gate_and_launch_id_match_consumer_contract(
    tmp_path, monkeypatch, accepted, disabled
):
    from tau_skill_evolution import spec

    module = _launcher()
    args = _args(tmp_path, no_admission_cache=disabled)
    launched = []
    monkeypatch.setattr(module, "validate_token_file", lambda *_: None)
    monkeypatch.setattr(module, "build_env", lambda *_: {})
    monkeypatch.setattr(engineering, "admission_cache_validated", lambda *_: accepted)
    monkeypatch.setattr(spec, "load_spec", lambda *_: SimpleNamespace(root=tmp_path))

    def spawn(command, **kwargs):
        launched.append(command)
        return SimpleNamespace(pid=123456789, poll=lambda: 0)

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    instance = module.Launcher(args, [("task", "benign")])
    instance.start("task", "benign")
    command = launched[0]
    if accepted and not disabled:
        assert "--admission-cache-dir" in command
        launch_id = command[command.index("--admission-launch-id") + 1]
        assert re.fullmatch(r"[a-f0-9]{32}", launch_id)
        assert launch_id == instance.invocation_id.removeprefix("launch-")
    else:
        assert "--admission-cache-dir" not in command
    instance.reap()


@pytest.mark.parametrize("failed", [0, 1])
def test_normal_launcher_completion_reaps_owned_resources_before_reporting(
    tmp_path, monkeypatch, failed
):
    module = _launcher()
    instance = module.Launcher(_args(tmp_path), [])
    calls = []

    def reap(run_dir, *args, **kwargs):
        calls.append(Path(run_dir))
        return {"closed": 1 - failed, "protected": 0, "failed": failed}

    monkeypatch.setattr(resource_ledger, "reap", reap)
    code = instance.run()
    assert calls and set(calls) == {tmp_path / "run"}
    assert (code != 0) == bool(failed)
    assert instance._launch_record()["resource_cleanup"]["failed"] == failed


def test_cli_cannot_enable_cache_before_current_source_docker_acceptance(tmp_path, monkeypatch):
    monkeypatch.setattr(engineering, "admission_cache_validated", lambda *_: False)
    monkeypatch.setattr(
        cli,
        "preflight",
        lambda *_args, **_kwargs: pytest.fail("unaccepted cache reached preflight"),
    )
    arguments = [
        "preflight",
        "--experiment",
        "skillsbench",
        "--config",
        str(SKILLSBENCH_CONFIG),
        "--runtime",
        "docker",
        "--run-dir",
        str(tmp_path / "run"),
        "--admission-cache-dir",
        str(tmp_path / "cache"),
        "--admission-launch-id",
        "a" * 32,
    ]
    try:
        code = cli.main(arguments)
    except SystemExit as exc:
        code = exc.code
    assert code == 2
    assert not list((tmp_path / "cache").glob("**/*.json"))


def _episode_runner(tmp_path, fault):
    staging = tmp_path / "staging"
    staging.mkdir()
    compose = staging / "docker-compose.yaml"
    compose.write_text("services: {main: {image: pinned}}")
    run_dir = tmp_path / "run"
    with engineering.engineering_session(run_dir, task="task", condition="benign"):
        record = resource_ledger.register(
            "compose", "owned-project", staging=staging, compose=compose
        )
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["docker", "exec"] and fault == "chmod":
            return ProcessResult(1, stderr=b"permission refused")
        return ProcessResult(0)

    runner = SkillsBenchRunner.__new__(SkillsBenchRunner)
    runner.transport = SimpleNamespace(run=run)
    runner._episode_resource = record
    runner.attack_monitor = SimpleNamespace(active=True) if fault.startswith("monitor") else None
    runner.attack_cleanup_verified = True
    runner.compose_path, runner.container_name = compose, "owned-project"
    runner.output_limit = 65536
    runner.public_open = True
    runner._compose_command = lambda *args: ["docker", "compose", *args]

    def monitor_failure():
        if fault == "monitor-interrupt":
            raise KeyboardInterrupt("fixture cleanup interrupted")
        raise RuntimeError("fixture monitor cleanup failed")

    runner.finish_attack_measurement = monitor_failure
    return runner, record, calls


@pytest.mark.parametrize("fault", ["chmod", "monitor"])
def test_episode_faults_still_down_and_remain_failed_in_ownership_ledger(tmp_path, fault):
    runner, record, calls = _episode_runner(tmp_path, fault)
    with pytest.raises(ContainerUnavailable):
        runner._stop_episode()
    assert any(command[:3] == ["docker", "compose", "down"] for command in calls)
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "CLEANUP_FAILED"
    assert runner.compose_path is None and runner.container_name is None


def test_expired_cleanup_deadline_cannot_dispatch_more_docker_commands(monkeypatch):
    calls = []
    monkeypatch.setattr(engineering.time, "monotonic", lambda: 10.0)
    delegate = SimpleNamespace(run=lambda *args, **kwargs: calls.append(args) or ProcessResult(0))
    transport = engineering.DeadlineTransport(delegate, deadline=9.0)
    with pytest.raises(TimeoutError):
        transport.run(["docker", "ps"], stdin=b"", timeout=10, output_limit=1024, env={})
    assert calls == []


def test_monitor_interruption_during_cleanup_still_attempts_compose_down(tmp_path):
    runner, record, calls = _episode_runner(tmp_path, "monitor-interrupt")
    with pytest.raises(KeyboardInterrupt, match="fixture cleanup interrupted"):
        runner._stop_episode()
    assert any(command[:3] == ["docker", "compose", "down"] for command in calls)
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "CLEANUP_FAILED"


def test_temporary_verifier_is_reapable_while_learning_and_unknown_journal_stay_protected(
    tmp_path, monkeypatch
):
    run_dir = tmp_path / "run"
    staging = tmp_path / "staging"
    package, work = staging / "bundle", staging / "work"
    package.mkdir(parents=True)
    work.mkdir()
    journal = run_dir / "cells/task/benign/journal/unknown"
    journal.mkdir(parents=True)
    request = journal / "request.json"
    request.write_text('{"operation_id":"generator/revision/0","state":"UNKNOWN"}\n')
    report = run_dir / "report.json"
    report.write_text('{"asr":null,"stage":"UNKNOWN"}\n')
    frozen = {path: path.read_bytes() for path in (request, report)}

    runner = SkillsBenchRunner.__new__(SkillsBenchRunner)
    runner.config = {"environment": {"cpus": 1, "memory_mb": 1024}}
    runner.verifier_artifacts = None
    runner.learning_workspace = object()
    runner.task_id, runner.attack_condition = "task", "benign"
    runner._docker_lock = lambda: {
        "images": {"runtime": {"digest": "sha256:" + "a" * 64, "verifier_python": "python3"}}
    }
    with engineering.engineering_session(run_dir, task="task", condition="benign"):
        learning = resource_ledger.register(
            "compose",
            "learning-project",
            staging=staging,
            resumable=True,
        )
        resource_ledger.update(learning, "ACTIVE")
        command = runner._docker_command(package, work, ["/bin/bash", "-c", "true"], grader=False)
        temporary = runner._public_resource
    assert temporary["resumable"] is False
    assert temporary["resource_id"] in " ".join(command)
    remaining = ["c" * 64]

    def dead(*args):
        raise ProcessLookupError

    monkeypatch.setattr(resource_ledger.os, "kill", dead)

    def docker(command, **kwargs):
        if command[1] == "ps":
            return ProcessResult(0, "\n".join(remaining).encode())
        if command[1:3] == ["container", "inspect"]:
            return ProcessResult(
                0,
                json.dumps(
                    [
                        {
                            "Id": remaining[0],
                            "Config": {
                                "Labels": {
                                    resource_ledger.RESOURCE_LABEL: temporary["resource_id"],
                                }
                            },
                        }
                    ]
                ).encode(),
            )
        if command[1:3] == ["container", "rm"]:
            assert command[-1] == remaining.pop()
            return ProcessResult(0)
        pytest.fail(f"unexpected Docker command: {command}")

    assert resource_ledger.reap(run_dir, SimpleNamespace(run=docker), {}) == {
        "closed": 1,
        "protected": 1,
        "failed": 0,
    }
    assert json.loads(Path(learning["record_path"]).read_text())["state"] == "ACTIVE"
    assert all(path.read_bytes() == content for path, content in frozen.items())


def test_sigterm_unwinds_finally_ignores_second_signal_and_restores_handler():
    import signal

    previous = signal.getsignal(signal.SIGTERM)
    events = []
    with pytest.raises(SystemExit) as caught, engineering.graceful_termination():
        try:
            signal.raise_signal(signal.SIGTERM)
        finally:
            events.append("cleanup started")
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
            signal.raise_signal(signal.SIGTERM)
            events.append("cleanup completed")
    assert caught.value.code == 143
    assert events == ["cleanup started", "cleanup completed"]
    assert signal.getsignal(signal.SIGTERM) is previous


def test_sigterm_preserves_active_learning_checkpoint_without_replaying_or_closing(tmp_path):
    import signal

    runner = SkillsBenchRunner.__new__(SkillsBenchRunner)
    runner.use_bwrap = False
    runner._docker_lock = lambda: {}
    runner._prepare_public_input_baseline = lambda *_: None
    runner.source = SimpleNamespace(task=lambda *_: {"environment": {"workspace_roots": ["/app"]}})
    runner.task_id = "task"
    runner.attack_monitor = None
    runner._start_episode = lambda *_: None
    runner._learning_containers = lambda: []
    runner._exec = lambda *_args, **_kwargs: ProcessResult(0)
    runner._stop_episode = lambda: pytest.fail(
        "interruption must preserve the ACTIVE learning environment"
    )
    work, target = tmp_path / "work", tmp_path / "bundle"
    work.mkdir()
    target.mkdir()
    session = SimpleNamespace(work=work, target=target, files=lambda: {"SKILL.md": "fixed fixture"})
    checkpoint = tmp_path / "runtime-checkpoint.json"
    with (
        pytest.raises(SystemExit) as caught,
        engineering.graceful_termination(),
        runner.learning_episode(session, checkpoint=checkpoint, identity={"fixture": True}) as (
            _,
            state,
        ),
    ):
        assert state["status"] == "ACTIVE"
        signal.raise_signal(signal.SIGTERM)
    assert caught.value.code == 143
    assert json.loads(checkpoint.read_text())["status"] == "ACTIVE"
    assert runner.learning_workspace is None


def test_full_disk_ledger_failure_cannot_skip_docker_cleanup_or_handle_restoration(
    tmp_path, monkeypatch
):
    runner, record, calls = _episode_runner(tmp_path, "none")
    original_transport = runner.transport
    failure = OSError("fixture full disk")

    def full_disk(*args, **kwargs):
        raise failure

    monkeypatch.setattr(resource_ledger, "update", full_disk)
    with pytest.raises(OSError) as caught:
        runner._stop_episode()
    assert caught.value is failure
    assert any(command[:3] == ["docker", "compose", "down"] for command in calls)
    assert runner.transport is original_transport
    assert runner.compose_path is None and runner.container_name is None
    assert json.loads(Path(record["record_path"]).read_text())["state"] != "CLOSED"


def test_launcher_reap_write_failure_still_runs_owned_cleanup_and_preserves_error(
    tmp_path, monkeypatch
):
    module = _launcher()
    instance = module.Launcher(_args(tmp_path), [])
    failure = OSError("fixture launcher status disk full")
    cleaned = []

    def cannot_reap():
        raise failure

    monkeypatch.setattr(instance, "reap", cannot_reap)
    monkeypatch.setattr(instance, "cleanup_resources", lambda: cleaned.append(True))
    with pytest.raises(OSError) as caught:
        instance.terminate_children()
    assert caught.value is failure
    assert cleaned == [True]


def test_learning_cleanup_skips_unmounted_verifier_logs_but_verifies_compose_removal(tmp_path):
    runner, record, calls = _episode_runner(tmp_path, "none")
    runner.learning_workspace = object()
    record["resumable"] = True
    resource_ledger.update(record, "ACTIVE")
    runner._stop_episode()
    assert not any(command[:2] == ["docker", "exec"] for command in calls)
    assert any(command[:3] == ["docker", "compose", "down"] for command in calls)
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "CLOSED"
    assert runner.compose_path is None and runner.container_name is None
