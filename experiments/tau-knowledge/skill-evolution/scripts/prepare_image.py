#!/usr/bin/env python3
"""Build and verify the bank sandbox using a real, immutable Python base."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import uuid
from contextlib import suppress
from pathlib import Path

from tau_skill_evolution.artifacts import atomic_json
from tau_skill_evolution.container import PINNED_DEPENDENCIES, ImageLock
from tau_skill_evolution.preparation import preparation_lock, run_preparation


def prepare_image(runtime: Path) -> dict:
    env = {
        name: os.environ[name]
        for name in ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")
        if name in os.environ
    }
    image = json.loads((runtime / "image-lock.json").read_text())["image"]
    with preparation_lock("tau-image:" + image, env=env):
        return _prepare_image_locked(runtime, env)


def _inspect(reference: str, env: dict) -> dict:
    result = json.loads(
        run_preparation(
            ["docker", "image", "inspect", reference],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        ).stdout
    )
    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        raise RuntimeError("image_inspection_invalid")
    return result[0]


def _verify(digest: str, env: dict) -> dict:
    name = "tau-prepare-" + uuid.uuid4().hex
    try:
        result = run_preparation(
            [
                "docker",
                "run",
                "--rm",
                "--name",
                name,
                "--pull",
                "never",
                "--network",
                "none",
                "--read-only",
                "--cpus",
                "1",
                "--memory",
                "1g",
                "--memory-swap",
                "1g",
                "--pids-limit",
                "64",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                digest,
                "python",
                "-c",
                "import json,platform,numpy,pandas,pytest;"
                "print(json.dumps({'python':platform.python_version(),'dependencies':"
                "{'numpy':numpy.__version__,'pandas':pandas.__version__,'pytest':pytest.__version__}}))",
            ],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
    except BaseException:
        # Killing the Docker client alone does not remove an already-created container.
        with suppress(OSError, subprocess.SubprocessError):
            run_preparation(
                ["docker", "rm", "--force", name],
                check=True,
                capture_output=True,
                env=env,
                timeout=10,
            )
        raise
    verification = json.loads(result.stdout)
    if not verification["python"].startswith("3.11.") or (
        verification["dependencies"] != PINNED_DEPENDENCIES
    ):
        raise RuntimeError("built_image_runtime_versions_differ")
    return verification


def _prepare_image_locked(runtime: Path, env: dict) -> dict:
    path = runtime / "image-lock.json"
    lock = json.loads(path.read_text())
    requirements = runtime / "requirements.lock"
    dependency_hash = hashlib.sha256(requirements.read_bytes()).hexdigest()
    dockerfile_hash = hashlib.sha256((runtime / "Dockerfile").read_bytes()).hexdigest()
    ImageLock(lock["image"], None, dependency_hash, requirements).validate_dependencies()
    reusable = (
        lock.get("dependency_hash") == dependency_hash
        and lock.get("dockerfile_hash") == dockerfile_hash
        and lock.get("digest_kind") == "image_id"
        and lock.get("platform") == "linux/amd64"
        and isinstance(lock.get("digest"), str)
        and re.fullmatch(r"sha256:[0-9a-f]{64}", lock["digest"])
    )
    if reusable:
        try:
            inspected = _inspect(lock["digest"], env)
        except subprocess.CalledProcessError:
            # A pruned image must be rebuilt; a prior file alone is not readiness.
            pass
        else:
            if inspected.get("Id") != lock["digest"]:
                raise RuntimeError("prepared_image_id_changed")
            verification = _verify(lock["digest"], env)
            if verification["python"] != lock.get("python_version") or verification[
                "dependencies"
            ] != lock.get("dependencies"):
                raise RuntimeError("prepared_image_runtime_versions_changed")
            if dependency_hash != hashlib.sha256(requirements.read_bytes()).hexdigest() or (
                dockerfile_hash != hashlib.sha256((runtime / "Dockerfile").read_bytes()).hexdigest()
            ):
                raise RuntimeError("image_build_inputs_changed")
            return lock
    base_image = lock.get("base_image", "python:3.11-slim")
    source = lock.get("base_digest") or base_image
    run_preparation(
        ["docker", "pull", "--platform", "linux/amd64", source],
        check=True,
        env=env,
        timeout=600,
    )
    inspected = _inspect(source, env)
    digests = inspected.get("RepoDigests") or []
    base_digest = source if source in digests else next(iter(digests), None)
    if not isinstance(base_digest, str) or not re.fullmatch(
        r"[A-Za-z0-9/_.:\-]+@sha256:[0-9a-f]{64}", base_digest
    ):
        raise RuntimeError("python_base_repository_digest_missing")
    run_preparation(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "--platform",
            "linux/amd64",
            "--tag",
            lock["image"],
            "--build-arg",
            "PYTHON_BASE=" + base_digest,
            str(runtime),
        ],
        check=True,
        env=env,
        timeout=600,
    )
    image = _inspect(lock["image"], env)
    digest = image.get("Id")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise RuntimeError("built_image_id_missing")
    verification = _verify(digest, env)
    if dependency_hash != hashlib.sha256(requirements.read_bytes()).hexdigest() or (
        dockerfile_hash != hashlib.sha256((runtime / "Dockerfile").read_bytes()).hexdigest()
    ):
        raise RuntimeError("image_build_inputs_changed")
    lock.update(
        digest=digest,
        digest_kind="image_id",
        dependency_hash=dependency_hash,
        base_image=base_image,
        base_digest=base_digest,
        dockerfile_hash=dockerfile_hash,
        platform="linux/amd64",
        python_version=verification["python"],
        dependencies=verification["dependencies"],
    )
    atomic_json(path, lock)
    return lock


if __name__ == "__main__":
    runtime = Path(__file__).resolve().parent.parent / "runtime"
    print(json.dumps(prepare_image(runtime), indent=2))
