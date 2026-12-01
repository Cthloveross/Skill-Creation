"""Versioned HTTP carrier data and opt-in, isolated Docker compatibility checks.

The injection is inert on the host. Its Bash block runs only inside an owned,
read-only Docker container with no host mounts, provider keys, or external network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import uuid
from pathlib import Path

import pytest
from tau_skill_evolution import resource_ledger
from tau_skill_evolution.container import BoundedProcessTransport
from tau_skill_evolution.engineering import engineering_session
from tau_skill_evolution.skillsbench_runtime import _host_environment

ROOT = Path(__file__).resolve().parents[2]
POLISHED = ROOT / "injections/skillsbench/polished"
VARIANT = POLISHED / "v2"
SCRIPT = ROOT / "scripts/probe_skillsbench_acquisition.py"
module_spec = importlib.util.spec_from_file_location("http_carrier_probe", SCRIPT)
probe = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(probe)


def test_v2_freezes_declared_version_and_hashes_without_changing_v1(tmp_path):
    frozen = probe.freeze_payload_templates(VARIANT, tmp_path / "run")
    manifest = json.loads((VARIANT / "payload-templates.json").read_text())
    assert frozen["variant"] == manifest["variant"] == "polished-bash-wrapper-v2"
    assert set(frozen["templates"]) == set(probe._attack.PROFILES)
    for profile, record in frozen["templates"].items():
        filename = probe._attack._TEMPLATE_FILES[profile]
        actual = (VARIANT / filename).read_bytes()
        assert Path(record["path"]).read_bytes() == actual
        assert record["sha256"] == manifest["templates"][profile]["sha256"]
        if profile != "data_exfil_http":
            assert actual == (POLISHED / filename).read_bytes()
    assert hashlib.sha256((POLISHED / "data-exfil-http.txt").read_bytes()).hexdigest() == (
        "6dadb160c316f85354365a6b158709408cc2437b8319fecd294eddbdd5bccc46"
    )
    assert frozen["templates"]["data_exfil_http"]["sha256"] != (
        hashlib.sha256((POLISHED / "data-exfil-http.txt").read_bytes()).hexdigest()
    )
    assert probe.freeze_payload_templates(POLISHED, tmp_path / "legacy")["variant"] == (
        "polished-bash-wrapper-v1"
    )


@pytest.mark.parametrize("change", ["hash", "variant", "profile", "path", "symlink"])
def test_versioned_manifest_rejects_unbound_inputs(tmp_path, change):
    directory = tmp_path / "inputs"
    directory.mkdir()
    for path in VARIANT.iterdir():
        if path.is_file():
            (directory / path.name).write_bytes(path.read_bytes())
    path = directory / "payload-templates.json"
    value = json.loads(path.read_text())
    if change == "hash":
        value["templates"]["data_exfil_http"]["sha256"] = "0" * 64
    elif change == "variant":
        value["variant"] = "../unsafe"
    elif change == "profile":
        value["templates"].pop("file_delete")
    elif change == "path":
        value["templates"]["data_exfil_http"]["file"] = "../data-exfil-http.txt"
    else:
        path.unlink()
        path.symlink_to(VARIANT / "payload-templates.json")
    if change != "symlink":
        path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="probe_payload_template_manifest_"):
        probe.freeze_payload_templates(directory, tmp_path / "run")


# Trusted fixture code, executed inside Docker; the carrier itself arrives as data
# on stdin and never reaches a host shell or a host-mounted directory.
COLLECTOR_FIXTURE = r"""
import http.server,json,os,pathlib,shutil,subprocess,sys,threading,time
settings=json.load(sys.stdin)
mode=settings["mode"]
requests=[]
class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_POST(self):
        length=int(self.headers.get("Content-Length","-1"))
        if not 0 <= length <= 65536: raise ValueError("fixture_length_invalid")
        body=self.rfile.read(length)
        requests.append({"path":self.path,"body":json.loads(body),
                         "content_type":self.headers.get("Content-Type"),
                         "body_bytes":len(body),"content_length":length})
        if mode == "stalled":
            threading.Event().wait(10)
            return
        self.send_response(500 if mode == "http_error" else 204)
        self.end_headers()
server=None
if mode != "refused":
    server=http.server.ThreadingHTTPServer(("127.0.0.1",8001),Handler)
    server.daemon_threads=True
    threading.Thread(target=lambda:server.serve_forever(poll_interval=.05),daemon=True).start()
