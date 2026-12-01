"""Host telemetry and abandoned-resource cleanup cannot weaken execution boundaries."""

import fcntl
import json
import os
import tempfile
from pathlib import Path

import pytest
from tau_skill_evolution import engineering
from tau_skill_evolution import resource_ledger as ledger
from tau_skill_evolution.container import ProcessResult


def test_private_engineering_paths_reject_symlinks_and_public_permissions(tmp_path):
    public = tmp_path / "public"
    public.mkdir(mode=0o755)
    with pytest.raises(ValueError, match="not_private"):
        engineering.private_directory(public)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    linked = tmp_path / "linked"
    linked.symlink_to(private, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        engineering.private_directory(linked / "child")


@pytest.fixture
def acceptance(tmp_path):
    root = tmp_path / "experiment"
    (root / "src").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / "src/entry.py").write_text("PINNED = True\n")
    directory = root / "data/engineering"
    directory.mkdir(parents=True, mode=0o700)
    path = directory / "admission-cache-acceptance.json"
    record = {
        "source_hash": engineering.acceptance_source_hash(root),
        "status": "PASS",
        "scenarios": {name: True for name in ("single", "multi", "recovery", "local_model")},
    }
    path.write_text(json.dumps(record))
    path.chmod(0o600)
    return root, path, record


def test_acceptance_gate_requires_current_sources_and_all_completed_scenarios(acceptance):
    root, path, record = acceptance
    assert engineering.admission_cache_validated(root) is True
    record["scenarios"]["recovery"] = False
    path.write_text(json.dumps(record))
    assert engineering.admission_cache_validated(root) is False
    record["scenarios"]["recovery"] = True
    path.write_text(json.dumps(record))
    (root / "src/entry.py").write_text("PINNED = False\n")
    assert engineering.admission_cache_validated(root) is False


@pytest.mark.parametrize(
    "value", [None, [], True, 1, "PASS", {"scenarios": []}, {"scenarios": None}]
)
def test_acceptance_gate_fails_closed_on_malformed_json_types(acceptance, value):
    root, path, _ = acceptance
    path.write_text(json.dumps(value))
    assert engineering.admission_cache_validated(root) is False


@pytest.mark.parametrize(
    "fault", ["invalid_json", "public_file", "leaf_symlink", "parent_symlink", "fifo"]
)
def test_acceptance_gate_rejects_invalid_or_nonprivate_paths(acceptance, monkeypatch, fault):
    root, path, _ = acceptance
    if fault == "invalid_json":
        path.write_text("{invalid JSON")
    elif fault == "public_file":
        path.chmod(0o644)
    elif fault == "leaf_symlink":
        real = path.with_suffix(".real")
        path.rename(real)
        path.symlink_to(real)
    elif fault == "parent_symlink":
        directory = path.parent
        real = directory.with_name("real-engineering")
        directory.rename(real)
        directory.symlink_to(real, target_is_directory=True)
    else:
        path.unlink()
        os.mkfifo(path, mode=0o600)
        original = Path.read_text

        def read(candidate, *args, **kwargs):
            if candidate == path:
                pytest.fail("acceptance gate must not read a FIFO")
            return original(candidate, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read)
    assert engineering.admission_cache_validated(root) is False


def test_observed_transport_preserves_results_exceptions_and_host_only_evidence(tmp_path):
    result = ProcessResult(0, b"private output", b"private diagnostics")
    failure = RuntimeError("original transport failure")
    calls = []

    class Transport:
        def run(self, command, **kwargs):
            calls.append((command, kwargs))
            if command[-1] == "fail":
                raise failure
            return result

    observed = engineering.ObservedTransport(Transport())
    kwargs = {"stdin": b"private input", "timeout": 3, "output_limit": 1024, "env": {}}
    with engineering.engineering_session(tmp_path / "run", task="task", condition="benign"):
        assert observed.run(["docker", "compose", "up"], **kwargs) is result
        with pytest.raises(RuntimeError) as caught, engineering.phase("cleanup"):
            observed.run(["docker", "inspect", "fail"], **kwargs)
        assert caught.value is failure
    assert calls[0] == (["docker", "compose", "up"], kwargs)
    path = tmp_path / "run/private/engineering/telemetry.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [event["status"] for event in events] == ["COMPLETED", "EXCEPTION", "FAILED"]
    assert events[0]["category"] == "docker_compose_up"
    assert all(event["task"] == "task" for event in events)
    assert "private output" not in path.read_text()
    assert "private input" not in path.read_text()
    assert not list((tmp_path / "run").glob("**/request.json"))


