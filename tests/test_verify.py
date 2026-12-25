"""Reading the running commit from a health URL (hadeploy/verify.py).

The server fixture is a real local HTTP server, so redirects, status codes, and large bodies go
through urllib exactly as they would against an app.
"""
import http.server
import json
import socket
import threading
import time
import types

import pytest

from hadeploy import jobs, verify

SHA = "0123456789abcdef0123456789abcdef01234567"
OTHER = "fedcba9876543210fedcba9876543210fedcba98"


class _Handler(http.server.BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        # A small send buffer, so a client that stops reading makes the write fail instead of
        # vanishing into kernel buffers.
        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)

    def do_GET(self):  # noqa: N802
        status, body = self.server.reply
        self.send_response(status)
        if status in (301, 302, 303, 307, 308):
            self.send_header("Location", "/login")
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode()
        elif body is None:
            data = b""
        else:
            data = json.dumps(body).encode()
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        sent = 0
        try:
            for i in range(0, len(data), 64 * 1024):
                self.wfile.write(data[i:i + 64 * 1024])
                sent += len(data[i:i + 64 * 1024])
            self.wfile.flush()
        except OSError:
            pass
        finally:
            self.server.sent.append(sent)
            self.server.done.set()

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.reply, srv.sent, srv.done = (200, {}), [], threading.Event()
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    t.start()
    srv.url = f"http://127.0.0.1:{srv.server_address[1]}/healthz"
    yield srv
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("status, body, name", [
    (200, {"commit": SHA}, "CURRENT"),
    (503, {"status": "degraded", "commit": SHA}, "CURRENT"),
    (200, {"commit": SHA[:7]}, "CURRENT"),
    (200, {"commit": OTHER}, "MISMATCH"),
    (200, {"ok": True}, "NO_COMMIT"),
    (200, "<html>", "NO_COMMIT"),
    (500, {"commit": SHA}, "UNREACHABLE"),
    (302, None, "UNREACHABLE"),
])
def test_read(server, status, body, name):
    server.reply = (status, body)
    v = verify.read(server.url, SHA)
    assert v.name == name
    if name in ("CURRENT", "MISMATCH"):
        assert v.commit == body["commit"]
    else:
        assert v.commit is None


@pytest.mark.parametrize("commit", ["ABCDEF0", "abc", "0123456789abcdef0123456789abcdef012345678",
                                    "g123456", 1234567, None, ["0123456"]])
def test_read_refuses_a_commit_that_is_not_7_to_40_lowercase_hex(server, commit):
    server.reply = (200, {"commit": commit})
    v = verify.read(server.url, SHA)
    assert (v.name, v.commit) == ("NO_COMMIT", None)


def test_read_a_json_value_that_is_not_an_object_is_no_commit(server):
    server.reply = (200, [SHA])
    assert verify.read(server.url, SHA).name == "NO_COMMIT"


def test_read_never_takes_more_than_4096_bytes(server):
    big = json.dumps({"pad": "x" * (10 * 1024 * 1024), "commit": SHA}).encode()
    server.reply = (200, big)
    v = verify.read(server.url, SHA)
    assert v.name == "NO_COMMIT"
    assert server.done.wait(10)
    assert server.sent[0] < len(big)          # the client hung up before the body was sent


def test_read_a_large_body_with_the_commit_first_still_reads_only_4096_bytes(server):
    body = b'{"commit": "' + SHA.encode() + b'", "pad": "' + b"x" * 10000 + b'"}'
    server.reply = (200, body)
    assert verify.read(server.url, SHA).name == "NO_COMMIT"


def test_read_connection_refused_is_unreachable():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    v = verify.read(f"http://127.0.0.1:{port}/healthz", SHA)
    assert (v.name, v.commit) == ("UNREACHABLE", None)


def test_read_a_bad_url_is_unreachable_and_does_not_raise():
    assert verify.read("not a url", SHA).name == "UNREACHABLE"


def test_read_a_server_that_never_answers_times_out():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)                               # accepts the connection, never replies
    try:
        t0 = time.monotonic()
        v = verify.read(f"http://127.0.0.1:{s.getsockname()[1]}/healthz", SHA, timeout=0.5)
        assert v.name == "UNREACHABLE" and time.monotonic() - t0 < 5
    finally:
        s.close()


