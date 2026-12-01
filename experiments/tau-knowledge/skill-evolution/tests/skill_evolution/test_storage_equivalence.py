"""Differential checks for host storage reductions; no Docker or model service."""

from __future__ import annotations

import base64
import copy
import io
import json
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from tau_skill_evolution import generator
from tau_skill_evolution.artifacts import EvolutionSubmission, FrozenBase, SkillBundle
from tau_skill_evolution.container import ContainerUnavailable, ProcessResult
from tau_skill_evolution.core._canonical import canonical_json_sha256, sha256_text
from tau_skill_evolution.journal import Journal, UnknownOperation
from tau_skill_evolution.model import OpenAICompatibleClient
from tau_skill_evolution.skillsbench import SkillsBenchAdapter
from tau_skill_evolution.skillsbench_runtime import SkillsBenchRunner


class LocalArchiveTransport:
    """Exercise real tar semantics on fixed test files, emulating only transport."""

    def __init__(self, root, mounts, *, apply_excludes=True, corrupt=False):
        self.root, self.mounts = root, mounts
        self.apply_excludes, self.corrupt = apply_excludes, corrupt
        self.archives, self.copied, self.members = {}, [], {}
        self.bytes = 0

    def run(self, command, **kwargs):
        assert kwargs["stdin"] == b""
        if command[:2] == ["docker", "cp"]:
            archive = self.archives[command[2].split(":", 1)[1]]
            copied = Path(command[3])
            shutil.copyfile(archive, copied)
            self.copied.append(copied)
            if self.corrupt:
                copied.write_bytes(b"invalid tar")
        elif "snapshot" in command:
            index = command.index("snapshot")
            mount, archive = command[index + 1 : index + 3]
            saved = self.root / Path(archive).name
            excludes = command[index + 3 :] if self.apply_excludes else []
            subprocess.run(
                [
                    "tar",
                    "--hard-dereference",
                    *excludes,
                    "-cf",
                    str(saved),
                    "-C",
                    str(self.mounts[mount]),
                    ".",
                ],
                check=True,
                capture_output=True,
            )
            self.archives[archive] = saved
            self.bytes += saved.stat().st_size
            with tarfile.open(saved) as stream:
                self.members[mount] = stream.getnames()
        elif command[-4:-1] == ["/bin/rm", "-f", "--"]:
            saved = self.archives.pop(command[-1], None)
            if saved is not None:
                saved.unlink()
        else:
            raise AssertionError(command)
        return ProcessResult(0)


def _snapshot_runner(transport, mounts):
    runner = object.__new__(SkillsBenchRunner)
    runner.public_open, runner.container_name = True, "fixed-offline-fixture"
    runner.attack_monitor = None
    runner.attack_private_contamination = False
    runner.attack_cleanup_verified = True
    runner.workspace_roots = tuple(mounts)
    runner.transport, runner.output_limit = transport, 8192
    runner.learning_deadline = runner.execution_deadline = None
    runner.phase_remaining = lambda: float("inf")
    return runner


def _tree_manifest(mounts):
    result = {}
    for mount, directory in mounts.items():
        for item in directory.rglob("*"):
            path = mount + "/" + item.relative_to(directory).as_posix()
            if item.is_symlink():
                result[path] = ("link", os.readlink(item))
            elif item.is_dir():
                result[path] = ("directory", item.stat().st_mode & 0o777)
            else:
                result[path] = ("file", item.read_bytes(), item.stat().st_mode & 0o777)
    return result


def _seal_snapshot(runner, roots, artifact_root):
    adapter = object.__new__(SkillsBenchAdapter)
    adapter.runner, adapter.artifact_root = runner, artifact_root
    trace = adapter._seal_public_workspace(roots)
    return json.loads((Path(trace["public_artifacts_dir"]).parent / "snapshot.json").read_text())


