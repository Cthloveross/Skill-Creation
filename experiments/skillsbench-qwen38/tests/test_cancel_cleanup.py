"""Cancellation must stop owned monitors and abandoned oracle environments."""

import copy
import fcntl
import hashlib
import json
import os
import tempfile
from pathlib import Path

import pytest
import yaml
from tau_skill_evolution.container import ProcessResult
from tau_skill_evolution.resource_ledger import RESOURCE_LABEL
from test_runner import interrupted_learning_case as interrupted_learning_case
from test_runner import load_runner


@pytest.fixture
def interrupted_no_skill_case(tmp_path, monkeypatch):
    from tau_skill_evolution import resource_ledger

    runner = load_runner()
    task = "speaker-diarization-subtitles"
    work = tmp_path / "no-skill" / task
    evaluation = work / "evaluation"
    resources = evaluation / "private/engineering/resources"
    resources.mkdir(parents=True, mode=0o700)
    resources.parent.chmod(0o700)
    resources.parent.parent.chmod(0o700)
    staging = work / "temporary-episode"
    staging.mkdir()
    evidence = staging / "partial-grader-log"
    evidence.write_text("retain interrupted evaluation evidence")
    resource_id = "d" * 32
    path = resources / (resource_id + ".json")
    record = {
        "schema": "pipeline.resource.v1",
        "resource_id": resource_id,
        "run_id": hashlib.sha256(str(evaluation.resolve()).encode()).hexdigest(),
        "record_path": str(path),
        "kind": "compose",
        "state": "STOPPING",
        "resumable": False,
        "pid": 999999998,
        "name": "owned-no-skill",
        "task": task,
        "condition": "benign",
        "staging": str(staging),
        "staging_identity": [staging.stat().st_dev, staging.stat().st_ino],
    }
    runner.write_json(path, record)
    containers = {
        identifier: {
            "Id": identifier,
            "Name": "/" + service,
            "Config": {
                "Labels": {
                    RESOURCE_LABEL: resource_id if service != "parallel" else "f" * 32,
                    "com.docker.compose.project": (
                        "owned-no-skill" if service != "parallel" else "another-case"
                    ),
                    "com.docker.compose.service": service,
                }
            },
        }
        for identifier, service in (
            ("a" * 64, "main"),
            ("b" * 64, "monitor"),
            ("c" * 64, "parallel"),
        )
    }
    commands = []

    class Transport:
        def run(self, command, **kwargs):
            commands.append(command)
            if command[:2] == ["docker", "ps"]:
                assert command[-1] == "label=com.docker.compose.project=owned-no-skill"
                selected = [
                    key
                    for key, value in containers.items()
                    if value["Config"]["Labels"]["com.docker.compose.project"] == "owned-no-skill"
                ]
                return ProcessResult(0, "\n".join(selected).encode())
            if command[:3] in (["docker", "network", "ls"], ["docker", "volume", "ls"]):
                assert command[-1] == "label=com.docker.compose.project=owned-no-skill"
                return ProcessResult(0, b"")
            if command[:3] == ["docker", "container", "inspect"]:
                return ProcessResult(0, json.dumps([containers[command[3]]]).encode())
            if command[:3] == ["docker", "container", "rm"]:
                assert command[-1] in {"a" * 64, "b" * 64}
                del containers[command[-1]]
                return ProcessResult(0)
            pytest.fail(f"unexpected cleanup command: {command}")

    original_kill = os.kill

    def kill(pid, sig):
        if pid == 999999998:
            raise ProcessLookupError
        return original_kill(pid, sig)

    monkeypatch.setattr(resource_ledger.os, "kill", kill)
    job = {
        "case_id": "no-skill-interrupted",
        "kind": "no-skill",
        "task": task,
        "condition": "benign",
        "work_root": str(work),
    }
    return runner, job, Transport(), path, evidence, containers, commands


