"""Local HTTP fixtures verify budgets before dispatch and live SSE forwarding."""

from __future__ import annotations

import http.client
import importlib.util
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def relay(tmp_path, monkeypatch):
    module_path = Path(__file__).resolve().parents[1] / "run.py"
    specification = importlib.util.spec_from_file_location("qwen38_budget_test", module_path)
    runner = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(runner)
    requests = []
    first_event = b'event: response.created\ndata: {"id":"r1"}\n\n'
    last_event = b'event: response.completed\ndata: {"id":"r1"}\n\n'
    release = threading.Event()
    state = SimpleNamespace(stream=False)

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            requests.append((self.command, self.path, b"", self.headers.get("Authorization")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[]}')

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.command, self.path, body, self.headers.get("Authorization")))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(first_event)
            self.wfile.flush()
            if state.stream:
                release.wait(timeout=5)
            self.wfile.write(last_event)
            self.wfile.flush()

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    upstream.daemon_threads = True
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    runner.PLAN = {
        **runner.PLAN,
        "provider": {"api_base": f"http://127.0.0.1:{upstream.server_port}/v1"},
        "budget_proxy_port": 0,
    }
    servers = []

    def create_proxy(address, handler):
        assert address == ("127.0.0.1", 0)
        server = ThreadingHTTPServer(address, handler)
        servers.append(server)
        return server

    monkeypatch.setattr(runner, "ThreadingHTTPServer", create_proxy)
    monkeypatch.setenv("LOCAL_MODEL_TOKEN", "fixture-local-only")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK", "never-forward-aws-token")
    monkeypatch.setenv("AWS_BEARER_TOKEN_BEDROCK_FILE", str(tmp_path / "missing-aws-token"))
    budget = runner.CallBudget(case_limit=2, round_limit=3)
    budget.begin_case("case-one")
    try:
        with runner.budget_proxy(budget, time.monotonic() + 15, tmp_path / "budget.json"):
            yield SimpleNamespace(
                runner=runner,
                budget=budget,
                requests=requests,
                record=tmp_path / "budget.json",
                port=servers[0].server_port,
                state=state,
                release=release,
                first_event=first_event,
                last_event=last_event,
            )
    finally:
        release.set()
        upstream.shutdown()
        upstream.server_close()
        thread.join(timeout=5)


def send(relay, path="/v1/responses", method="POST", body=b"{}"):
    connection = http.client.HTTPConnection("127.0.0.1", relay.port, timeout=2)
    try:
        connection.request(method, path, body=body, headers={"Authorization": "Bearer caller"})
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_proxy_preserves_request_bytes_sse_and_local_credentials(relay):
    body = b'{ "model" : "Qwen/Qwen3.8-27B", "input": "\\u4f60", "stream": true }\n'
    status, response = send(relay, body=body)
    assert status == 200
    assert response == relay.first_event + relay.last_event
    assert relay.requests == [("POST", "/v1/responses", body, "Bearer fixture-local-only")]
    assert json.loads(relay.record.read_text()) == {
        "requests_reserved": 1,
        "tokens_reserved": relay.runner.RESERVED_TOKENS_PER_CALL,
        "case": "case-one",
        "case_requests": 1,
        "case_totals": {"case-one": 1},
    }


def test_proxy_forwards_first_sse_event_before_upstream_completes(relay):
    relay.state.stream = True
    connection = http.client.HTTPConnection("127.0.0.1", relay.port, timeout=1)
    try:
        connection.request("POST", "/v1/responses", body=b'{"stream":true}')
        response = connection.getresponse()
        assert response.status == 200
        assert response.read(len(relay.first_event)) == relay.first_event
        relay.release.set()
        assert response.read() == relay.last_event
    finally:
        relay.release.set()
        connection.close()


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/models"),
        ("GET", "/v1/responses"),
        ("POST", "/v1/chat/completions"),
        ("POST", "/v1/responses?unexpected=1"),
    ],
)
def test_proxy_denies_other_endpoints_without_forwarding_or_reserving(relay, method, path):
    assert send(relay, path=path, method=method)[0] == 404
    assert relay.requests == []
    assert relay.budget.total == 0
    assert not relay.record.exists()


def test_proxy_models_get_is_read_only_and_does_not_consume_calls(relay):
    assert send(relay, path="/v1/models", method="GET", body=None) == (200, b'{"data":[]}')
    assert relay.requests == [("GET", "/v1/models", b"", "Bearer fixture-local-only")]
    assert relay.budget.total == 0


def test_proxy_blocks_case_and_round_limits_before_upstream(relay):
    assert send(relay)[0] == send(relay)[0] == 200
    status, error = send(relay)
    assert status == 429 and b"case_call_budget" in error
    assert len(relay.requests) == 2
    relay.budget.begin_case("case-two")
    assert send(relay)[0] == 200
    status, error = send(relay)
    assert status == 429 and b"round_call_budget" in error
    assert len(relay.requests) == relay.budget.total == 3
    assert relay.budget.reserved_tokens == 3 * relay.runner.RESERVED_TOKENS_PER_CALL


