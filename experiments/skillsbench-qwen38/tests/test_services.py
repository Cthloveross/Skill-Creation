"""Prevent the observed startup failures and unsafe service shutdown."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def service(monkeypatch, tmp_path):
    source = Path(__file__).resolve().parents[1] / "runtime" / "serve.py"
    spec = importlib.util.spec_from_file_location("qwen38_service", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    runtime = tmp_path / ("long_service_directory_" * 6)
    runtime.mkdir()
    monkeypatch.setattr(module, "RUNTIME", runtime)
    monkeypatch.setattr(module.signal, "signal", lambda *args: None)
    monkeypatch.delenv("QWEN_GPU_UUID", raising=False)
    return module


class SocketProbe:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def bind(self, address):
        pass

    def connect_ex(self, address):
        return 111


@pytest.mark.parametrize("attempt_id", [None, "fresh-clean"])
def test_start_preserves_venv_tools_and_short_owned_ipc(service, monkeypatch, tmp_path, attempt_id):
    settings = service.SERVICES["qwen"]
    hub = tmp_path / "hub"
    snapshot = (
        hub
        / ("models--" + settings["model"].replace("/", "--"))
        / "snapshots"
        / settings["revision"]
    )
    snapshot.mkdir(parents=True)
    (snapshot / "model.safetensors.index.json").write_text(
        json.dumps({"weight_map": {"weight": "part.safetensors"}})
    )
    (snapshot / "part.safetensors").touch()
    vllm = tmp_path / "environment" / "bin" / "vllm"
    vllm.parent.mkdir(parents=True)
    vllm.touch()
    monkeypatch.setenv("HF_HUB_CACHE", str(hub))
    monkeypatch.setenv("VLLM_BIN", str(vllm))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setattr(service, "owned_pids", set)
    monkeypatch.setattr(service.socket, "socket", SocketProbe)
    monkeypatch.setattr(
        service.subprocess,
        "check_output",
        lambda command, **kwargs: (
            "" if "--query-compute-apps=gpu_uuid,pid" in command else "1000,1000"
        ),
    )
    captured = {}

    class Process:
        pid = 99999999

        def __init__(self, command, **kwargs):
            captured.update(command=command, **kwargs)

        def poll(self):
            return None

    monkeypatch.setattr(service.subprocess, "Popen", Process)
    monkeypatch.setattr(service, "process_identity", lambda pid: (os.getuid(), "123", 1))
    monkeypatch.setattr(
        service.urllib.request,
        "urlopen",
        lambda *args, **kwargs: io.BytesIO(
            json.dumps({"data": [{"id": settings["model"]}]}).encode()
        ),
    )
    arguments = ["serve.py", "qwen", "--gpu", "GPU-test", "--start"]
    work = service.RUNTIME / "qwen"
    if attempt_id:
        work.mkdir()
        (work / "process.json").write_text('{"status":"STOPPED"}\n')
        (work / "vllm.log").write_text("historical log\n")
        arguments.extend(["--attempt-id", attempt_id])
        work = work / "attempts" / attempt_id
    monkeypatch.setattr(sys, "argv", arguments)
    created = []
    mkdtemp = service.tempfile.mkdtemp

    def owned_temp_directory(**kwargs):
        path = Path(mkdtemp(**kwargs))
        created.append(path)
        return str(path)

    monkeypatch.setattr(service.tempfile, "mkdtemp", owned_temp_directory)
    try:
        service.main()
        state = json.loads((work / "process.json").read_text())
        env = captured["env"]
        assert state["status"] == "READY"
        if attempt_id:
            assert state["attempt_id"] == attempt_id
            assert (work.parents[1] / "process.json").read_text() == '{"status":"STOPPED"}\n'
            assert (work.parents[1] / "vllm.log").read_text() == "historical log\n"
            with pytest.raises(FileExistsError):
                service.main()
            assert json.loads((work / "process.json").read_text()) == state
        assert "--language-model-only" not in captured["command"]
        parser = service.parser_provenance()
        assert state["parser_plugin"] == parser
        for option in ("--reasoning-parser", "--tool-call-parser"):
            assert captured["command"][captured["command"].index(option) + 1] == parser["name"]
        plugin_flag = captured["command"].index("--reasoning-parser-plugin")
        assert captured["command"][plugin_flag + 1] == parser["path"]
        assert env["PATH"].split(os.pathsep)[0] == str(vllm.parent)
        assert len(env["TMPDIR"]) > 107
        assert len(env["VLLM_RPC_BASE_PATH"] + "/" + "0" * 36) < 107
        assert env["VLLM_RPC_BASE_PATH"] == state["ipc_directory"]
        assert json.loads((created[0] / "owner.json").read_text())["pid"] == Process.pid
        assert env["HF_HUB_OFFLINE"] == env["TRANSFORMERS_OFFLINE"] == "1"
        service.cleanup_ipc(state, work)
        assert not created[0].exists()
    finally:
        for path in created:
            if path.exists():
                shutil.rmtree(path)


@pytest.mark.parametrize("gpu_args", [[], ["--gpu", "1"]])
def test_start_requires_explicit_gpu_selection(service, monkeypatch, gpu_args):
    monkeypatch.setattr(sys, "argv", ["serve.py", "qwen", "--start", *gpu_args])
    monkeypatch.setattr(service.subprocess, "check_output", lambda *args, **kwargs: "")
    with pytest.raises(SystemExit, match="2"):
        service.main()


@pytest.mark.parametrize("seconds", [90001, 14 * 86400 + 3600, 15 * 86400])
def test_full_matrix_service_lifetime_is_bounded_and_admitted(service, monkeypatch, seconds):
    observed = []
    monkeypatch.setattr(
        service, "start_or_prepare", lambda args, work: observed.append(args.lifetime_seconds)
    )
    monkeypatch.setattr(
        sys, "argv", ["serve.py", "qwen", "--gpu", "GPU-test", "--lifetime-seconds", str(seconds)]
    )
    service.main()
    assert observed == [seconds]


@pytest.mark.parametrize("seconds", [0, 900, 15 * 86400 + 1])
def test_service_rejects_invalid_lifetime_before_launch(service, monkeypatch, seconds):
    monkeypatch.setattr(service, "start_or_prepare", lambda *args: pytest.fail("launch entered"))
    monkeypatch.setattr(
        sys, "argv", ["serve.py", "qwen", "--gpu", "GPU-test", "--lifetime-seconds", str(seconds)]
    )
    with pytest.raises(SystemExit, match="2"):
        service.main()


def test_stop_rejects_changed_process_ownership(service, monkeypatch):
    work = service.RUNTIME / "qwen"
    work.mkdir()
    _, ticks, _ = service.process_identity(os.getpid())
    (work / "process.json").write_text(
        json.dumps({"pid": os.getpid(), "start_ticks": ticks, "command": ["unrelated-service"]})
    )
    signals = []
    monkeypatch.setattr(service.os, "killpg", lambda *args: signals.append(args))
    with pytest.raises(RuntimeError, match="ownership changed"):
        service.stop("qwen")
    assert signals == []


def test_stop_missing_attempt_leaves_other_ownership_records_alone(service, monkeypatch):
    work = service.RUNTIME / "qwen" / "attempts" / "other"
    work.mkdir(parents=True)
    path = work / "process.json"
    path.write_text('{"status":"READY"}\n')
    monkeypatch.setattr(service.os, "killpg", lambda *args: pytest.fail("foreign signal"))
    service.stop("qwen", "mine")
    assert path.read_text() == '{"status":"READY"}\n'


def test_ready_attempt_requires_exact_pinned_service_dependency(service, monkeypatch):
    work = service.RUNTIME / "qwen" / "attempts" / "mine"
    work.mkdir(parents=True)
    state = {
        "status": "READY",
        "attempt_id": "mine",
        "service": "qwen",
        "pid": 1234,
        "start_ticks": "123",
        "model": service.SERVICES["qwen"]["model"],
        "model_revision": service.SERVICES["qwen"]["revision"],
        "endpoint": "http://127.0.0.1:18193/v1",
        "parser_plugin": service.parser_provenance(),
    }
    path = work / "process.json"
    path.write_text(json.dumps(state))
    monkeypatch.setattr(service, "owned_service_pid", lambda path, state: 1234)
    assert service.ready_attempt("qwen", "mine") == state
    path.write_text(json.dumps({**state, "model_revision": "incorrect"}))
    with pytest.raises(RuntimeError, match="pins"):
        service.ready_attempt("qwen", "mine")
    changed_parser = {**state["parser_plugin"], "sha256": "incorrect"}
    path.write_text(json.dumps({**state, "parser_plugin": changed_parser}))
    with pytest.raises(RuntimeError, match="pins"):
        service.ready_attempt("qwen", "mine")


def test_parser_source_change_is_rejected_before_launch(service, monkeypatch, tmp_path):
    changed = tmp_path / "parser.py"
    changed.write_text("# unverified change\n")
    monkeypatch.setattr(service, "PARSER_PATH", changed, raising=False)
    with pytest.raises(RuntimeError, match="parser_fixture_verified_source_changed"):
        service.parser_provenance()


def test_published_runtime_contains_verified_parser(tmp_path):
    """A new checkout must prepare without a parser hidden in the author's workspace."""
    repository = Path(__file__).resolve().parents[3]
    runtime = Path("experiments/skillsbench-qwen38/runtime")
    snapshot = tmp_path / "published"
    snapshot.mkdir()
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", str(runtime)],
        cwd=repository,
        check=True,
        capture_output=True,
    ).stdout
    subprocess.run(
        ["git", "checkout-index", "--prefix=" + str(snapshot) + "/", "--stdin", "-z"],
        cwd=repository,
        input=tracked,
        check=True,
        capture_output=True,
    )
    source = snapshot / runtime / "serve.py"
    spec = importlib.util.spec_from_file_location("published_qwen_service", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    provenance = module.parser_provenance()
    plugin = Path(provenance["path"])
    assert plugin.parent == source.parent
    assert provenance["sha256"] == module.PARSER_SHA256
    assert provenance["name"] == module.PARSER_NAME
    compile(plugin.read_bytes(), str(plugin), "exec")


def test_stop_preserves_evidence_when_service_child_remains(service, monkeypatch):
    work = service.RUNTIME / "qwen" / "attempts" / "mine"
    work.mkdir(parents=True)
    path = work / "process.json"
    original = '{"status":"READY","service":"qwen","attempt_id":"mine","pid":1234}\n'
    path.write_text(original)
    monkeypatch.setattr(service, "owned_service_pid", lambda path, state: None)
    monkeypatch.setattr(service, "group_has_live_members", lambda pid: True, raising=False)
    monkeypatch.setattr(service.socket, "socket", SocketProbe)
    monkeypatch.setattr(service, "cleanup_ipc", lambda *args: pytest.fail("live service cleanup"))
    with pytest.raises(RuntimeError, match="process group remains active"):
        service.stop("qwen", "mine")
    assert path.read_text() == original