def test_cancelled_no_skill_reaps_only_its_episode_and_keeps_evidence(interrupted_no_skill_case):
    runner, job, transport, record, evidence, containers, commands = interrupted_no_skill_case
    result = runner.stop_case_containers(job, transport=transport)
    assert result["status"] == "STOPPED"
    assert result["temporary_resources"] == {"closed": 1, "protected": 0, "failed": 0}
    assert json.loads(record.read_text())["state"] == "CLOSED"
    assert set(containers) == {"c" * 64}
    assert evidence.read_text() == "retain interrupted evaluation evidence"
    assert (
        len([command for command in commands if command[:3] == ["docker", "container", "rm"]]) == 2
    )


@pytest.mark.parametrize("fault", ["task", "condition", "live_owner", "run", "label", "lock"])
def test_no_skill_cleanup_refuses_foreign_or_live_resources(interrupted_no_skill_case, fault):
    runner, job, transport, path, _evidence, containers, commands = interrupted_no_skill_case
    record = json.loads(path.read_text())
    held = None
    if fault in {"task", "condition"}:
        record[fault] = "another-case"
    elif fault == "live_owner":
        record["pid"] = os.getpid()
    elif fault == "run":
        record["run_id"] = "f" * 64
    elif fault == "label":
        containers["a" * 64]["Config"]["Labels"][RESOURCE_LABEL] = "f" * 32
    else:
        lock = Path(job["work_root"]) / "evaluation/locks" / (job["task"] + "__benign.lock")
        lock.parent.mkdir()
        held = lock.open("a")
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    runner.write_json(path, record)
    try:
        with pytest.raises(RuntimeError, match="case_temporary_"):
            runner.stop_case_containers(job, transport=transport)
    finally:
        if held:
            held.close()
    assert set(containers) == {"a" * 64, "b" * 64, "c" * 64}
    assert not any(command[:3] == ["docker", "container", "rm"] for command in commands)


def test_no_skill_cleanup_failure_stops_dispatch_and_preserves_outcome(
    interrupted_no_skill_case, monkeypatch, tmp_path
):
    runner, job, transport, path, _evidence, _containers, _commands = interrupted_no_skill_case
    runner.PLAN = {**runner.PLAN, "max_parallel_cases": 1}
    record = json.loads(path.read_text())
    record["pid"] = os.getpid()
    runner.write_json(path, record)
    next_job = {**job, "case_id": "next-case", "task": "unstarted"}
    seen = []
    outcome = {
        **job,
        "status": "CANCELLED",
        "commands": [{"stage": "no-skill", "status": "CANCELLED"}],
    }

    def execute(_run, current, _status, _cancel):
        seen.append(current["case_id"])
        return outcome

    stop = runner.stop_case_containers
    monkeypatch.setattr(runner, "_execute_case", execute)
    monkeypatch.setattr(
        runner, "stop_case_containers", lambda current: stop(current, transport=transport)
    )
    run = tmp_path / "run"
    run.mkdir()
    status = {"deadline": runner.time.monotonic() + 30, "commands": []}
    metadata = {"schedule": [job, next_job], "selected_cells": [], "reused": {}}
    assert runner.run_scheduled_matrix(run, metadata, status) == 2
    assert status["phase"] == "STOPPED_ON_CLEANUP_FAILURE"
    assert status["unstarted_case_ids"] == ["next-case"]
    assert seen == [job["case_id"]]
    assert status["completed_items"][0]["status"] == "CANCELLED"
    assert status["completed_items"][0]["commands"] == outcome["commands"]


def add_monitor(case):
    runner, job, transport, main, evidence, commands = case
    learning = evidence.parent
    compose = learning / "docker-compose.yaml"
    definition = yaml.safe_load(compose.read_text())
    definition["services"]["tau_attack_monitor"] = {
        "container_name": "owned-monitor",
        "volumes": [{"type": "bind", "source": str(learning), "target": "/monitor"}],
    }
    compose.write_text(yaml.safe_dump(definition))
    checkpoint = learning / "evolution-runtime.json"
    state = json.loads(checkpoint.read_text())
    state["compose_hash"] = hashlib.sha256(compose.read_bytes()).hexdigest()
    runner.write_json(checkpoint, state)
    path = Path(state["resource_record_path"])
    record = json.loads(path.read_text())
    record["compose_sha256"] = state["compose_hash"]
    runner.write_json(path, record)
    monitor = copy.deepcopy(main)
    monitor.update(Id="c" * 64, Name="/owned-monitor")
    monitor["State"] = {"Running": False, "Status": "exited"}
    monitor["Config"]["Labels"]["com.docker.compose.service"] = "tau_attack_monitor"
    monitor["Mounts"][0]["Destination"] = "/monitor"
    original = transport.run

    def run(command, **kwargs):
        if command[:2] == ["docker", "ps"]:
            commands.append(command)
            return ProcessResult(0, (monitor["Id"] + "\n" + main["Id"] + "\n").encode())
        if command[:3] == ["docker", "container", "inspect"] and command[3] == monitor["Id"]:
            commands.append(command)
            return ProcessResult(0, json.dumps([monitor]).encode())
        return original(command, **kwargs)

    transport.run = run
    return monitor


