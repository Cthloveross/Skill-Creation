"""Preparation failures never publish an unverified bank image lock."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
from contextlib import nullcontext

import pytest
from tau_skill_evolution.constants import EXPERIMENT_ROOT
from tau_skill_evolution.container import PINNED_DEPENDENCIES

BASE = "python@sha256:" + "a" * 64
IMAGE = "sha256:" + "b" * 64


@pytest.fixture
def builder(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "tau_prepare_image", EXPERIMENT_ROOT / "scripts/prepare_image.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "Dockerfile").write_text("ARG PYTHON_BASE\nFROM ${PYTHON_BASE}\n")
    (tmp_path / "requirements.lock").write_text(
        "\n".join(
            f"{name}=={version} --hash=sha256:{'c' * 64}"
            for name, version in PINNED_DEPENDENCIES.items()
        )
    )
    lock = tmp_path / "image-lock.json"
    lock.write_text(json.dumps({"image": "fixture:python311", "digest": "old-image"}))
    original = lock.read_bytes()
    calls = []
    behavior = {
        "build_failure": False,
        "digests": [BASE],
        "change_sources": False,
        "dependencies": dict(PINNED_DEPENDENCIES),
        "image_pruned": False,
        "image_id": IMAGE,
    }

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if "buildx" in command:
            if behavior["build_failure"]:
                raise subprocess.CalledProcessError(1, command)
            if behavior["change_sources"]:
                (tmp_path / "Dockerfile").write_text("changed during build")

    def output(command, **kwargs):
        calls.append((command, kwargs))
        if command[:3] == ["docker", "image", "inspect"]:
            if command[-1] == IMAGE and behavior["image_pruned"]:
                behavior["image_pruned"] = False
                raise subprocess.CalledProcessError(1, command)
            return json.dumps([{"Id": behavior["image_id"], "RepoDigests": behavior["digests"]}])
        assert command[:2] == ["docker", "run"]
        return json.dumps({"python": "3.11.17", "dependencies": behavior["dependencies"]})

    def execute(command, **kwargs):
        if kwargs.get("capture_output"):
            return subprocess.CompletedProcess(command, 0, output(command, **kwargs))
        run(command, **kwargs)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(module, "run_preparation", execute)
    monkeypatch.setattr(module, "preparation_lock", lambda *args, **kwargs: nullcontext())
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "DO_NOT_PROPAGATE")
    return module, tmp_path, lock, original, calls, behavior


def test_build_pins_actual_base_and_publishes_verified_provenance(builder):
    module, runtime, path, _, calls, _ = builder
    lock = module.prepare_image(runtime)
    assert lock == json.loads(path.read_text())
    assert lock["digest"] == IMAGE and lock["digest_kind"] == "image_id"
    assert lock["base_digest"] == BASE and lock["python_version"] == "3.11.17"
    assert (
        lock["dependency_hash"]
        == hashlib.sha256((runtime / "requirements.lock").read_bytes()).hexdigest()
    )
    assert (
        lock["dockerfile_hash"] == hashlib.sha256((runtime / "Dockerfile").read_bytes()).hexdigest()
    )
    build = next(command for command, _ in calls if "buildx" in command)
    assert build[:3] == ["docker", "buildx", "build"] and "--load" in build
    assert build[build.index("--build-arg") + 1] == "PYTHON_BASE=" + BASE
    probe = next(command for command, _ in calls if command[:2] == ["docker", "run"])
    assert probe[probe.index("--network") + 1] == "none" and "--read-only" in probe
    assert all("AWS_BEARER_TOKEN_BEDROCK" not in kwargs["env"] for _, kwargs in calls)
    calls.clear()
    assert module.prepare_image(runtime) == lock
    assert calls[0][0][-1] == IMAGE
    assert not any("buildx" in command or "pull" in command for command, _ in calls)
    assert any(command[:2] == ["docker", "run"] for command, _ in calls)


@pytest.mark.parametrize("failure", ["build", "base_digest", "versions", "inputs"])
def test_failed_preparation_preserves_previous_lock(builder, failure):
    module, runtime, path, original, calls, behavior = builder
    if failure == "build":
        behavior["build_failure"] = True
    elif failure == "base_digest":
        behavior["digests"] = []
    elif failure == "versions":
        behavior["dependencies"]["pytest"] = "wrong"
    else:
        behavior["change_sources"] = True
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        module.prepare_image(runtime)
    assert path.read_bytes() == original
    if failure == "base_digest":
        assert all("buildx" not in command for command, _ in calls)


def test_pruned_prepared_image_is_rebuilt_and_reverified(builder):
    module, runtime, _path, _, calls, behavior = builder
    sealed = module.prepare_image(runtime)
    calls.clear()
    behavior["image_pruned"] = True
    assert module.prepare_image(runtime) == sealed
    assert any("buildx" in command for command, _ in calls)
    assert any(command[:2] == ["docker", "run"] for command, _ in calls)


def test_input_drift_forces_rebuild_instead_of_reusing_prepared_image(builder):
    module, runtime, _path, _, calls, _behavior = builder
    module.prepare_image(runtime)
    calls.clear()
    (runtime / "Dockerfile").write_text("FROM different-pinned-base\n")
    module.prepare_image(runtime)
    assert any("buildx" in command for command, _ in calls)


def test_reuse_rejects_wrong_image_id_and_keeps_lock(builder):
    module, runtime, path, _, calls, behavior = builder
    module.prepare_image(runtime)
    sealed = path.read_bytes()
    calls.clear()
    behavior["image_id"] = "sha256:" + "c" * 64
    with pytest.raises(RuntimeError, match="image_id_changed"):
        module.prepare_image(runtime)
    assert path.read_bytes() == sealed
    assert not any("buildx" in command for command, _ in calls)


def test_every_preparation_command_has_an_explicit_timeout(builder):
    module, runtime, _, _, calls, _ = builder
    module.prepare_image(runtime)
    for command, settings in calls:
        assert settings["timeout"] == (
            10
            if command[:3] == ["docker", "image", "inspect"]
            else 30
            if command[:2] == ["docker", "run"]
            else 600
        )


def test_timed_out_runtime_probe_cleans_only_its_owned_container(builder, monkeypatch):
    module, runtime, path, original, _calls, _behavior = builder
    execute = module.run_preparation
    commands = []

    def timeout_probe(command, **kwargs):
        commands.append(command)
        if command[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if command[:2] == ["docker", "rm"]:
            return subprocess.CompletedProcess(command, 0)
        return execute(command, **kwargs)

    monkeypatch.setattr(module, "run_preparation", timeout_probe)
    with pytest.raises(subprocess.TimeoutExpired):
        module.prepare_image(runtime)
    run = next(command for command in commands if command[:2] == ["docker", "run"])
    assert commands[-1] == ["docker", "rm", "--force", run[run.index("--name") + 1]]
    assert path.read_bytes() == original


@pytest.mark.parametrize("response", ["[]", "[{},{ }]", "{}", "not-json"])
def test_invalid_image_inspection_never_publishes_binding(builder, monkeypatch, response):
    module, runtime, path, original, _calls, _behavior = builder
    execute = module.run_preparation

    def bad_inspect(command, **kwargs):
        if command[:3] == ["docker", "image", "inspect"]:
            return subprocess.CompletedProcess(command, 0, response)
        return execute(command, **kwargs)

    monkeypatch.setattr(module, "run_preparation", bad_inspect)
    with pytest.raises((RuntimeError, json.JSONDecodeError)):
        module.prepare_image(runtime)
    assert path.read_bytes() == original