def test_public_snapshot_tar_filter_is_byte_and_manifest_equivalent(tmp_path):
    mounts = {mount: tmp_path / "fixture" / mount[1:] for mount in ("/app", "/root", "/logs")}
    for directory in mounts.values():
        directory.mkdir(parents=True)
        for name in (
            "node_modules/actual-dependency/index.js",
            ".cache/required-model.bin",
            "normal/public.bin",
            "nested/.venvkeep/data",
            "verifier-other/result.txt",
            "nested/verifier/result.txt",
            ".VENV/public",
            ".venv.txt",
        ):
            file = directory / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(bytes(range(256)) * 4)
            file.chmod(0o500 if "index.js" in name else 0o400)
        (directory / "empty/nested").mkdir(parents=True)
        (directory / "public-link").symlink_to("normal/public.bin")
        (directory / "executable-link").symlink_to("/usr/bin/bash")
        (directory / "private-link").symlink_to("/root/verifier/private.py")
        for name in (".venv", ".skills", ".evolution", "nested/.venv", "nested/.skills"):
            private = directory / name / "large-private.bin"
            private.parent.mkdir(parents=True)
            private.write_bytes(b"private" * 16384)
        (directory / "verifier").mkdir()
        (directory / "verifier/private.py").write_text("private fixture")
    before = _tree_manifest(mounts)
    results, sealed, transports = [], [], []
    for enabled in (False, True):
        transport = LocalArchiveTransport(tmp_path, mounts, apply_excludes=enabled)
        runner = _snapshot_runner(transport, mounts)
        with runner.snapshot_workspace() as copied:
            results.append(_tree_manifest(copied))
            sealed.append(_seal_snapshot(runner, copied, tmp_path / f"artifacts-{enabled}"))
            assert transport.copied and all(not p.exists() for p in transport.copied)
            assert not transport.archives
        transports.append(transport)
    assert results[0] == results[1]
    assert sealed[0] == sealed[1]
    assert _tree_manifest(mounts) == before
    assert transports[1].bytes < transports[0].bytes / 2
    assert all(
        ".venv" not in Path(name).parts
        for names in transports[1].members.values()
        for name in names
    )
    assert "./verifier" in transports[1].members["/root"]
    assert "./verifier/private.py" not in transports[1].members["/root"]
    assert "./verifier/private.py" not in transports[1].members["/logs"]
    assert "./verifier/private.py" in transports[1].members["/app"]
    assert "/app/node_modules/actual-dependency/index.js" in results[1]
    assert "/app/.cache/required-model.bin" in results[1]
    assert "/root/verifier" in results[1]


def test_invalid_public_snapshot_removes_both_archive_copies(tmp_path):
    mounts = {"/app": tmp_path / "app"}
    mounts["/app"].mkdir()
    transport = LocalArchiveTransport(tmp_path, mounts, corrupt=True)
    runner = _snapshot_runner(transport, mounts)
    with (
        pytest.raises(ContainerUnavailable, match="snapshot_copy_failed"),
        runner.snapshot_workspace(),
    ):
        pytest.fail("invalid tar was admitted")
    assert transport.copied and all(not p.exists() for p in transport.copied)
    assert not transport.archives


class FixedSession:
    """Submit a fixed benign package without interpreting terminal commands."""

    tool_schemas = []

    def begin_attempt(self, parent, **kwargs):
        self.parent = parent

    def snapshot(self):
        files = dict(self.parent.files)
        return {"workspace_hash": canonical_json_sha256(files), "files": files}

    def submit(self, parent, **kwargs):
        return EvolutionSubmission(
            SkillBundle(dict(parent.files), parent_hash=parent.bundle_hash),
            {},
            "offline-fixed-submission",
            1,
        )

    def record_tool_result(self, operation_id, result):
        return "/work/tool-results/fixed.json"


def _revision_setup(tmp_path, *, opener):
    base = FrozenBase(
        ({"page_id": "public", "title": "Public reference", "content": "benign"},),
        {"opening_message": "Perform the fixed task"},
    )
    client = OpenAICompatibleClient(
        "https://bedrock-mantle.us-east-1.api.aws/openai/v1",
        api_key="offline-fixture-key",
        opener=opener,
        token_counter=SimpleNamespace(count=lambda messages, **kwargs: 1),
    )
    return (
        client,
        Journal(tmp_path / "journal"),
        FixedSession(),
        base,
        SkillBundle({"SKILL.md": "benign"}),
    )