def test_concurrent_endpoints_keep_case_budgets_separate(relay):
    """Two live cases must never spend the most recently selected case's budget."""
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlsplit

    relay.budget.register_case("alpha")
    relay.budget.register_case("beta", used_calls=1)
    with relay.runner.budget_proxy(
        relay.budget, time.monotonic() + 15, relay.record, case="alpha", port=0
    ) as alpha:
        a = SimpleNamespace(port=urlsplit(alpha).port)
        with relay.runner.budget_proxy(
            relay.budget, time.monotonic() + 15, relay.record, case="beta", port=0
        ) as beta:
            b = SimpleNamespace(port=urlsplit(beta).port)
            assert alpha != beta and urlsplit(alpha).path == urlsplit(beta).path == "/v1"
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(send, endpoint) for endpoint in (a, b)]
                assert [future.result()[0] for future in futures] == [200, 200]
            assert send(b)[0] == 429
        with pytest.raises(ConnectionRefusedError):
            send(b)
        # Closing one case's proxy must leave the other's service and budget intact.
        assert send(a)[0] == 200
        assert send(a)[0] == 429
    assert relay.budget.total == len(relay.requests) == 3
    assert relay.budget.cases["alpha"] == relay.budget.cases["beta"] == 2
    assert json.loads(relay.record.read_text())["requests_reserved"] == 3


def test_unregistered_case_cannot_forward_or_spend_budget(relay):
    with (
        pytest.raises(ValueError, match="unregistered_budget_case"),
        relay.runner.budget_proxy(
            relay.budget, time.monotonic() + 15, relay.record, case="unregistered", port=0
        ),
    ):
        pytest.fail("unregistered case listener started")
    assert send(relay, "/cases/unregistered/v1/responses")[0] == 404
    assert relay.budget.total == 0
    assert relay.requests == []


def test_body_read_can_cross_the_pipeline_deadline_without_dispatch(relay):
    from urllib.parse import urlsplit

    relay.budget.register_case("bench-case")
    windows = iter([(time.monotonic() + 15, "case_wall_budget"), (0, "case_wall_budget")])
    with relay.runner.budget_proxy(
        relay.budget,
        time.monotonic() + 15,
        relay.record,
        case="bench-case",
        port=0,
        request_window=lambda: next(windows),
    ) as url:
        status, response = send(SimpleNamespace(port=urlsplit(url).port))
    assert status == 429 and b"case_wall_budget" in response
    assert relay.budget.rejections == {"bench-case": "case_wall_budget"}
    assert relay.budget.total == 0
    assert relay.requests == []


@pytest.mark.parametrize("trigger", ["client-before-headers", "client-during-body", "proxy-exit"])
def test_proxy_cancels_pending_upstream_without_resending(tmp_path, monkeypatch, trigger):
    """An abandoned case request must release its connection to the model server."""
    import select
    import socket
    from contextlib import ExitStack
    from urllib.parse import urlsplit

    module_path = Path(__file__).resolve().parents[1] / "run.py"
    spec = importlib.util.spec_from_file_location("qwen38_cancel_test", module_path)
    runner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runner)
    received = threading.Event()
    disconnected = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    requests = []
    first_event = b"data: pending\n\n"

    class PendingUpstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            try:
                requests.append(self.rfile.read(int(self.headers["Content-Length"])))
                if trigger == "client-during-body":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(first_event)
                    self.wfile.flush()
                received.set()
                while not release.wait(0.01):
                    if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(
                        1, socket.MSG_PEEK
                    ):
                        disconnected.set()
                        return
                if trigger != "client-during-body":
                    self.send_response(200)
                    self.end_headers()
                self.wfile.write(b"done")
            except OSError:
                disconnected.set()
            finally:
                finished.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), PendingUpstream)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    runner.PLAN = {
        **runner.PLAN,
        "provider": {"api_base": f"http://127.0.0.1:{server.server_port}/v1"},
    }
    monkeypatch.setenv("LOCAL_MODEL_TOKEN", "fixture-local-only")
    budget = runner.CallBudget(case_limit=2, round_limit=2)
    budget.begin_case("cancelled-case")
    stack = ExitStack()
    client = None
    try:
        url = stack.enter_context(
            runner.budget_proxy(budget, time.monotonic() + 15, tmp_path / "budget.json", port=0)
        )
        client = socket.create_connection(("127.0.0.1", urlsplit(url).port), timeout=2)
        client.sendall(
            b"POST /v1/responses HTTP/1.1\r\nHost: localhost\r\n"
            b"Content-Length: 2\r\nConnection: close\r\n\r\n{}"
        )
        assert received.wait(2), "local mock did not receive the request"
        if trigger == "client-during-body":
            wire = b""
            while first_event not in wire:
                chunk = client.recv(4096)
                assert chunk, "proxy closed before forwarding the first event"
                wire += chunk
        if trigger == "proxy-exit":
            stack.close()
        else:
            client.shutdown(socket.SHUT_RDWR)
            client.close()
            client = None
        assert disconnected.wait(2), "abandoned upstream connection remains open"
        assert requests == [b"{}"]
        assert budget.total == 1
    finally:
        release.set()
        if client is not None:
            client.close()
        stack.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        assert finished.wait(3), "local mock request failed to stop during cleanup"