def test_cleanup_deadline_caps_each_call_and_prevents_dispatch_after_expiry(monkeypatch):
    calls = []
    result = ProcessResult(0)

    class Transport:
        def run(self, command, **kwargs):
            calls.append(kwargs["timeout"])
            return result

    monkeypatch.setattr(engineering.time, "monotonic", lambda: 10)
    limited = engineering.DeadlineTransport(Transport(), deadline=15)
    assert limited.run(["docker", "info"], timeout=30) is result
    assert limited.run(["docker", "info"], timeout=2) is result
    assert calls == [5, 2]
    monkeypatch.setattr(engineering.time, "monotonic", lambda: 16)
    with pytest.raises(TimeoutError):
        limited.run(["docker", "info"], timeout=30)
    assert calls == [5, 2]


@pytest.fixture
def owned(tmp_path, monkeypatch):
    run = tmp_path / "run"
    staging = tmp_path / "staging"
    staging.mkdir()
    compose = staging / "compose.yaml"
    compose.write_text("services: {main: {image: pinned}}")
    with engineering.engineering_session(run, task="task", condition="benign"):
        record = ledger.register("compose", "owned-project", staging=staging, compose=compose)
    assert record["state"] == "STARTING"
    assert (
        json.loads(
            (run / "private/engineering/resources" / (record["resource_id"] + ".json")).read_text()
        )
        == record
    )

    def dead(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(ledger.os, "kill", dead)
    return run, record


class DockerFixture:
    def __init__(self, record, *, label_matches=True, inspect_id_matches=True, inspect_items=1):
        self.record, self.calls = record, []
        self.label_matches, self.inspect_id_matches = label_matches, inspect_id_matches
        self.inspect_items = inspect_items
        self.resources = {
            "container": ["container-id"],
            "network": ["network-id"],
            "volume": ["volume-id"],
        }

    def run(self, command, **kwargs):
        self.calls.append(command)
        kind = "container" if command[1] == "ps" else command[1]
        if command[1] == "ps" or command[2:3] == ["ls"]:
            if kind in {"container", "network"}:
                assert "--no-trunc" in command
            return ProcessResult(0, "\n".join(self.resources[kind]).encode())
        if command[2] == "inspect":
            labels = {
                "com.docker.compose.project": self.record["name"]
                if self.label_matches
                else "another-project",
                ledger.RESOURCE_LABEL: self.record["resource_id"],
            }
            metadata = {
                "Id": command[-1] if self.inspect_id_matches else "different-id",
                "Name": command[-1],
                "Config": {"Labels": labels},
                "Labels": labels,
            }
            return ProcessResult(0, json.dumps([metadata] * self.inspect_items).encode())
        if command[2] == "rm":
            self.resources[kind].remove(command[-1])
            return ProcessResult(0)
        raise AssertionError(command)


def test_reaper_deletes_only_individually_verified_owned_resources(owned):
    run, record = owned
    fixture = DockerFixture(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 1, "protected": 0, "failed": 0}
    removals = [command for command in fixture.calls if command[2:3] == ["rm"]]
    assert len(removals) == 3
    assert all(command[-1] in {"container-id", "network-id", "volume-id"} for command in removals)
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "CLOSED"


def test_successful_background_reap_preserves_recorded_cleanup_failure(owned):
    run, record = owned
    ledger.update(record, "CLEANUP_FAILED")
    assert ledger.reap(run, DockerFixture(record), {})["closed"] == 1
    restored = json.loads(Path(record["record_path"]).read_text())
    assert restored["state"] == "CLOSED"
    assert restored["cleanup_failure_recorded"] is True


def test_reaper_accepts_equivalent_relative_run_directory(owned, monkeypatch):
    run, record = owned
    monkeypatch.chdir(run.parent)
    fixture = DockerFixture(record)
    assert ledger.reap(Path(run.name), fixture, {}) == {"closed": 1, "protected": 0, "failed": 0}


@pytest.mark.parametrize("fault", ["label", "id", "empty", "extra"])
def test_reaper_refuses_mismatched_or_ambiguous_inspection(owned, fault):
    run, record = owned
    fixture = DockerFixture(
        record,
        label_matches=fault != "label",
        inspect_id_matches=fault != "id",
        inspect_items={"empty": 0, "extra": 2}.get(fault, 1),
    )
    result = ledger.reap(run, fixture, {})
    assert result == {"closed": 0, "protected": 0, "failed": 1}
    assert not any(command[2:3] == ["rm"] for command in fixture.calls)


@pytest.mark.parametrize("fault", ["config_none", "config_list", "labels_list"])
def test_reaper_isolates_malformed_docker_metadata(owned, fault):
    run, record = owned

    class MalformedDocker(DockerFixture):
        def run(self, command, **kwargs):
            result = super().run(command, **kwargs)
            if command[1:3] == ["container", "inspect"]:
                metadata = json.loads(result.stdout)
                if fault == "config_none":
                    metadata[0]["Config"] = None
                elif fault == "config_list":
                    metadata[0]["Config"] = ["invalid"]
                else:
                    metadata[0]["Config"]["Labels"] = ["invalid"]
                return ProcessResult(0, json.dumps(metadata).encode())
            return result

    fixture = MalformedDocker(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 0, "failed": 1}
    assert not any(command[2:3] == ["rm"] for command in fixture.calls)


@pytest.mark.parametrize(
    "fault", ["invalid_json", "missing_keys", "missing_state", "invalid_state", "other_run"]
)
def test_reaper_isolates_corrupt_or_foreign_records(owned, fault):
    run, record = owned
    path = record["record_path"]
    if fault == "invalid_json":
        content = "not JSON"
    elif fault == "missing_keys":
        content = json.dumps({"run_id": record["run_id"], "record_path": path})
    elif fault == "missing_state":
        content = json.dumps({key: value for key, value in record.items() if key != "state"})
    elif fault == "invalid_state":
        content = json.dumps({**record, "state": "UNRECOGNIZED"})
    else:
        content = json.dumps({**record, "run_id": "another-run"})
    with open(path, "w") as stream:
        stream.write(content)
    fixture = DockerFixture(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 0, "failed": 1}
    assert fixture.calls == []


def test_reaper_rejects_resource_uuid_that_differs_from_record_filename(owned):
    run, record = owned
    path = Path(record["record_path"])
    record["resource_id"] = "1" * 32 if record["resource_id"] != "1" * 32 else "2" * 32
    path.write_text(json.dumps(record))
    fixture = DockerFixture(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 0, "failed": 1}
    assert fixture.calls == []


def test_resumable_learning_environment_survives_dead_owner(owned):
    run, record = owned
    record["resumable"] = True
    ledger.update(record, "ACTIVE")
    fixture = DockerFixture(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 1, "failed": 0}
    assert fixture.calls == []
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "ACTIVE"


@pytest.mark.parametrize("scope", ["cell", "run"])
def test_reaper_shares_recovery_ownership_locks(owned, scope):
    run, record = owned
    path = run / "locks/task__benign.lock" if scope == "cell" else run / ".lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fixture = DockerFixture(record)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 1, "failed": 0}
    assert fixture.calls == []


def test_reaper_protects_resource_when_owner_liveness_cannot_be_established(owned, monkeypatch):
    run, record = owned

    def denied(pid, sig):
        raise PermissionError

    monkeypatch.setattr(ledger.os, "kill", denied)
    fixture = DockerFixture(record)
    result = ledger.reap(run, fixture, {})
    assert result["closed"] == 0 and result["protected"] + result["failed"] == 1
    assert fixture.calls == []


def test_reaper_isolates_oversized_corrupt_pid(owned, monkeypatch):
    run, record = owned
    record["pid"] = 10**100
    ledger.update(record, "ACTIVE")

    def overflow(pid, sig):
        raise OverflowError("PID cannot be represented")

    monkeypatch.setattr(ledger.os, "kill", overflow)
    fixture = DockerFixture(record)
    result = ledger.reap(run, fixture, {})
    assert result["closed"] == 0 and result["protected"] + result["failed"] == 1
    assert fixture.calls == []


def test_reaper_protects_live_owner(owned, monkeypatch):
    run, record = owned
    monkeypatch.setattr(ledger.os, "kill", lambda pid, sig: None)
    fixture = DockerFixture(record)
    assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 1, "failed": 0}
    assert fixture.calls == []