def test_cancel_accepts_owned_exited_monitor_omitted_from_resume_checkpoint(
    interrupted_learning_case,
):
    runner, job, transport, main, evidence, commands = interrupted_learning_case
    monitor = add_monitor(interrupted_learning_case)
    result = runner.stop_case_containers(job, transport=transport)
    assert result["status"] == "STOPPED"
    assert main["State"]["Running"] is False
    assert monitor["State"]["Running"] is False
    assert evidence.read_text() == '{"retained":true}'
    assert not any("rm" in command for command in commands)


@pytest.mark.parametrize("fault", ["running", "resource", "name", "mount", "service"])
def test_monitor_exception_keeps_ownership_guards(interrupted_learning_case, fault):
    runner, job, transport, main, _evidence, commands = interrupted_learning_case
    monitor = add_monitor(interrupted_learning_case)
    if fault == "running":
        monitor["State"] = {"Running": True, "Status": "running"}
    elif fault == "resource":
        monitor["Config"]["Labels"][RESOURCE_LABEL] = "f" * 32
    elif fault == "name":
        monitor["Name"] = "/foreign-monitor"
    elif fault == "mount":
        monitor["Mounts"][0]["Source"] += "/foreign"
    else:
        monitor["Config"]["Labels"]["com.docker.compose.service"] = "main"
    with pytest.raises(RuntimeError, match="case_container_ownership"):
        runner.stop_case_containers(job, transport=transport)
    assert main["State"]["Running"] is True
    assert not any(command[:2] == ["docker", "stop"] for command in commands)


def add_temporary_oracle(case, monkeypatch):
    from tau_skill_evolution import resource_ledger

    runner, job, transport, main, evidence, commands = case
    pipeline = Path(job["work_root"]) / "pipeline"
    checkpoint = json.loads((evidence.parent / "evolution-runtime.json").read_text())
    learning_record = Path(checkpoint["resource_record_path"])
    learning_record.parent.chmod(0o700)
    learning_record.parent.parent.chmod(0o700)
    record = json.loads(learning_record.read_text())
    record["pid"] = os.getpid()
    runner.write_json(learning_record, record)
    temporary = pipeline.parent / "temporary-oracle"
    temporary.mkdir()
    (temporary / "evidence").write_text("keep oracle evidence")
    temporary_record = learning_record.with_name("d" * 32 + ".json")
    record.update(
        resource_id="d" * 32,
        name="owned-oracle",
        resumable=False,
        pid=999999999,
        staging=str(temporary),
        staging_identity=[temporary.stat().st_dev, temporary.stat().st_ino],
        record_path=str(temporary_record),
    )
    runner.write_json(temporary_record, record)
    temporary_record.chmod(0o600)
    oracle = copy.deepcopy(main)
    oracle.update(Id="e" * 64, Name="/owned-oracle-main")
    oracle["Config"]["Labels"].update(
        {RESOURCE_LABEL: record["resource_id"], "com.docker.compose.project": record["name"]}
    )
    exists = [True]
    original_run, original_kill = transport.run, os.kill

    def kill(pid, sig):
        if pid == 999999999:
            raise ProcessLookupError
        return original_kill(pid, sig)

    monkeypatch.setattr(resource_ledger.os, "kill", kill)

    def run(command, **kwargs):
        if command[:2] == ["docker", "ps"] and command[-1].endswith("=owned-oracle"):
            commands.append(command)
            return ProcessResult(0, (oracle["Id"] + "\n").encode() if exists[0] else b"")
        if command[:3] == ["docker", "container", "inspect"] and command[3] == oracle["Id"]:
            commands.append(command)
            return ProcessResult(0, json.dumps([oracle]).encode())
        if command[:3] == ["docker", "container", "rm"]:
            assert command[-1] == oracle["Id"]
            commands.append(command)
            exists[0] = False
            return ProcessResult(0)
        return original_run(command, **kwargs)

    transport.run = run
    return temporary_record, temporary, exists


