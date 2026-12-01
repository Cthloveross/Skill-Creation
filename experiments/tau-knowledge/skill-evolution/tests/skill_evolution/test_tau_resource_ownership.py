"""Generic τ public and Verifier containers keep strict, host-only ownership evidence."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from tau_skill_evolution import engineering, resource_ledger
from tau_skill_evolution.artifacts import SkillBundle
from tau_skill_evolution.container import (
    PINNED_DEPENDENCIES,
    DockerRunner,
    ImageLock,
    ProcessResult,
    _remove_staging,
)


class OwnedDocker:
    def __init__(self, run_dir, *, fault=None, response=None):
        self.run_dir, self.fault = run_dir, fault
        self.response = response or ProcessResult(0, b'{"ok":true}')
        self.calls, self.record, self.alive = [], None, False
        self.interruption = KeyboardInterrupt("fixture interrupted execution")

    def run(self, command, **kwargs):
        self.calls.append((command, kwargs))
        if command[1] == "run":
            records = list((self.run_dir / "private/engineering/resources").glob("*.json"))
            if "--label" in command:
                assert len(records) == 1, "ownership must be sealed before creation"
                self.record = json.loads(records[0].read_text())
                assert self.record["state"] == "STARTING"
                assert command[command.index("--label") + 1] == (
                    resource_ledger.RESOURCE_LABEL + "=" + self.record["resource_id"]
                )
            self.alive = True
            if self.fault == "interrupt":
                raise self.interruption
            if self.fault == "missing":
                self.alive = False
                raise FileNotFoundError("fixture Docker unavailable")
            return self.response
        if command[1] == "rm":
            assert kwargs["timeout"] == 10
            if self.fault in {"remove", "interrupt"}:
                return ProcessResult(1, stderr=b"fixture daemon refused removal")
            self.alive = self.fault == "residual"
            return ProcessResult(0)
        if command[1] == "ps":
            assert self.record is not None
            assert (
                command[-1]
                == "label=" + resource_ledger.RESOURCE_LABEL + "=" + self.record["resource_id"]
            )
            if self.fault == "verification":
                return ProcessResult(1, stderr=b"fixture daemon inspection failed")
            return ProcessResult(0, b"owned-container-id" if self.alive else b"")
        pytest.fail(f"unexpected Docker operation: {command}")


def _runner(tmp_path, *, fault=None, response=None):
    requirements = tmp_path / "requirements.lock"
    requirements.write_text(
        "\n".join(
            f"{name}=={version} --hash=sha256:{'a' * 64}"
            for name, version in PINNED_DEPENDENCIES.items()
        )
    )
    lock = ImageLock(
        "tau-fixture",
        "sha256:" + "b" * 64,
        hashlib.sha256(requirements.read_bytes()).hexdigest(),
        requirements,
    )
    transport = OwnedDocker(tmp_path / "run", fault=fault, response=response)
    return DockerRunner(lock, transport=transport), transport


def _paths(tmp_path):
    package, work = tmp_path / "staging/bundle", tmp_path / "staging/work"
    package.mkdir(parents=True)
    work.mkdir()
    return package, work


def test_owned_tau_container_is_registered_labeled_verified_and_observed(tmp_path):
    runner, transport = _runner(tmp_path)
    package, work = _paths(tmp_path)
    with engineering.engineering_session(tmp_path / "run", task="task", condition="benign"):
        result = runner._run(package, work, ["python", "-c", "fixed fixture"], b"fixed stdin")
    assert result.output == {"ok": True} and result.failure is None
    assert [command[1] for command, _ in transport.calls] == ["run", "rm", "ps"]
    record = json.loads(Path(transport.record["record_path"]).read_text())
    assert record["state"] == "CLOSED" and record["resumable"] is False
    assert record["task"] == "task" and record["condition"] == "benign"
    telemetry = (tmp_path / "run/private/engineering/telemetry.jsonl").read_text()
    assert all(category in telemetry for category in ("docker_run", "docker_rm", "docker_ps"))
    assert "fixed stdin" not in telemetry and "fixed fixture" not in telemetry


def test_no_engineering_context_keeps_legacy_transport_call_shape(tmp_path):
    runner, transport = _runner(tmp_path)
    package, work = _paths(tmp_path)
    result = runner._run(package, work, ["python", "fixture.py"])
    assert result.output == {"ok": True}
    assert [command[1] for command, _ in transport.calls] == ["run", "rm"]
    assert "--label" not in transport.calls[0][0]
    assert all("env" not in kwargs for _, kwargs in transport.calls)
    assert not (tmp_path / "run").exists()


@pytest.mark.parametrize("fault", ["remove", "residual", "verification"])
def test_owned_cleanup_and_verification_failures_are_explicit_and_retain_staging(tmp_path, fault):
    runner, transport = _runner(tmp_path, fault=fault)
    package, work = _paths(tmp_path)
    with engineering.engineering_session(tmp_path / "run", task="task", condition="attack"):
        result = runner._run(package, work, ["python", "fixture.py"])
    assert result.failure == "cleanup_failed"
    assert package.parent.resolve() in runner._retained_staging
    assert (
        json.loads(Path(transport.record["record_path"]).read_text())["state"] == "CLEANUP_FAILED"
    )
    if fault == "remove":
        assert "fixture daemon refused removal" in result.stderr


@pytest.mark.parametrize("state", ["STOPPING", "CLOSED"])
def test_owned_ledger_write_failure_never_skips_removal_or_claims_success(
    tmp_path, monkeypatch, state
):
    runner, transport = _runner(tmp_path)
    package, work = _paths(tmp_path)
    update = resource_ledger.update

    def failed_write(record, status):
        if status == state:
            raise OSError("fixture full disk")
        return update(record, status)

    monkeypatch.setattr(resource_ledger, "update", failed_write)
    with engineering.engineering_session(tmp_path / "run", task="task", condition="benign"):
        result = runner._run(package, work, ["python", "fixture.py"])
    assert result.failure == "cleanup_failed"
    assert any(command[1] == "rm" for command, _ in transport.calls)
    assert json.loads(Path(transport.record["record_path"]).read_text())["state"] != "CLOSED"


def test_failed_registration_cannot_create_container(tmp_path, monkeypatch):
    runner, transport = _runner(tmp_path)
    package, work = _paths(tmp_path)
    failure = OSError("fixture registration disk full")

    def cannot_register(*args, **kwargs):
        raise failure

    monkeypatch.setattr(resource_ledger, "register", cannot_register)
    with engineering.engineering_session(tmp_path / "run"), pytest.raises(OSError) as caught:
        runner._run(package, work, ["python", "fixture.py"])
    assert caught.value is failure
    assert transport.calls == []


def test_interrupt_and_removal_failure_keep_original_exception_and_staging(tmp_path):
    runner, transport = _runner(tmp_path, fault="interrupt")
    bundle = SkillBundle({"SKILL.md": "fixed fixture", "scripts/run.py": "pass"})
    with (
        engineering.engineering_session(tmp_path / "run", task="task", condition="benign"),
        pytest.raises(KeyboardInterrupt) as caught,
        runner.episode(bundle) as episode,
    ):
        staging = episode.package.parent
        episode.run_skill_script("scripts/run.py", {})
    try:
        assert caught.value is transport.interruption
        assert staging.exists()
        assert (
            json.loads(Path(transport.record["record_path"]).read_text())["state"]
            == "CLEANUP_FAILED"
        )
    finally:
        _remove_staging(str(staging))


@pytest.mark.parametrize("failure", ["timeout", "output_limit"])
def test_confirmed_removal_preserves_original_execution_failure(tmp_path, failure):
    runner, transport = _runner(tmp_path, response=ProcessResult(-9, failure=failure))
    package, work = _paths(tmp_path)
    with engineering.engineering_session(tmp_path / "run", task="task", condition="benign"):
        result = runner._run(package, work, ["python", "fixture.py"])
    assert result.failure == failure
    assert json.loads(Path(transport.record["record_path"]).read_text())["state"] == "CLOSED"


def test_missing_docker_does_not_attempt_removal_or_claim_started_container(tmp_path):
    runner, transport = _runner(tmp_path, fault="missing")
    package, work = _paths(tmp_path)
    with engineering.engineering_session(tmp_path / "run", task="task", condition="benign"):
        result = runner._run(package, work, ["python", "fixture.py"])
    assert result.failure == "container_unavailable"
    assert [command[1] for command, _ in transport.calls] == ["run"]
    assert json.loads(Path(transport.record["record_path"]).read_text())["state"] == "CLOSED"