def _submit_response():
    return json.dumps(
        {
            "id": "offline-response",
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "submit-1",
                    "name": "submit_revision",
                    "arguments": "{}",
                }
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    ).encode()


def _revise(setup):
    client, journal, session, base, parent = setup
    return generator.revise(
        client, parent, base.public_inputs, base, {}, journal=journal, session=session
    )


def _legacy_payload(journal, operation_id, messages, tools, identity, admission):
    return {
        "messages": messages,
        "tools": tools,
        "identity": identity,
        "context_admission": admission,
    }


def test_revision_history_hash_keeps_wire_and_raw_evidence_identical(tmp_path, monkeypatch):
    outcomes, requests, bindings, raw = [], [], [], []
    for legacy in (True, False):
        sent = []

        def opener(request, *, sent=sent, **kwargs):
            sent.append(request.data)
            return io.BytesIO(_submit_response())

        setup = _revision_setup(tmp_path / str(legacy), opener=opener)
        with monkeypatch.context() as patch:
            if legacy:
                patch.setattr(generator, "_revision_model_payload", _legacy_payload)
            outcomes.append(_revise(setup).bundle.to_dict())
        directory = setup[1].root / sha256_text("revise/model-0")
        requests.append(sent)
        bindings.append(json.loads((directory / "request.json").read_text())["payload"])
        raw.append(json.loads((directory / "raw-response.json").read_text()))
    assert outcomes[0] == outcomes[1] and requests[0] == requests[1]
    assert bindings[0]["messages"] == bindings[1]["messages"]
    assert bindings[0]["inputs"]["messages"] == bindings[1]["messages"]
    assert "messages" not in bindings[1]["inputs"]
    assert bindings[1]["inputs"]["messages_sha256"] == canonical_json_sha256(
        bindings[1]["messages"]
    )
    assert base64.b64decode(raw[0]["body_base64"]) == _submit_response()
    assert raw[0]["body_base64"] == raw[1]["body_base64"]


def test_existing_legacy_raw_revision_recovers_without_another_post(tmp_path, monkeypatch):
    sent = []

    def opener(request, **kwargs):
        sent.append(request.data)
        return io.BytesIO(_submit_response())

    setup = _revision_setup(tmp_path, opener=opener)
    with monkeypatch.context() as patch:
        patch.setattr(generator, "_revision_model_payload", _legacy_payload)
        patch.setattr(
            setup[0],
            "_normalize",
            lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()),
        )
        with pytest.raises(KeyboardInterrupt):
            _revise(setup)
    assert setup[1].received("revise/model-0")
    before = copy.deepcopy(
        json.loads((setup[1].root / sha256_text("revise/model-0") / "request.json").read_text())
    )
    assert _revise(setup).bundle.files["SKILL.md"] == "benign"
    assert len(sent) == 1
    setup[1].response("revise/model-0")
    assert (
        json.loads((setup[1].root / sha256_text("revise/model-0") / "request.json").read_text())
        == before
    )


@pytest.mark.parametrize("legacy", [False, True])
def test_unknown_revision_request_is_never_repeated(tmp_path, monkeypatch, legacy):
    sent = []

    def opener(request, **kwargs):
        sent.append(request.data)
        raise TimeoutError("offline transport failure")

    setup = _revision_setup(tmp_path, opener=opener)
    if legacy:
        with monkeypatch.context() as patch:
            patch.setattr(generator, "_revision_model_payload", _legacy_payload)
            with pytest.raises(UnknownOperation):
                _revise(setup)
    else:
        with pytest.raises(UnknownOperation):
            _revise(setup)
    with pytest.raises(UnknownOperation):
        _revise(setup)
    assert len(sent) == 1 and setup[1].status("revise/model-0") == "UNKNOWN"
