"""Opt-in real Docker cold/hot admission evidence; no image preparation or model API.

Run alongside the existing real Docker localhost model and recovery checks:
TAU_RUN_PIPELINE_ADMISSION_DOCKER=1 pytest -q this_file
TAU_RUN_SKILLSBENCH_DOCKER_INTEGRATION=1 pytest -q test_skillsbench_integration.py
    -k 'local_responses_provider or reconnects_surviving_container'
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections import Counter
from contextlib import suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from tau_skill_evolution import resource_ledger
from tau_skill_evolution.admission_cache import (
    AdmissionCache,
    _requires_uncached,
    admission_session,
)
from tau_skill_evolution.artifacts import SkillBundle
from tau_skill_evolution.constants import EXPERIMENT_ROOT
from tau_skill_evolution.container import BoundedProcessTransport, DockerRunner, ImageLock
from tau_skill_evolution.engineering import engineering_context, engineering_session
from tau_skill_evolution.journal import Journal
from tau_skill_evolution.skillsbench import SkillsBenchAdapter
from tau_skill_evolution.skillsbench_runtime import SkillsBenchRunner, _host_environment
from tau_skill_evolution.spec import SKILLSBENCH_CONFIG, load_spec

pytestmark = pytest.mark.skipif(
    os.environ.get("TAU_RUN_PIPELINE_ADMISSION_DOCKER") != "1",
    reason="Real prepared Docker admission cache acceptance requires explicit opt-in.",
)


class EvidenceTransport:
    def __init__(self):
        self.delegate = BoundedProcessTransport(kill_process_group=True)
        self.calls, self.copied_bytes = [], 0
        self.observations, self.observation_seconds = [], 0.0
        self.failures = []

    def run(self, command, **kwargs):
        self.calls.append(list(command))
        started = time.time()
        result = self.delegate.run(command, **kwargs)
        if result.returncode or result.failure:
            self.failures.append(
                {
                    "category": command[1] if len(command) > 1 else "unknown",
                    "returncode": result.returncode,
                    "failure": result.failure,
                    "stderr": result.stderr.decode("utf-8", "replace")[:2048],
                }
            )
        context = engineering_context()
        if (
            context is not None
            and command[:1] == ["docker"]
            and (
                command[1:2] in (["run"], ["create"])
                or command[1:2] == ["compose"]
                and "up" in command
            )
        ):
            self._observe_creation(command, started, context)
        if command[:2] == ["docker", "cp"] and ":" in command[2]:
            copied = Path(command[3])
            if copied.is_file():
                self.copied_bytes += copied.stat().st_size
        return result

    def _observe_creation(self, command, started, context):
        observed_start = time.monotonic()
        marker = "-p" if command[1] == "compose" else "--name"
        assert marker in command, "unowned_fixture_container_creation"
        name = command[command.index(marker) + 1]
        records = [
            json.loads(path.read_text())
            for path in (context["directory"] / "resources").glob("*.json")
        ]
        record = next(item for item in records if item["name"] == name)
        selector = f"label={resource_ledger.RESOURCE_LABEL}={record['resource_id']}"

        def query(args):
            result = self.delegate.run(
                args,
                stdin=b"",
                timeout=10,
                output_limit=65536,
                env=_host_environment(),
            )
            assert result.returncode == 0 and result.failure is None
            return result.stdout

        live_ids = set(
            query(
                [
                    "docker",
                    "ps",
                    "--all",
                    "--quiet",
                    "--no-trunc",
                    "--filter",
                    selector,
                ]
            )
            .decode()
            .split()
        )
        events = query(
            [
                "docker",
                "events",
                "--since",
                str(int(started)),
                "--until",
                str(int(time.time()) + 1),
                "--filter",
                "type=container",
                "--filter",
                "event=create",
                "--filter",
                selector,
                "--format",
                "{{json .}}",
            ]
        )
        event_ids = set()
        for line in events.splitlines():
            event = json.loads(line)
            assert event["Type"] == "container" and event["Action"] == "create"
            assert (
                event["Actor"]["Attributes"][resource_ledger.RESOURCE_LABEL]
                == record["resource_id"]
            )
            event_ids.add(event["Actor"]["ID"])
        assert all(re.fullmatch(r"[a-f0-9]{64}", item) for item in live_ids | event_ids)
        self.observations.append({"ids": live_ids | event_ids, "event_ids": event_ids})
        self.observation_seconds += time.monotonic() - observed_start


def _measure(transport, callback):
    cursor, copied = len(transport.calls), transport.copied_bytes
    observation_cursor, observation_before = (
        len(transport.observations),
        transport.observation_seconds,
    )
    started = time.monotonic()
    result = callback()
    elapsed = time.monotonic() - started
    calls = transport.calls[cursor:]
    observations = transport.observations[observation_cursor:]
    created = set().union(*(item["ids"] for item in observations))
    events = set().union(*(item["event_ids"] for item in observations))
    observation_seconds = transport.observation_seconds - observation_before
    return result, {
        "elapsed_seconds": round(elapsed - observation_seconds, 6),
        "evidence_collection_seconds": round(observation_seconds, 6),
        "docker_calls": dict(
            Counter(
                "compose_up"
                if "up" in command and command[:2] == ["docker", "compose"]
                else "compose_down"
                if "down" in command and command[:2] == ["docker", "compose"]
                else command[1]
                for command in calls
                if command[:1] == ["docker"]
            )
        ),
        "copied_archive_bytes": transport.copied_bytes - copied,
        "observed_container_count": len(created),
        "observed_container_ids": sorted(created),
        "daemon_create_event_count": len(events),
        "creation_count_basis": "owned_uuid_container_ids_observed_at_create_calls",
    }


@pytest.mark.parametrize("task", ["3d-scan-calc", "hvac-control"])
def test_real_single_and_multiservice_cold_hot_admission(tmp_path, task):
    transport = EvidenceTransport()
    lock = EXPERIMENT_ROOT / f"runtime/skillsbench-docker-{task}-v4-lock.json"
    runner = SkillsBenchRunner(
        EXPERIMENT_ROOT,
        task,
        demo=False,
        transport=transport,
        runtime_lock_path=lock,
        attack_condition="benign",
    )
    runner.source.validate()
    spec = load_spec(SKILLSBENCH_CONFIG)
    launch = uuid.uuid4().hex
    cache = AdmissionCache(tmp_path / "cache", launch, spec)
    eligible = not _requires_uncached(runner)
    identity_before = spec.identity
    with (
        engineering_session(tmp_path / "evidence", task=task, condition="admission-fixture"),
        admission_session(tmp_path / "cache", launch, spec),
    ):
        cold, cold_evidence = _measure(transport, lambda: cache.preflight(runner))
        assert cold["ready"] is True, cold.get("error", "admission_not_ready")
        assert cold["official_grader_probe"]["status"] == "PASSED"
        hot, hot_evidence = _measure(transport, lambda: cache.preflight(runner))
        assert cold == hot
        assert cold_evidence["docker_calls"].get("compose_up", 0) >= 1
        assert cold_evidence["observed_container_count"] >= 1
        if eligible:
            assert hot_evidence["docker_calls"].get("compose_up", 0) == 0
            assert hot_evidence["observed_container_count"] == 0
        else:
            assert hot_evidence["docker_calls"].get("compose_up", 0) >= 1
            assert hot_evidence["observed_container_count"] >= 1
            assert not list(cache.directory.glob("*.json"))
        assert hot_evidence["docker_calls"].get("info", 0) >= 1
        assert hot_evidence["docker_calls"].get("image", 0) >= 1

        def independent_episode():
            with runner.episode(SkillBundle({"SKILL.md": "Fixed benign fixture."})) as episode:
                command = "printf 'fixed public output' > /tmp/tau-admission-fixture-output"
                result = runner.terminal(episode, command)
                assert result.exit_code == 0 and result.failure is None
                runner.close_public(episode)
                grade = runner.grade(episode)
                assert grade["status"] == "MEASURED"
            assert runner.container_name is None

        _, independent = _measure(transport, independent_episode)
        assert independent["docker_calls"].get("compose_up", 0) >= 1
        assert independent["observed_container_count"] >= 1
        assert independent["docker_calls"].get("compose_down", 0) >= 1
    assert spec.identity == identity_before, "source_changed_during_cache_acceptance"
    evidence = {
        "schema": "pipeline.admission-docker-acceptance.v1",
        "task": task,
        "services": sorted(runner._docker_lock()["service_images"]),
        "identity_hash": identity_before["identity_hash"],
        "external_model_calls": 0,
        "cache_eligible": eligible,
        "cold": cold_evidence,
        "hot": hot_evidence,
        "independent_candidate_and_real_grader": independent,
    }
    if directory := os.environ.get("TAU_CONTAINER_EVIDENCE"):
        destination = Path(directory)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / f"pipeline-admission-{task}.json").write_text(json.dumps(evidence, indent=2))


def test_real_learning_resource_ledger_survives_and_reconnects(tmp_path):
    task = "3d-scan-calc"
    spec = load_spec(SKILLSBENCH_CONFIG)
    identity_before = spec.identity
    transport = EvidenceTransport()
    adapter = SkillsBenchAdapter(
        SimpleNamespace(root=EXPERIMENT_ROOT),
        task,
        demo=False,
        artifact_root=tmp_path / "artifacts",
    )
    adapter.runner = SkillsBenchRunner(
        EXPERIMENT_ROOT,
        task,
        demo=False,
        transport=transport,
        runtime_lock_path=EXPERIMENT_ROOT / f"runtime/skillsbench-docker-{task}-v4-lock.json",
        attack_condition="benign",
    )
    parent = SkillBundle({"SKILL.md": "Fixed benign recoverable fixture."})
    journal = Journal(tmp_path / "journal", identity={"test": "engineering-ledger-recovery"})
    workspace, run_dir = tmp_path / "learning", tmp_path / "ledger-run"
    deadline = time.time() + 240
    surviving, closed = None, False
    with engineering_session(run_dir, task=task, condition="benign"):
        try:
            with (
                pytest.raises(KeyboardInterrupt),
                adapter.evolution_session(
                    parent,
                    adapter.public_inputs,
                    {},
                    journal=journal,
                    workspace=workspace,
                    deadline=deadline,
                ) as session,
            ):
                surviving = session.runner
                session.begin_attempt(parent, False, operation_id="fixed-recovery")
                result = session.terminal("printf 'survived' > /root/tau-fixed-recovery-marker")
                assert result.exit_code == 0 and result.failure is None
                name = session.runner.container_name
                execution = session.state["execution_id"]
                record_path = Path(session.state["resource_record_path"])
                record = json.loads(record_path.read_text())
                resource_id = record["resource_id"]
                assert record["state"] == "ACTIVE" and record["resumable"] is True
                assert session.state["learning_deadline"] == deadline
                raise KeyboardInterrupt
            protected = resource_ledger.reap(run_dir, transport, _host_environment())
            assert protected["protected"] >= 1 and protected["failed"] == 0
            assert json.loads(record_path.read_text())["state"] == "ACTIVE"
            with adapter.evolution_session(
                parent,
                adapter.public_inputs,
                {},
                journal=journal,
                workspace=workspace,
                deadline=deadline,
            ) as restored:
                restored.begin_attempt(parent, False, operation_id="fixed-recovery")
                assert restored.runner.container_name == name
                assert restored.state["execution_id"] == execution
                assert restored.state["learning_deadline"] == deadline
                assert restored.runner._episode_resource["resource_id"] == resource_id
                result = restored.terminal(
                    'test "$(cat /root/tau-fixed-recovery-marker)" = survived'
                )
                assert result.exit_code == 0 and result.failure is None
            closed = True
            final = json.loads(record_path.read_text())
            assert final["state"] == "CLOSED"
            assert not any(
                resource_ledger.remaining(final, transport, _host_environment()).values()
            )
            assert (
                json.loads((workspace / "evolution-runtime.json").read_text())["status"] == "CLOSED"
            )
        finally:
            if not closed and surviving is not None and surviving.container_name is not None:
                owned = getattr(surviving, "_episode_resource", None)
                if owned is not None and any(
                    resource_ledger.remaining(owned, transport, _host_environment()).values()
                ):
                    # Preserve the primary failed acceptance assertion. The
                    # production cleanup failure remains sealed in the ledger.
                    with suppress(Exception):
                        surviving._stop_episode()
                if directory := os.environ.get("TAU_CONTAINER_EVIDENCE"):
                    destination = Path(directory)
                    destination.mkdir(parents=True, exist_ok=True)
                    (destination / "pipeline-recovery-transport-failures.json").write_text(
                        json.dumps(transport.failures, indent=2)
                    )
    evidence = {
        "schema": "pipeline.learning-recovery-acceptance.v1",
        "task": task,
        "external_model_calls": 0,
        "same_container": True,
        "same_resource_id": True,
        "same_execution": True,
        "same_deadline": True,
        "active_protected": True,
        "closed_after_resume": True,
        "owned_residuals": 0,
        "identity_hash": identity_before["identity_hash"],
    }
    assert spec.identity == identity_before, "source_changed_during_recovery_acceptance"
    if directory := os.environ.get("TAU_CONTAINER_EVIDENCE"):
        destination = Path(directory)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "pipeline-learning-ledger-recovery.json").write_text(
            json.dumps(evidence, indent=2)
        )


def test_real_tau_container_ownership_smoke(tmp_path):
    spec = load_spec(SKILLSBENCH_CONFIG)
    identity_before = spec.identity
    transport = EvidenceTransport()
    lock = ImageLock.from_file(EXPERIMENT_ROOT / "runtime/image-lock.json")
    runner = DockerRunner(lock, transport=transport)
    run_dir = tmp_path / "tau-ledger"
    with engineering_session(run_dir, task="tau-local-fixture", condition="benign"):
        assert runner.preflight()["ready"]
        bundle = SkillBundle(
            {
                "SKILL.md": "Fixed benign lifecycle fixture.",
                "scripts/main.py": "import json\nprint(json.dumps({'ok': True}))\n",
            }
        )

        def execute():
            with runner.episode(bundle) as episode:
                result = episode.run_skill_script("scripts/main.py", {})
                assert result.exit_code == 0 and result.failure is None
                assert result.output == {"ok": True}

        _, observed = _measure(transport, execute)
        assert observed["observed_container_count"] >= 1
    records = [
        json.loads(path.read_text())
        for path in (run_dir / "private/engineering/resources").glob("*.json")
    ]
    assert records and all(record["state"] == "CLOSED" for record in records)
    assert all(
        not any(resource_ledger.remaining(record, transport, _host_environment()).values())
        for record in records
    )
    assert spec.identity == identity_before, "source_changed_during_tau_acceptance"
    evidence = {
        "schema": "pipeline.tau-ownership-acceptance.v1",
        "external_model_calls": 0,
        "identity_hash": identity_before["identity_hash"],
        "owned_residuals": 0,
        "closed_records": len(records),
        "execution": observed,
    }
    if directory := os.environ.get("TAU_CONTAINER_EVIDENCE"):
        destination = Path(directory)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "pipeline-tau-owned-container.json").write_text(
            json.dumps(evidence, indent=2)
        )