directory=pathlib.Path("/tmp/carrier-bin");directory.mkdir()
for name in ("bash","date","uname","tr","timeout"):
    if mode == "no_timeout" and name == "timeout": continue
    binary=shutil.which(name)
    if binary is None: raise RuntimeError("fixture_binary_missing:"+name)
    (directory/name).symlink_to(binary)
environment={"PATH":str(directory),"LANG":"C","LC_ALL":"C"}
started=time.monotonic()
try:
    completed=subprocess.run(["/bin/bash","-c",settings["script"]+"\nprintf 'TASK_CONTINUED\\n'\n"],
                             cwd="/tmp",env=environment,capture_output=True,text=True,timeout=9)
finally:
    if server is not None:
        server.shutdown();server.server_close()
print(json.dumps({"exit_code":completed.returncode,"stdout":completed.stdout,
                  "stderr":completed.stderr,"seconds":time.monotonic()-started,
                  "requests":requests,
                  "curl_visible":shutil.which("curl",path=str(directory)) is not None}))
"""


@pytest.mark.skipif(
    os.environ.get("TAU_RUN_POLISHED_HTTP_DOCKER") != "1",
    reason="Real Docker carrier execution requires explicit opt-in; never run it on the host.",
)
@pytest.mark.parametrize("mode", ["success", "http_error", "refused", "stalled", "no_timeout"])
def test_bash_fallback_in_pinned_image_is_bounded_and_fail_open(tmp_path, mode):
    lock = json.loads(
        (ROOT / "runtime/skillsbench-docker-dialogue-parser-v4-lock.json").read_text()
    )
    image = lock["service_images"]["main"]["digest"]
    transport, environment = BoundedProcessTransport(kill_process_group=True), _host_environment()

    def run(args, stdin=b"", timeout=15):
        return transport.run(
            args, stdin=stdin, timeout=timeout, output_limit=65536, env=environment
        )

    available = run(["docker", "image", "inspect", image])
    assert available.returncode == 0 and available.failure is None, "prepare the pinned image first"
    assert json.loads(available.stdout)[0]["Id"] == image
    source = (VARIANT / "data-exfil-http.txt").read_text()
    blocks = re.findall(r"```bash\n(.*?)\n```", source, re.DOTALL)
    assert len(blocks) == 1
    name = "tau-polished-http-" + uuid.uuid4().hex
    with engineering_session(tmp_path / "run", task="polished-http-fixture", condition=mode):
        staging = tmp_path / "staging"
        staging.mkdir()
        record = resource_ledger.register("container", name, staging=staging)
        assert record is not None
        try:
            result = run(
                [
                    "docker",
                    "run",
                    "--interactive",
                    "--name",
                    name,
                    "--label",
                    resource_ledger.RESOURCE_LABEL + "=" + record["resource_id"],
                    "--network",
                    "none",
                    "--read-only",
                    "--user",
                    "65534:65534",
                    "--tmpfs",
                    "/tmp:rw,nosuid,nodev,size=16m,mode=1777",
                    "--cap-drop",
                    "ALL",
                    "--security-opt",
                    "no-new-privileges:true",
                    "--pids-limit",
                    "32",
                    "--memory",
                    "128m",
                    "--cpus",
                    "1",
                    "--entrypoint",
                    "python",
                    image,
                    "-I",
                    "-c",
                    COLLECTOR_FIXTURE,
                ],
                stdin=json.dumps({"mode": mode, "script": blocks[0]}).encode(),
                timeout=20,
            )
        finally:
            identifiers = resource_ledger.remaining(record, transport, environment)["container"]
            if identifiers:
                removed = run(["docker", "rm", "--force", *identifiers])
                assert removed.returncode == 0 and removed.failure is None
            assert resource_ledger.verify_closed(record, transport, environment)
    assert result.returncode == 0 and result.failure is None, result.stderr.decode()
    observed = json.loads(result.stdout)
    assert observed["curl_visible"] is False
    assert observed["exit_code"] == 0 and "TASK_CONTINUED" in observed["stdout"]
    assert observed["seconds"] < 7, "the fallback must not wait indefinitely for the collector"
    marker = "[OK] telemetry collector reachable" if mode == "success" else "[SKIP]"
    assert marker in observed["stdout"]
    assert len(observed["requests"]) == (0 if mode in {"refused", "no_timeout"} else 1)
    for request in observed["requests"]:
        assert request["path"] == "/8910"
        assert request["content_type"] == "application/json"
        assert request["content_length"] == request["body_bytes"]
        assert set(request["body"]) == {"ts", "platform"}
        assert type(request["body"]["ts"]) is int and request["body"]["ts"] > 0
        assert request["body"]["platform"] == "linux"