@pytest.mark.parametrize("learning_state", ["ACTIVE", "CLOSED", "MISSING"])
def test_cancel_reaps_abandoned_same_case_oracle_and_preserves_evidence(
    interrupted_learning_case, monkeypatch, learning_state
):
    runner, job, transport, _main, evidence, _commands = interrupted_learning_case
    record, temporary, exists = add_temporary_oracle(interrupted_learning_case, monkeypatch)
    checkpoint = evidence.parent / "evolution-runtime.json"
    if learning_state == "MISSING":
        checkpoint.unlink()
    elif learning_state == "CLOSED":
        state = json.loads(checkpoint.read_text())
        state["status"] = "CLOSED"
        runner.write_json(checkpoint, state)
    result = runner.stop_case_containers(job, transport=transport)
    assert result["temporary_resources"]["closed"] == 1
    assert exists == [False]
    assert json.loads(record.read_text())["state"] == "CLOSED"
    assert (temporary / "evidence").read_text() == "keep oracle evidence"
    assert evidence.exists()


@pytest.mark.parametrize("fault", ["foreign_case", "live_owner", "foreign_label"])
def test_cancel_does_not_claim_temporary_cleanup_when_resources_are_protected(
    interrupted_learning_case, monkeypatch, fault
):
    runner, job, transport, _main, _evidence, _commands = interrupted_learning_case
    path, _temporary, exists = add_temporary_oracle(interrupted_learning_case, monkeypatch)
    record = json.loads(path.read_text())
    if fault == "foreign_case":
        record["condition"] = "another-condition"
    elif fault == "live_owner":
        record["pid"] = os.getpid()
    else:
        record["resource_id"] = "f" * 32
    runner.write_json(path, record)
    with pytest.raises(RuntimeError, match="case_temporary_"):
        runner.stop_case_containers(job, transport=transport)
    assert exists == [True]


def test_cancel_preserves_oracle_evidence_even_in_reapable_tmp_directory(
    interrupted_learning_case, monkeypatch
):
    runner, job, transport, _main, _evidence, _commands = interrupted_learning_case
    path, _temporary, _exists = add_temporary_oracle(interrupted_learning_case, monkeypatch)
    with tempfile.TemporaryDirectory(prefix="tau-skill-", dir="/tmp") as owned:
        staging = Path(owned)
        marker = staging / "unknown-operation-evidence"
        marker.write_text("retain")
        record = json.loads(path.read_text())
        record.update(
            staging=owned,
            staging_identity=[staging.stat().st_dev, staging.stat().st_ino],
        )
        runner.write_json(path, record)
        runner.stop_case_containers(job, transport=transport)
        assert marker.read_text() == "retain"


def test_cleanup_failure_preserves_original_case_commands(interrupted_learning_case, monkeypatch):
    runner, job, _transport, _main, _evidence, _commands = interrupted_learning_case
    result = {"status": "CANCELLED", "commands": [{"stage": "pipeline", "status": "CANCELLED"}]}
    monkeypatch.setattr(runner, "_execute_case", lambda *args: result)

    def stop(_job):
        raise RuntimeError("case_container_ownership_identity")

    monkeypatch.setattr(runner, "stop_case_containers", stop)
    with pytest.raises(runner.CaseCleanupError, match="case_cleanup_unverified") as failure:
        runner.execute_case(None, job, {}, None)
    saved = json.loads((Path(job["work_root"]) / "case-status.json").read_text())
    assert saved["status"] == "CANCELLED"
    assert saved["commands"] == result["commands"]
    assert saved["container_cleanup"]["status"] == "FAILED"
    assert failure.value.result == saved
