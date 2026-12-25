"""CI state and the hold label for a commit, read from the GitHub REST API.

Everything here answers "what does GitHub say about this commit", and "I could not tell" is a
first-class answer: a rate limit, a 5xx, a timeout, a malformed body, or a rejected token is
`unknown`, never `green` and never `failed`. The poll waits on unknown and never deploys on it.

`fetch` is injected everywhere so no test reaches the network. The token is passed only to
`fetch`, which sends it as a bearer header to https://api.github.com and nowhere else; no
detail string, log line, or exception text here ever contains it.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Iterable

API = "https://api.github.com"
HOLD_LABEL = "hold-deploy"
TIMEOUT = 10
PER_PAGE = 100
MAX_PAGES = 20                      # 2000 check runs on one commit is something else gone wrong
MAX_BODY = 8 * 1024 * 1024
GREEN = ("success", "neutral", "skipped")
TOKEN_REJECTED = "GitHub rejected the token (HTTP 401)"
REPO_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")

Fetch = Callable[[str, "str | None"], "tuple[int, object]"]     # (url, token) -> (status, parsed JSON or None)


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only within https://api.github.com (a renamed repo), so the bearer
    header can never be forwarded to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        if u.scheme != "https" or u.netloc != "api.github.com":
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(_SameHostRedirect)


def http_fetch(url: str, token: str | None) -> tuple[int, object]:
    """GET `url` and return (HTTP status, parsed JSON or None); status 0 means no answer.
    Never raises. Only https://api.github.com URLs are fetched."""
    if not url.startswith(API + "/"):
        return 0, None
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
               "User-Agent": "ha-deploy"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        # urllib.request.urlopen is the one entry point tests replace, so go through it
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as r:
            body = r.read(MAX_BODY + 1)
            status = r.status
    except urllib.error.HTTPError as e:
        return e.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None
    if len(body) > MAX_BODY:
        return status, None
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


def _bad_args(repo: str, sha: str) -> bool:
    return not (isinstance(repo, str) and REPO_RE.match(repo) and isinstance(sha, str) and SHA_RE.match(sha))


def _failure(status: int) -> str:
    if status == 401:
        return TOKEN_REJECTED
    if status in (403, 429):
        return f"GitHub answered HTTP {status}, most often because the hourly request limit is used up"
    return "no answer from GitHub" if status == 0 else f"GitHub answered HTTP {status}"


def ci_state(repo: str, sha: str, required: tuple[str, ...], token: str | None,
             fetch: Fetch = http_fetch, same_code: Iterable[str] = ()) -> tuple[str, str]:
    """("green" | "pending" | "failed" | "missing" | "unknown", one-line detail).

    green:   every check run on the commit (the newest per name) completed with success, neutral,
             or skipped, and every name in `required` is among them
    failed:  some check run completed with anything else
    pending: some check run has not completed
    missing: no check runs at all, or a required name is absent
    unknown: GitHub did not give a usable answer

    `same_code` names later commits with the same code, in the order to ask about them. A commit that
    is failed, pending, or missing is green after all when one of them is green and passed, with
    success, every check this one lacks. That is what a re-run would show: CI often cancels the run of
    a commit when the next one is pushed, and a run cancelled while it waits leaves no check runs."""
    latest, problem = _latest_runs(repo, sha, token, fetch)
    if latest is None:
        return "unknown", problem
    state, detail = _judge(latest, required)
    if state == "green":
        return state, detail
    lacking = ({n for n, r in latest.items() if not _passed(r)} | set(required) - set(latest))
    for later in same_code if lacking else ():        # with nothing to look for, any check would do
        other, _problem = _latest_runs(repo, later, token, fetch)
        if other is None:
            break
        if _judge(other, required)[0] == "green" and all(
                n in other and other[n].get("conclusion") == "success" for n in lacking):
            return "green", f"{', '.join(sorted(lacking))} passed on {later[:7]}, which has the same code"
    return state, detail


def _passed(run: dict) -> bool:
    return run.get("status") == "completed" and run.get("conclusion") in GREEN


def _judge(latest: dict[str, dict], required: tuple[str, ...]) -> tuple[str, str]:
    """ci_state of one commit from its newest check run per name."""
    if not latest:
        return "missing", "no check runs on the commit"
    failed = sorted(n for n, r in latest.items() if r.get("status") == "completed" and not _passed(r))
    if failed:
        return "failed", f"failed: {', '.join(failed)}"
    waiting = sorted(n for n, r in latest.items() if r.get("status") != "completed")
    if waiting:
        return "pending", f"not finished: {', '.join(waiting)}"
    if absent := [n for n in required if n not in latest]:
        return "missing", f"required check not run: {', '.join(absent)}"
    return "green", f"{len(latest)} checks passed"


def _latest_runs(repo: str, sha: str, token: str | None,
                 fetch: Fetch) -> tuple[dict[str, dict] | None, str]:
    """(the newest check run per name on the commit, ""), or (None, why GitHub's answer is no use)."""
    if _bad_args(repo, sha):
        return None, "not a valid repository or commit"
    runs: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        url = f"{API}/repos/{repo}/commits/{sha}/check-runs?per_page={PER_PAGE}"
        status, body = fetch(url + (f"&page={page}" if page > 1 else ""), token)
        if status != 200:
            return None, _failure(status)
        got = body.get("check_runs") if isinstance(body, dict) else None
        if not isinstance(got, list) or not all(isinstance(r, dict) and isinstance(r.get("name"), str)
                                                for r in got):
            return None, "GitHub's answer had no usable check_runs"
        runs += got
        total = body.get("total_count")
        if len(got) < PER_PAGE or (type(total) is int and len(runs) >= total):
            break
    else:
        return None, f"more than {MAX_PAGES * PER_PAGE} check runs"

    newest: dict[str, tuple[tuple, dict]] = {}
    for i, r in enumerate(runs):
        key = (r["id"] if type(r.get("id")) is int else 0, i)
        if r["name"] not in newest or key >= newest[r["name"]][0]:
            newest[r["name"]] = (key, r)
    return {name: r for name, (_k, r) in newest.items()}, ""


def hold_label_pr(repo: str, sha: str, token: str | None,
                  fetch: Fetch = http_fetch) -> tuple[bool, int | None]:
    """(known, number of a pull request containing `sha` that carries the hold-deploy label, or
    None). `known` is False when GitHub did not give a usable answer."""
    if _bad_args(repo, sha):
        return False, None
    status, body = fetch(f"{API}/repos/{repo}/commits/{sha}/pulls?per_page={PER_PAGE}", token)
    if status != 200 or not isinstance(body, list):
        return False, None
    for pr in body:
        if not isinstance(pr, dict):
            continue
        number, labels = pr.get("number"), pr.get("labels")
        if type(number) is not int or number <= 0 or not isinstance(labels, list):
            continue
        if any(isinstance(lb, dict) and lb.get("name") == HOLD_LABEL for lb in labels):
            return True, number
    return True, None
