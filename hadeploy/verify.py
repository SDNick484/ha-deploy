"""Read the commit a running app reports on its loopback health URL, and judge it.

The health endpoint is the app's own code, so its answer is hostile input: at most MAX_BODY
bytes are read, redirects are not followed, nothing but a validated commit is kept, and no
outcome raises. The verdict names are the deploy-check skill's:

    CURRENT      the app reports the expected commit (or a prefix of it, at least 7 characters)
    MISMATCH     the app reports a different commit
    NO_COMMIT    the app answered 200 or 503 without a usable commit
    UNREACHABLE  no answer, or any other status (a redirect to a login page included)

A 503 with the right commit is CURRENT: an app degraded by something outside it (a device
that is off) is still running the code it was given.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

MAX_BODY = 4096
POLL_EVERY = 2
COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
ANSWERED = (200, 503)


@dataclass(frozen=True)
class Verdict:
    name: str               # CURRENT | MISMATCH | NO_COMMIT | UNREACHABLE
    commit: str | None      # the reported commit, only when it is 7 to 40 lowercase hex characters
    detail: str             # one line for a log; never any of the response body except that commit


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None         # urllib then raises HTTPError with the 3xx status


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def read(url: str, expect: str, timeout: float = 5) -> Verdict:
    """One request to `url`; the verdict for `expect`, the full SHA that should be running."""
    try:
        req = urllib.request.Request(url, method="GET", headers={"Accept": "application/json"})
        with _OPENER.open(req, timeout=timeout) as r:
            status = r.status
            body = r.read(MAX_BODY)
    except urllib.error.HTTPError as e:
        status, body = e.code, b""
        try:
            if status in ANSWERED:
                body = e.read(MAX_BODY)     # a 503 "degraded" still reports its commit
        except Exception:  # noqa: BLE001
            body = b""
        finally:
            e.close()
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