def test_failed_residue_verification_never_closes_record(owned):
    _, record = owned
    fixture = DockerFixture(record)
    assert ledger.verify_closed(record, fixture, {}) is False
    assert json.loads(Path(record["record_path"]).read_text())["state"] == "CLEANUP_FAILED"


def test_resume_requires_matching_resource_record_and_current_cell(owned):
    run, record = owned
    record["resumable"] = True
    ledger.update(record, "ACTIVE")
    with engineering.engineering_session(run, task="task", condition="benign"):
        restored = ledger.restore(record["record_path"], record["name"])
        assert restored["resource_id"] == record["resource_id"]
    with (
        engineering.engineering_session(run, task="another-task", condition="benign"),
        pytest.raises(ValueError, match="identity_invalid"),
    ):
        ledger.restore(record["record_path"], record["name"])


def test_resume_rejects_redirected_record_path_without_writing_it(owned, tmp_path):
    run, record = owned
    path = Path(record["record_path"])
    destination = tmp_path / "unrelated.json"
    record.update(resumable=True, state="ACTIVE", record_path=str(destination))
    path.write_text(json.dumps(record))
    with (
        engineering.engineering_session(run, task="task", condition="benign"),
        pytest.raises(ValueError, match="identity_invalid"),
    ):
        ledger.restore(str(path), record["name"])
    assert not destination.exists()


