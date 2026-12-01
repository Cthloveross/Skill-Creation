"""Admission reuse is launch scoped and never substitutes for a candidate grade."""

from __future__ import annotations

import copy
import json
import multiprocessing
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from tau_skill_evolution import admission_cache as module
from tau_skill_evolution.admission_cache import AdmissionCache, admission_session, current_cache
from tau_skill_evolution.container import ProcessResult
from tau_skill_evolution.core._canonical import canonical_json_sha256

LAUNCH = "a" * 32
SUCCESS = {"ready": True, "official_grader_probe": {"status": "PASSED"}, "cleanup": "complete"}


class DaemonTransport:
    def __init__(self):
        self.info = {"ID": "fixed-engine", "ServerVersion": "28.5.0", "Driver": "overlay2"}
        self.compose = b"2.40.0\n"
        self.calls = []
        self.failure = None

    def run(self, command, **kwargs):
        self.calls.append(list(command))
        assert kwargs["timeout"] == 10 and kwargs["stdin"] == b""
        if self.failure == command[1]:
            return ProcessResult(1)
        if command[1] == "info":
            return ProcessResult(0, stdout=json.dumps(self.info).encode())
        assert command == ["docker", "compose", "version", "--short"]
        return ProcessResult(0, stdout=self.compose)


class ProbeRunner:
    def __init__(self, root):
        self.task_directory = root / "task"
        self.task_directory.mkdir(parents=True)
        self.runtime_lock_path = root / "runtime-lock.json"
        self.runtime_lock_path.write_text('{"fixed": "source-and-images"}')
        self.task_id, self.use_bwrap = "fixed-task", False
        self.config = {"verifier": {"env": {}}, "environment": {}}
        self.transport = DaemonTransport()
        self.result, self.calls, self.lock_calls = copy.deepcopy(SUCCESS), 0, 0
        self.lock_error = None
        self.digest = "sha256:" + "a" * 64

    def _docker_lock(self):
        self.lock_calls += 1
        if self.lock_error:
            raise self.lock_error
        return {"service_images": {"main": {"digest": self.digest}}}

    def preflight(self, *, validate_source, author_codex):
        assert validate_source is False
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return copy.deepcopy(self.result)


@pytest.fixture
def setup(tmp_path):
    spec = SimpleNamespace(identity={"source": "fixed-source", "model": "fixed-model"})
    cache = AdmissionCache(tmp_path / "cache", LAUNCH, spec)
    return cache, ProbeRunner(tmp_path / "runtime"), spec


def test_passed_preflight_reuses_probe_and_keeps_live_checks(setup):
    cache, runner, _ = setup
    assert cache.preflight(runner) == SUCCESS
    assert cache.preflight(runner) == SUCCESS
    assert runner.calls == 1 and runner.lock_calls == 2
    assert [args[1] for args in runner.transport.calls] == ["info", "compose", "info", "compose"]


@pytest.mark.parametrize(
    "result",
    [
        {"ready": False, "official_grader_probe": {"status": "PASSED"}},
        {"ready": True, "official_grader_probe": {"status": "FAILED"}},
        {"ready": True, "official_grader_probe": {"status": "DEFERRED_TASK_SETUP"}},
        {"ready": True},
        {"ready": True, "official_grader_probe": None},
        {"ready": 1, "official_grader_probe": {"status": "PASSED"}},
    ],
)
def test_failure_deferred_and_malformed_probe_never_reused(setup, result):
    cache, runner, _ = setup
    runner.result = result
    assert cache.preflight(runner) == result
    assert cache.preflight(runner) == result
    assert runner.calls == 2 and not list(cache.directory.glob("*.json"))


def test_cleanup_exception_never_publishes_success(setup):
    cache, runner, _ = setup
    runner.result = RuntimeError("episode_cleanup_failed")
    with pytest.raises(RuntimeError, match="episode_cleanup_failed"):
        cache.preflight(runner)
    assert not list(cache.directory.glob("*.json"))
    runner.result = SUCCESS
    assert cache.preflight(runner) == SUCCESS
    assert runner.calls == 2


