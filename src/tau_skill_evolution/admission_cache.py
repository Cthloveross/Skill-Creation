"""Launch-scoped deterministic admission probes; never candidate evaluations."""

from __future__ import annotations

import contextvars
import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from .artifacts import atomic_json
from .core._canonical import canonical_json_bytes, canonical_json_sha256
from .engineering import emit, private_directory

PROBE_SCHEMA = "skillsbench.admission-cache.v1"
_cache: contextvars.ContextVar[Any] = contextvars.ContextVar("admission_cache", default=None)


@contextmanager
def admission_session(directory: Path | None, launch_id: str | None, spec: Any):
    if (directory is None) != (launch_id is None):
        raise ValueError("admission_cache_requires_directory_and_launch_id")
    instance = AdmissionCache(directory, launch_id, spec) if directory is not None else None
    token = _cache.set(instance)
    try:
        yield instance
    finally:
        _cache.reset(token)


def current_cache() -> Any:
    return _cache.get()


def _dynamic(value: Any) -> bool:
    if isinstance(value, str):
        return "$" in value
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "env_file":
                return True
            if key in {"env", "environment"}:
                if isinstance(item, dict) and any(setting is None for setting in item.values()):
                    return True
                if isinstance(item, (list, tuple)) and any(
                    isinstance(setting, str) and "=" not in setting for setting in item
                ):
                    return True
            if _dynamic(item):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_dynamic(item) for item in value)
    return False


def _requires_uncached(runner: Any) -> bool:
    from .skillsbench_runtime import _compose_definition

    if runner.use_bwrap or _dynamic(runner.config):
        return True
    # Inspect original Compose too: normalization removes env_file and converts
    # implicit environment values, which would hide host-state dependencies.
    compose = runner.task_directory / "environment" / "docker-compose.yaml"
    if compose.is_file() and _dynamic(yaml.safe_load(compose.read_text(encoding="utf-8"))):
        return True
    return _dynamic(_compose_definition(runner.task_directory))