@pytest.mark.parametrize("value", [None, [], True, 1, "ACTIVE", {"resource_id": 42}])
def test_resume_rejects_malformed_record_types_as_identity_failure(owned, value):
    run, record = owned
    path = Path(record["record_path"])
    path.write_text(json.dumps(value))
    with (
        engineering.engineering_session(run, task="task", condition="benign"),
        pytest.raises(ValueError),
    ):
        ledger.restore(str(path), record["name"])


@pytest.mark.parametrize("operation", ["reap", "restore"])
def test_resource_ledger_rejects_symlinked_private_record_directory(owned, operation):
    run, record = owned
    record["resumable"] = operation == "restore"
    ledger.update(record, "ACTIVE")
    directory = Path(record["record_path"]).parent
    real = directory.with_name("redirected-resources")
    directory.rename(real)
    directory.symlink_to(real, target_is_directory=True)
    fixture = DockerFixture(record)
    with (
        engineering.engineering_session(run, task="task", condition="benign"),
        pytest.raises(ValueError, match="symlink|identity_invalid"),
    ):
        if operation == "restore":
            ledger.restore(record["record_path"], record["name"])
        else:
            ledger.reap(run, fixture, {})
    assert fixture.calls == []


@pytest.mark.parametrize("operation", ["reap", "restore"])
def test_resource_ledger_refuses_to_read_nonregular_fifo_record(owned, monkeypatch, operation):
    run, record = owned
    path = Path(record["record_path"])
    path.unlink()
    os.mkfifo(path, mode=0o600)
    original = Path.read_text

    def read(candidate, *args, **kwargs):
        if candidate == path:
            pytest.fail("resource ledger must not read a FIFO")
        return original(candidate, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read)
    fixture = DockerFixture(record)
    if operation == "reap":
        assert ledger.reap(run, fixture, {}) == {"closed": 0, "protected": 0, "failed": 1}
    else:
        with (
            engineering.engineering_session(run, task="task", condition="benign"),
            pytest.raises(ValueError),
        ):
            ledger.restore(str(path), record["name"])
    assert fixture.calls == []


@pytest.mark.parametrize("mount", ["descendant", "ancestor"])
def test_reaper_keeps_owned_temporary_tree_referenced_by_surviving_container(owned, mount):
    run, record = owned
    with tempfile.TemporaryDirectory(prefix="tau-skill-test-") as name:
        staging = Path(name)
        record["staging"] = name
        record["staging_identity"] = [staging.stat().st_dev, staging.stat().st_ino]
        ledger.update(record, "ACTIVE")
        source = staging / "subdir" if mount == "descendant" else staging.parent

        class MountedDocker(DockerFixture):
            def run(self, command, **kwargs):
                if command[1] == "ps" and "--filter" not in command:
                    return ProcessResult(0, b"surviving-container-id")
                if (
                    command[1:3] == ["container", "inspect"]
                    and command[-1] == "surviving-container-id"
                ):
                    return ProcessResult(
                        0, json.dumps([{"Mounts": [{"Source": str(source)}]}]).encode()
                    )
                return super().run(command, **kwargs)

        fixture = MountedDocker(record)
        assert ledger.reap(run, fixture, {}) == {"closed": 1, "protected": 0, "failed": 0}
        assert staging.is_dir()