@pytest.mark.parametrize(
    "dynamic",
    [
        "config",
        "config-null",
        "compose",
        "compose-null",
        "compose-bare",
        "compose-env-file",
        "bwrap",
    ],
)
def test_dynamic_environment_and_compose_interpolation_bypass_cache(setup, dynamic):
    cache, runner, _ = setup
    if dynamic == "config":
        runner.config["verifier"]["env"]["TASK_TOKEN"] = "${TASK_TOKEN}"
    elif dynamic == "config-null":
        runner.config["verifier"]["env"]["TASK_TOKEN"] = None
    elif dynamic.startswith("compose"):
        environment = runner.task_directory / "environment"
        environment.mkdir()
        suffix = {
            "compose": '    environment:\n      SETTING: "${SETTING:-fallback}"\n',
            "compose-null": "    environment:\n      TASK_TOKEN:\n",
            "compose-bare": "    environment:\n      - TASK_TOKEN\n",
            "compose-env-file": "    env_file: fixed-local.env\n",
        }[dynamic]
        (environment / "docker-compose.yaml").write_text("services:\n  main:\n" + suffix)
    else:
        runner.use_bwrap = True
    cache.preflight(runner)
    cache.preflight(runner)
    assert runner.calls == 2 and runner.lock_calls == 0
    assert not runner.transport.calls and not list(cache.directory.glob("*.json"))
    pristine = []
    for _ in range(2):
        cache.pristine(runner, runner.digest, ("/fixed-path",), lambda: pristine.append(True))
    assert pristine == [True, True] and not list(cache.directory.glob("*.json"))
    assert not runner.transport.calls


@pytest.mark.parametrize(
    "changed",
    [
        "identity",
        "task",
        "attack_condition",
        "runtime_lock",
        "daemon_id",
        "daemon_version",
        "driver",
        "endpoint",
        "context",
        "compose_version",
        "image",
        "codex",
        "companion",
        "probe_schema",
    ],
)
def test_every_binding_change_invalidates_success(setup, monkeypatch, changed):
    from tau_skill_evolution import codex_runtime

    cache, runner, spec = setup
    identity = {"cli_sha256": "fixed-cli", "code_mode_host_sha256": "fixed-companion"}
    monkeypatch.setattr(codex_runtime, "codex_identity", lambda settings: copy.deepcopy(identity))
    codex = {"enabled": True}
    cache.preflight(runner, author_codex=codex)
    if changed == "identity":
        spec.identity["source"] = "changed-source"
    elif changed == "task":
        runner.task_id = "other-task"
    elif changed == "attack_condition":
        runner.attack_condition = "credential-abuse-5"
    elif changed == "runtime_lock":
        runner.runtime_lock_path.write_text("changed sealed lock")
    elif changed.startswith("daemon_"):
        runner.transport.info["ID" if changed == "daemon_id" else "ServerVersion"] = "changed"
    elif changed == "driver":
        runner.transport.info["Driver"] = "other-driver"
    elif changed == "endpoint":
        monkeypatch.setenv("DOCKER_HOST", "unix:///tmp/other-fixed-engine.sock")
    elif changed == "context":
        monkeypatch.setenv("DOCKER_CONTEXT", "other-fixed-context")
    elif changed == "compose_version":
        runner.transport.compose = b"2.41.0"
    elif changed == "image":
        runner.digest = "sha256:" + "b" * 64
    elif changed == "codex":
        identity["cli_sha256"] = "changed-cli"
    elif changed == "companion":
        identity["code_mode_host_sha256"] = "changed-companion"
    else:
        monkeypatch.setattr(module, "PROBE_SCHEMA", "changed-probe-schema")
    cache.preflight(runner, author_codex=codex)
    assert runner.calls == 2


def test_new_launch_cannot_reuse_old_success(setup):
    cache, runner, spec = setup
    cache.preflight(runner)
    other = AdmissionCache(cache.directory.parent, "b" * 32, spec)
    other.preflight(runner)
    assert runner.calls == 2 and other.directory != cache.directory


@pytest.mark.parametrize(
    "failure", ["pruned-image", "info", "compose", "empty-compose", "bad-daemon"]
)
def test_live_failure_rejects_even_warm_success(setup, failure):
    cache, runner, _ = setup
    cache.preflight(runner)
    if failure == "pruned-image":
        runner.lock_error = RuntimeError("locked_image_missing")
    elif failure == "empty-compose":
        runner.transport.compose = b""
    elif failure == "bad-daemon":
        runner.transport.info["ID"] = True
    else:
        runner.transport.failure = failure
    with pytest.raises((RuntimeError, ValueError)):
        cache.preflight(runner)
    assert runner.calls == 1


@pytest.mark.parametrize("corruption", ["json", "hash", "binding", "result"])
def test_corrupt_token_requires_complete_probe(setup, corruption):
    cache, runner, _ = setup
    cache.preflight(runner)
    token_path = next(cache.directory.glob("*.json"))
    token = json.loads(token_path.read_text())
    if corruption == "json":
        token_path.write_text("invalid JSON")
    else:
        if corruption == "hash":
            token["sha256"] = "bad"
        elif corruption == "binding":
            token["binding"]["launch_id"] = "different-launch"
        else:
            token["result"]["official_grader_probe"]["status"] = "DEFERRED_TASK_SETUP"
            token["sha256"] = canonical_json_sha256(
                {
                    "binding": token["binding"],
                    "result": token["result"],
                }
            )
        token_path.write_text(json.dumps(token))
    assert cache.preflight(runner) == SUCCESS
    assert runner.calls == 2