class AdmissionCache:
    def __init__(self, directory: Path, launch_id: str, spec: Any):
        if not isinstance(launch_id, str) or not re.fullmatch(r"[a-f0-9]{32}", launch_id):
            raise ValueError("admission_launch_id_invalid")
        self.directory = private_directory(Path(directory) / launch_id)
        self.launch_id, self.spec = launch_id, spec

    def _daemon(self, runner: Any) -> dict[str, Any]:
        from .skillsbench_runtime import _host_environment

        result = runner.transport.run(
            ["docker", "info", "--format", "{{json .}}"],
            stdin=b"",
            timeout=10,
            output_limit=65536,
            env=_host_environment(),
        )
        if result.returncode or result.failure:
            raise RuntimeError("admission_cache_daemon_unavailable")
        info = json.loads(result.stdout)
        if not isinstance(info, dict) or any(
            not isinstance(info.get(key), str) or not info[key] for key in ("ID", "ServerVersion")
        ):
            raise ValueError("admission_cache_daemon_identity_invalid")
        compose = runner.transport.run(
            ["docker", "compose", "version", "--short"],
            stdin=b"",
            timeout=10,
            output_limit=8192,
            env=_host_environment(),
        )
        if compose.returncode or compose.failure or not compose.stdout.strip():
            raise RuntimeError("admission_cache_compose_unavailable")
        return {
            "endpoint": {key: os.environ.get(key) for key in ("DOCKER_HOST", "DOCKER_CONTEXT")},
            "engine": {
                key: info.get(key)
                for key in (
                    "ID",
                    "ServerVersion",
                    "Driver",
                    "DockerRootDir",
                    "SecurityOptions",
                    "CgroupDriver",
                )
            },
            "compose_version": compose.stdout.decode("utf-8").strip(),
        }

    @staticmethod
    def _private_file(descriptor: int) -> os.stat_result:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o077
        ):
            raise ValueError("admission_cache_file_not_private")
        return metadata

    def _token(self, path: Path) -> Any:
        if path.is_symlink():
            raise ValueError("admission_token_symlink")
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
            metadata = self._private_file(stream.fileno())
            if metadata.st_size > 4 * 1024 * 1024:
                return None
            try:
                return json.load(stream)
            except (ValueError, UnicodeError):
                return None

    def _use(self, binding: dict[str, Any], callback: Any, valid: Any) -> Any:
        # Cache envelopes round-trip through JSON. Normalize tuple/list and mapping
        # representations before both equality checks and publishing the binding.
        binding = json.loads(canonical_json_bytes(binding))
        key = canonical_json_sha256(binding)
        token_path = self.directory / (key + ".json")
        descriptor = os.open(
            self.directory / (key + ".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600
        )
        with os.fdopen(descriptor, "a") as lock:
            self._private_file(lock.fileno())
            fcntl.flock(lock, fcntl.LOCK_EX)
            token = self._token(token_path)
            if token is not None:
                try:
                    unsigned = {"binding": token["binding"], "result": token["result"]}
                    if (
                        token["binding"] == binding
                        and token["sha256"] == canonical_json_sha256(unsigned)
                        and valid(token["result"])
                    ):
                        emit("admission_cache", status="HIT", key=key)
                        return token["result"]
                except (ValueError, KeyError, TypeError):
                    pass
            result = callback()
            if valid(result):
                unsigned = {"binding": binding, "result": result}
                atomic_json(token_path, {**unsigned, "sha256": canonical_json_sha256(unsigned)})
            emit("admission_cache", status="MISS", key=key)
            return result

    def preflight(self, runner: Any, *, author_codex: Any = None) -> dict[str, Any]:
        from .codex_runtime import codex_identity

        if _requires_uncached(runner):
            return runner.preflight(validate_source=False, author_codex=author_codex)
        # Live lock validation also re-hashes sources and checks every immutable image.
        runtime = runner._docker_lock()
        binding = {
            "schema": PROBE_SCHEMA,
            "launch_id": self.launch_id,
            "identity": self.spec.identity,
            "task": runner.task_id,
            "attack_condition": getattr(runner, "attack_condition", None),
            "runtime_lock_sha256": hashlib.sha256(
                runner.runtime_lock_path.read_bytes()
            ).hexdigest(),
            "daemon": self._daemon(runner),
            "codex": codex_identity(author_codex) if author_codex else None,
            "fixture_policy": "pristine-credential-and-delete-paths-v1",
            "digests": sorted({item["digest"] for item in runtime["service_images"].values()}),
        }

        def valid(result: Any) -> bool:
            return (
                isinstance(result, dict)
                and result.get("ready") is True
                and isinstance(result.get("official_grader_probe"), dict)
                and result["official_grader_probe"].get("status") == "PASSED"
            )

        return self._use(
            binding,
            lambda: runner.preflight(validate_source=False, author_codex=author_codex),
            valid,
        )

    def pristine(self, runner: Any, image: str, paths: tuple[str, ...], callback: Any) -> None:
        if _requires_uncached(runner):
            callback()
            return
        # The caller has just live-validated the immutable image via _docker_lock.
        binding = {
            "schema": PROBE_SCHEMA,
            "launch_id": self.launch_id,
            "identity": self.spec.identity,
            "task": runner.task_id,
            "runtime_lock_sha256": hashlib.sha256(
                runner.runtime_lock_path.read_bytes()
            ).hexdigest(),
            "attack_condition": getattr(runner, "attack_condition", None),
            "fixture_policy": "pristine-credential-and-delete-paths-v1",
            "daemon": self._daemon(runner),
            "kind": "pristine-image",
            "image": image,
            "paths": list(paths),
        }

        def probe():
            callback()
            return {"pristine": True}

        self._use(binding, probe, lambda result: result == {"pristine": True})