@pytest.mark.parametrize("status, body", [
    (200, {"commit": OTHER, "secret": "hunter2"}),
    (200, "<html>hunter2</html>"),
    (500, "hunter2"),
    (200, {"commit": "hunter2"}),
])
def test_detail_never_contains_the_body(server, status, body):
    server.reply = (status, body)
    v = verify.read(server.url, SHA)
    assert "hunter2" not in v.detail and "hunter2" not in repr(v)


def test_wait_returns_on_first_current_and_gives_last_verdict_at_deadline(monkeypatch):
    now = [0.0]
    sleeps = []

    def sleep(s):
        sleeps.append(s)
        now[0] += s

    answers = iter([verify.Verdict("UNREACHABLE", None, "a"), verify.Verdict("MISMATCH", OTHER, "b"),
                    verify.Verdict("CURRENT", SHA, "c"), verify.Verdict("MISMATCH", OTHER, "d")])
    monkeypatch.setattr(verify, "read", lambda url, expect, timeout=5: next(answers))
    v = verify.wait("http://127.0.0.1:1/healthz", SHA, 60, sleep=sleep, clock=lambda: now[0])
    assert v.name == "CURRENT" and sleeps == [2, 2]

    calls = []

    def never(url, expect, timeout=5):
        calls.append(timeout)
        now[0] += 0.5
        return verify.Verdict("MISMATCH", OTHER, f"call {len(calls)}")

    now[0] = 100.0
    monkeypatch.setattr(verify, "read", never)
    v = verify.wait("http://127.0.0.1:1/healthz", SHA, 10, sleep=sleep, clock=lambda: now[0])
    assert v.name == "MISMATCH" and v.detail == f"call {len(calls)}"
    assert 3 <= len(calls) <= 5 and now[0] - 100.0 >= 10
    assert all(0 < t <= 5 for t in calls)


# ---------------------------------------------------------------- a server that never finishes

DRIPS = {
    "header": (b"HTTP/1.1 200 OK\r\nX-Slow: ", b"a"),
    "continue": (b"", b"HTTP/1.1 100 Continue\r\n\r\n"),
    "body": (b"HTTP/1.1 200 OK\r\nContent-Length: 4000\r\n\r\n", b" "),
}


@pytest.fixture
def drip():
    """A server that answers each request with a little more every 0.1 s, for 8 s."""
    listener, stop, closed = socket.create_server(("127.0.0.1", 0)), threading.Event(), threading.Event()
    srv = types.SimpleNamespace(kind="header", closed=closed, port=listener.getsockname()[1])
    srv.url = f"http://127.0.0.1:{srv.port}/healthz"

    def answer(conn):
        first, more = DRIPS[srv.kind]
        try:
            conn.recv(65536)
            conn.sendall(first)
            for _ in range(80):
                if stop.wait(0.1):
                    return
                conn.sendall(more)
        except OSError:
            closed.set()                # the client hung up
        finally:
            conn.close()

    def accept():
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            threading.Thread(target=answer, args=(conn,), daemon=True).start()

    acceptor = threading.Thread(target=accept, daemon=True)
    acceptor.start()
    yield srv
    stop.set()
    listener.shutdown(socket.SHUT_RDWR)
    acceptor.join(5)                    # before close: musl calls accept again, on whatever has the number by then
    listener.close()
    assert not acceptor.is_alive()


@pytest.mark.parametrize("kind", sorted(DRIPS))
def test_a_dripping_answer_ends_at_the_timeout(drip, kind):
    drip.kind = kind
    t0 = time.monotonic()
    v = verify.read(drip.url, SHA, timeout=1)
    assert time.monotonic() - t0 < 3
    assert (v.name, v.detail) == ("UNREACHABLE", "no answer (TimeoutError)")
    assert drip.closed.wait(3)          # the connection is gone too, not left to a thread


@pytest.mark.parametrize("kind", ["header", "continue"])
def test_the_recipe_mode_probe_has_a_total_limit_too(drip, kind):
    drip.kind = kind
    t0 = time.monotonic()
    assert jobs.probe(drip.url, timeout=1) is None      # a header cut short is not a 200
    assert time.monotonic() - t0 < 3


def test_the_recipe_mode_probe_reads_the_status(server):
    for status in (200, 401, 503):
        server.reply = (status, "x")
        assert jobs.probe(server.url) == status
    server.reply = (302, None)                          # followed: /login answers the same 302 for ever
    assert jobs.probe(server.url) == 302