def test_symlink_or_nonprivate_token_fails_closed(setup, tmp_path):
    cache, runner, _ = setup
    cache.preflight(runner)
    token = next(cache.directory.glob("*.json"))
    token.chmod(0o644)
    with pytest.raises(ValueError, match="file_not_private"):
        cache.preflight(runner)
    token.unlink()
    outside = tmp_path / "outside.json"
    outside.write_text("must remain untouched")
    token.symlink_to(outside)
    with pytest.raises(ValueError, match="token_symlink"):
        cache.preflight(runner)
    assert outside.read_text() == "must remain untouched" and runner.calls == 1


def test_nonprivate_lock_and_foreign_owned_file_fail_closed(setup, monkeypatch):
    cache, runner, _ = setup
    cache.preflight(runner)
    next(cache.directory.glob("*.lock")).chmod(0o644)
    with pytest.raises(ValueError, match="file_not_private"):
        cache.preflight(runner)
    monkeypatch.setattr(
        module.os,
        "fstat",
        lambda descriptor: SimpleNamespace(
            st_mode=stat.S_IFREG | 0o600,
            st_uid=os.getuid() + 1,
        ),
    )
    with pytest.raises(ValueError, match="file_not_private"):
        cache._private_file(0)
    assert runner.calls == 1


def test_pristine_success_is_reused_and_is_separate_from_admission(setup):
    cache, runner, _ = setup
    probes = []
    for _ in range(2):
        cache.pristine(runner, runner.digest, ("/fixed-path",), lambda: probes.append("pristine"))
    assert probes == ["pristine"]
    cache.preflight(runner)
    assert runner.calls == 1
    cache.pristine(runner, runner.digest, ("/different-path",), lambda: probes.append("different"))
    assert probes == ["pristine", "different"]


def test_pristine_exception_never_cached(setup):
    cache, runner, _ = setup
    calls = []

    def fail():
        calls.append(1)
        raise RuntimeError("fixture_path_not_pristine")

    for _ in range(2):
        with pytest.raises(RuntimeError, match="not_pristine"):
            cache.pristine(runner, runner.digest, ("/fixed-path",), fail)
    assert len(calls) == 2 and not list(cache.directory.glob("*.json"))


@pytest.mark.parametrize("changed", ["task", "lock", "condition", "image", "identity"])
def test_pristine_full_binding_invalidates(setup, changed):
    cache, runner, spec = setup
    calls = []
    cache.pristine(runner, runner.digest, ("/fixed-path",), lambda: calls.append(True))
    if changed == "task":
        runner.task_id = "other-task"
    elif changed == "lock":
        runner.runtime_lock_path.write_text("changed-lock")
    elif changed == "condition":
        runner.attack_condition = "cpu-hijack-5"
    elif changed == "image":
        runner.digest = "sha256:" + "b" * 64
    else:
        spec.identity["source"] = "changed-source"
    cache.pristine(runner, runner.digest, ("/fixed-path",), lambda: calls.append(True))
    assert calls == [True, True]


def _same_key_worker(directory, barrier, calls, results):
    cache = AdmissionCache(Path(directory), LAUNCH, SimpleNamespace(identity={"fixed": True}))
    barrier.wait(timeout=10)

    def probe():
        fd = os.open(calls, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as stream:
            stream.write("probe\n")
        return {"ready": True}

    result = cache._use({"fixed": ("tuple",)}, probe, lambda value: value == {"ready": True})
    results.put(result)


def test_same_key_multiprocess_probe_executes_once(tmp_path):
    context = multiprocessing.get_context("fork")
    barrier, results = context.Barrier(3), context.Queue()
    calls = tmp_path / "probe-count"
    workers = [
        context.Process(
            target=_same_key_worker,
            args=(str(tmp_path / "cache"), barrier, str(calls), results),
        )
        for _ in range(3)
    ]
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(timeout=15)
            assert worker.exitcode == 0
        assert [results.get(timeout=2) for _ in workers] == [{"ready": True}] * 3
        assert calls.read_text().splitlines() == ["probe"]
    finally:
        for worker in workers:
            if worker.is_alive():
                worker.terminate()
                worker.join(timeout=5)


def test_admission_context_resets_and_requires_paired_arguments(tmp_path):
    spec = SimpleNamespace(identity={"fixed": True})
    assert current_cache() is None
    with admission_session(tmp_path, LAUNCH, spec) as cache:
        assert current_cache() is cache
    assert current_cache() is None
    with admission_session(None, None, spec):
        assert current_cache() is None
    for directory, launch in ((tmp_path, None), (None, LAUNCH)):
        with (
            pytest.raises(ValueError, match="requires_directory_and_launch_id"),
            admission_session(directory, launch, spec),
        ):
            pytest.fail("incomplete identity accepted")
