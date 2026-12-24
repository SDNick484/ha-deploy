"""Read the commit a running app reports on its loopback health URL, and judge it.

The health endpoint is the app's own code, so its answer is hostile input: at most MAX_BODY
bytes are read, the whole request has one time limit, redirects are not followed, nothing but a
validated commit is kept, and no outcome raises. The verdict names are the deploy-check skill's:

    CURRENT      the app reports the expected commit (or a prefix of it, at least 7 characters)
    MISMATCH     the app reports a different commit
    NO_COMMIT    the app answered 200 or 503 without a usable commit
    UNREACHABLE  no answer, or any other status (a redirect to a login page included)

A 503 with the right commit is CURRENT: an app degraded by something outside it (a device
that is off) is still running the code it was given.
"""
from __future__ import annotations

import contextlib
import http.client
import json
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

MAX_BODY = 4096
POLL_EVERY = 2
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}\Z")
ANSWERED = (200, 503)


@dataclass(frozen=True)
class Verdict:
    name: str               # CURRENT | MISMATCH | NO_COMMIT | UNREACHABLE
    commit: str | None      # the reported commit, only when it is 7 to 40 lowercase hex characters
    detail: str             # one line for a log; never any of the response body except that commit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None         # urllib then raises HTTPError with the 3xx status


class _Watch:
    """Ends every connection of one request when its time is up. A socket timeout starts again with
    each byte, so an app that sends one now and then would keep the caller waiting for ever."""

    def __init__(self, limit: float):
        self.expired, self.lock, self.socks = False, threading.Lock(), []
        self.timer = threading.Timer(limit, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self) -> None:
        with self.lock:
            self.expired = True
            for s in self.socks:
                self._end(s)

    @staticmethod
    def _end(s: socket.socket) -> None:
        with contextlib.suppress(OSError):
            s.shutdown(socket.SHUT_RDWR)        # wakes the reader; closing would not

    def add(self, s: socket.socket) -> None:
        with self.lock:
            self.socks.append(s.dup())          # TLS takes over the original
            if self.expired:
                self._end(s)

    def close(self) -> None:
        self.timer.cancel()
        with self.lock:
            for s in self.socks:
                s.close()
            self.socks = []


def _handlers(watch: _Watch) -> tuple[urllib.request.BaseHandler, ...]:
    class Http(http.client.HTTPConnection):
        def connect(self):
            super().connect()
            watch.add(self.sock)

    class Https(http.client.HTTPSConnection, Http):     # Http.connect runs before the TLS handshake
        pass

    class HttpHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(Http, req)

    class HttpsHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(Https, req)

    return HttpHandler(), HttpsHandler()


def get(url: str, timeout: float, limit: int = 0, *handlers) -> tuple[int, bytes]:
    """The status of a GET of `url` and at most `limit` bytes of its body, within `timeout` seconds
    in all. Raises when there is no complete answer by then."""
    watch = _Watch(timeout)
    try:
        opener = urllib.request.build_opener(*handlers, *_handlers(watch))
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"} if limit else {})
        try:
            with opener.open(req, timeout=timeout) as r:
                status, body = r.status, r.read(limit) if limit else b""
        except urllib.error.HTTPError as e:
            status, body = e.code, b""
            with contextlib.suppress(Exception), e:
                body = e.read(limit) if limit else b""   # a 503 "degraded" still reports its commit
    except Exception:
        if watch.expired:
            raise TimeoutError("timed out") from None
        raise
    finally:
        watch.close()
    if watch.expired:                   # http.client takes a header that was cut short for a whole one
        raise TimeoutError("timed out")
    return status, body


def read(url: str, expect: str, timeout: float = 5) -> Verdict:
    """One request to `url`; the verdict for `expect`, the full SHA that should be running."""
    try:
        status, body = get(url, timeout, MAX_BODY, urllib.request.ProxyHandler({}), _NoRedirect())
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, "reason", None) or e
        name = type(reason).__name__ if not isinstance(reason, str) else "error"
        return Verdict("UNREACHABLE", None, f"no answer ({name})")
    except Exception as e:  # noqa: BLE001 - a misbehaving server must not stop a deploy
        return Verdict("UNREACHABLE", None, f"no answer ({type(e).__name__})")
    if status not in ANSWERED:
        return Verdict("UNREACHABLE", None, f"HTTP {status}")
    commit = _commit(body)
    if commit is None:
        return Verdict("NO_COMMIT", None, f"HTTP {status} without a valid commit")
    if commit.startswith(expect) or expect.startswith(commit):
        return Verdict("CURRENT", commit, f"HTTP {status}, commit {commit[:7]}")
    return Verdict("MISMATCH", commit, f"HTTP {status}, commit {commit[:7]}, expected {expect[:7]}")


def _commit(body: bytes) -> str | None:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None
    commit = data.get("commit") if isinstance(data, dict) else None
    return commit if isinstance(commit, str) and COMMIT_RE.match(commit) else None


def wait(url: str, expect: str, deadline_s: int, sleep=time.sleep, clock=time.monotonic) -> Verdict:
    """Poll every POLL_EVERY seconds until CURRENT or `deadline_s` has passed; the first CURRENT
    verdict, or the last one seen."""
    start = clock()
    while True:
        remaining = deadline_s - (clock() - start)
        v = read(url, expect, timeout=max(0.5, min(5.0, remaining)))
        if v.name == "CURRENT" or clock() - start >= deadline_s:
            return v
        sleep(POLL_EVERY)
