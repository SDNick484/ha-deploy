"""Reading CI state and the hold label from GitHub (hadeploy/github.py). Nothing here reaches
the network: `fetch` is injected, and http_fetch is tested with urlopen replaced."""
import io
import json
import urllib.error

import pytest

from hadeploy import github

REPO = "example/app"
SHA = "a" * 40
TOKEN = "ghp_TESTONLYnotarealtokenvalue123456"


def run(name, status, conclusion, id=None, i=[0]):
    i[0] += 1
    return {"id": id if id is not None else i[0], "name": name, "status": status, "conclusion": conclusion}


class Api:
    """A fake fetch: serves check-runs pages and pulls, and records every call."""

    def __init__(self, runs=(), pulls=(), status=200):
        self.runs, self.pulls, self.status, self.calls = list(runs), list(pulls), status, []

    def __call__(self, url, token):
        self.calls.append((url, token))
        if self.status != 200:
            return self.status, None
        if "/check-runs" in url:
            page = int(url.split("&page=")[1]) if "&page=" in url else 1
            chunk = self.runs[(page - 1) * 100: page * 100]
            return 200, {"total_count": len(self.runs), "check_runs": chunk}
        if "/pulls" in url:
            return 200, self.pulls
        raise AssertionError(url)


@pytest.mark.parametrize("runs, required, state", [
    ([("test", "completed", "success")], (), "green"),
    ([("test", "completed", "success"), ("lint", "completed", "skipped")], ("test",), "green"),
    ([("test", "completed", "neutral")], (), "green"),
    ([("test", "completed", "success")], ("container",), "missing"),
    ([], (), "missing"),
    ([], ("test",), "missing"),
    ([("test", "in_progress", None)], (), "pending"),
    ([("test", "queued", None)], (), "pending"),
    ([("test", "completed", "success"), ("container", "in_progress", None)], ("test", "container"), "pending"),
    ([("test", "completed", "failure")], (), "failed"),
    ([("test", "completed", "cancelled")], (), "failed"),
    ([("test", "completed", "timed_out")], (), "failed"),
    ([("test", "completed", "action_required")], (), "failed"),
    ([("test", "completed", "success"), ("lint", "completed", "failure")], ("test",), "failed"),
    ([("test", "completed", "failure"), ("x", "in_progress", None)], (), "failed"),
])
def test_ci_state(runs, required, state):
    api = Api([run(*r) for r in runs])
    assert github.ci_state(REPO, SHA, required, None, api)[0] == state


# ---------------------------------------------------------------- a later commit with the same code

LATER, LATEST = "b" * 40, "c" * 40
OK, NO, CANCELLED, SKIPPED = (("completed", c) for c in ("success", "failure", "cancelled", "skipped"))
RUNNING = ("in_progress", None)


def commits(answers, calls=None):
    """A fake fetch: check runs per commit as {sha: {name: (status, conclusion)}}, or an HTTP status."""
    def fetch(url, token):
        sha = url.split("/commits/")[1][:40]
        if calls is not None:
            calls.append(sha)
        got = answers.get(sha, {})
        if isinstance(got, int):
            return got, None
        runs = [run(name, *result) for name, result in got.items()]
        return 200, {"total_count": len(runs), "check_runs": runs}
    return fetch


@pytest.mark.parametrize("own, later, required, state", [
    ({"test": CANCELLED}, {"test": OK}, (), "green"),
    ({"test": CANCELLED, "lint": OK}, {"test": OK, "lint": OK}, ("test",), "green"),
    ({"test": NO}, {"test": OK}, (), "green"),                              # the same as a re-run that passed
    ({"test": RUNNING}, {"test": OK}, (), "green"),
    ({}, {"test": OK}, ("test",), "green"),                                 # cancelled while still waiting: no check runs
    ({"lint": OK}, {"test": OK}, ("test",), "green"),
    ({"test": CANCELLED}, {"test": CANCELLED}, (), "failed"),
    ({"test": CANCELLED}, {"test": RUNNING}, (), "failed"),
    ({"test": CANCELLED}, {}, (), "failed"),
    ({"test": CANCELLED}, {"docs": OK}, (), "failed"),                      # green, but `test` never ran on it
    ({"test": CANCELLED}, {"test": SKIPPED, "docs": OK}, (), "failed"),     # skipped is not passed
    ({"test": CANCELLED}, {"test": OK, "docs": NO}, (), "failed"),          # not green itself
    ({"test": CANCELLED}, {"test": OK}, ("test", "release"), "failed"),     # a required check is absent
    ({"release": OK, "test": NO}, {"release": OK}, ("release",), "failed"),
    ({}, {"release": SKIPPED}, ("release",), "missing"),
    ({}, {"docs": OK}, (), "missing"),                                      # nothing says which checks matter
])
def test_a_later_commit_with_the_same_code_can_pass_the_checks_a_commit_lacks(own, later, required, state):
    got = github.ci_state(REPO, SHA, required, None, commits({SHA: own, LATER: later}), same_code=[LATER])
    assert got[0] == state
    assert (LATER[:7] in got[1]) == (state == "green")


def test_a_green_commit_asks_about_no_other():
    calls = []
    fetch = commits({SHA: {"test": OK}, LATER: {"test": NO}}, calls)
    assert github.ci_state(REPO, SHA, (), None, fetch, same_code=[LATER])[0] == "green" and calls == [SHA]


def test_later_commits_are_asked_in_order_until_one_will_do():
    calls = []
    answers = {SHA: {"test": CANCELLED}, LATEST: {}, LATER: {"test": OK}, "d" * 40: {"test": OK}}
    got = github.ci_state(REPO, SHA, (), None, commits(answers, calls), same_code=[LATEST, LATER, "d" * 40])
    assert got[0] == "green" and calls == [SHA, LATEST, LATER]


def test_without_an_answer_about_a_later_commit_the_commits_own_state_stands():
    calls = []
    fetch = commits({SHA: {"test": CANCELLED}, LATEST: 403, LATER: {"test": OK}}, calls)
    assert github.ci_state(REPO, SHA, (), None, fetch, same_code=[LATEST, LATER]) == ("failed", "failed: test")
    assert calls == [SHA, LATEST]                                # and GitHub is not asked again


def test_an_unknown_commit_is_not_judged_by_a_later_one():
    calls = []
    fetch = commits({SHA: 500, LATER: {"test": OK}}, calls)
    assert github.ci_state(REPO, SHA, (), None, fetch, same_code=[LATER])[0] == "unknown" and calls == [SHA]


def test_ci_state_names_the_commit_in_its_url_and_asks_for_100():
    api = Api([run("test", "completed", "success")])
    github.ci_state(REPO, SHA, (), None, api)
    assert api.calls[0][0] == f"https://api.github.com/repos/{REPO}/commits/{SHA}/check-runs?per_page=100"


@pytest.mark.parametrize("status", [0, 403, 429, 500, 502, 404, 301])
def test_ci_state_is_unknown_when_github_does_not_answer(status):
    state, detail = github.ci_state(REPO, SHA, (), None, Api(status=status))
    assert state == "unknown" and (str(status) in detail or status == 0 and "no answer" in detail)


def test_an_unusable_200_is_unknown():
    for body in (None, [], {"check_runs": "x"}, {"check_runs": [1]}, {"check_runs": [{"name": 5}]}, {}):
        assert github.ci_state(REPO, SHA, (), None, lambda u, t, b=body: (200, b))[0] == "unknown"


def test_a_401_says_the_token_was_rejected_without_the_token():
    state, detail = github.ci_state(REPO, SHA, (), TOKEN, Api(status=401))
    assert state == "unknown" and detail == github.TOKEN_REJECTED and TOKEN not in detail
    assert "token" in detail


def test_ci_state_uses_the_newest_run_per_check_name():
    api = Api([run("test", "completed", "failure", id=1), run("test", "completed", "success", id=2)])
    assert github.ci_state(REPO, SHA, ("test",), None, api)[0] == "green"
    api = Api([run("test", "completed", "success", id=2), run("test", "completed", "failure", id=1)])
    assert github.ci_state(REPO, SHA, (), None, api)[0] == "green"
    api = Api([run("test", "completed", "success", id=1), run("test", "in_progress", None, id=2)])
    assert github.ci_state(REPO, SHA, (), None, api)[0] == "pending"


def test_ci_state_follows_pagination():
    runs = [run(f"c{i}", "completed", "success") for i in range(100)] + [run("late", "completed", "failure")]
    api = Api(runs)
    assert github.ci_state(REPO, SHA, (), None, api)[0] == "failed"      # the failure is on page 2
    assert len(api.calls) == 2 and api.calls[1][0].endswith("per_page=100&page=2")
    runs = [run(f"c{i}", "completed", "success") for i in range(100)] + [run("late", "completed", "success")]
    assert github.ci_state(REPO, SHA, ("late",), None, Api(runs))[0] == "green"


def test_a_failing_second_page_is_unknown_not_green():
    runs = [run(f"c{i}", "completed", "success") for i in range(101)]

    def fetch(url, token):
        return Api(runs)(url, token) if "&page=2" not in url else (500, None)

    assert github.ci_state(REPO, SHA, (), None, fetch)[0] == "unknown"


def test_pagination_has_a_ceiling():
    def forever(url, token):
        return 200, {"total_count": 10 ** 9, "check_runs": [run("a", "completed", "success")] * 100}

    assert github.ci_state(REPO, SHA, (), None, forever)[0] == "unknown"


@pytest.mark.parametrize("repo, sha", [("../x", SHA), ("example/app", "main"), ("example/app", "A" * 40),
                                       ("example", SHA)])
def test_a_malformed_repo_or_sha_is_never_put_in_a_url(repo, sha):
    api = Api()
    assert github.ci_state(repo, sha, (), None, api)[0] == "unknown"
    assert github.hold_label_pr(repo, sha, None, api) == (False, None)
    assert api.calls == []


def pr(number, *labels):
    return {"number": number, "labels": [{"name": n} for n in labels]}


def test_hold_label_pr():
    assert github.hold_label_pr(REPO, SHA, None, Api(pulls=[pr(11, "bug"), pr(12, "hold-deploy")])) == (True, 12)
    assert github.hold_label_pr(REPO, SHA, None, Api(pulls=[pr(11, "bug")])) == (True, None)
    assert github.hold_label_pr(REPO, SHA, None, Api(pulls=[])) == (True, None)
    assert github.hold_label_pr(REPO, SHA, None, Api(status=500)) == (False, None)
    assert github.hold_label_pr(REPO, SHA, None, Api(status=0)) == (False, None)
    assert github.hold_label_pr(REPO, SHA, None, Api(status=401)) == (False, None)


def test_hold_label_pr_ignores_a_malformed_answer():
    for body in (None, {}, "x", [1], [{"number": "x", "labels": [{"name": "hold-deploy"}]}],
                 [{"number": 0, "labels": [{"name": "hold-deploy"}]}], [{"number": True, "labels": [{"name": "hold-deploy"}]}]):
        known, number = github.hold_label_pr(REPO, SHA, None, lambda u, t, b=body: (200, b))
        assert number is None
    # a label list that is missing is "no label", but a body that is not a list is "unknown"
    assert github.hold_label_pr(REPO, SHA, None, lambda u, t: (200, [{"number": 3}])) == (True, None)
    assert github.hold_label_pr(REPO, SHA, None, lambda u, t: (200, {})) == (False, None)


def test_hold_label_pr_asks_for_the_commits_pulls():
    api = Api(pulls=[])
    github.hold_label_pr(REPO, SHA, TOKEN, api)
    assert api.calls == [(f"https://api.github.com/repos/{REPO}/commits/{SHA}/pulls?per_page=100", TOKEN)]


def test_the_token_goes_to_fetch_and_never_appears_in_a_detail():
    for status in (0, 401, 403, 429, 500, 200):
        api = Api([run("test", "completed", "success")], status=status)
        state, detail = github.ci_state(REPO, SHA, ("test", "other"), TOKEN, api)
        assert TOKEN not in detail
        assert all(t == TOKEN for _u, t in api.calls)


# ---------------------------------------------------------------- http_fetch

class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(monkeypatch, outcome):
    seen = []

    def urlopen(req, timeout=None, **kw):
        seen.append((req, timeout))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(github.urllib.request, "urlopen", urlopen)
    return seen


def test_http_fetch_sends_a_bearer_header_and_a_timeout(monkeypatch):
    seen = _opener(monkeypatch, Resp(json.dumps({"a": 1}).encode()))
    assert github.http_fetch("https://api.github.com/x", TOKEN) == (200, {"a": 1})
    req, timeout = seen[0]
    assert req.get_header("Authorization") == f"Bearer {TOKEN}" and timeout == 10
    assert req.get_header("Accept") == "application/vnd.github+json" and req.get_header("User-agent")


def test_http_fetch_without_a_token_sends_no_authorization(monkeypatch):
    seen = _opener(monkeypatch, Resp(b"{}"))
    github.http_fetch("https://api.github.com/x", None)
    assert seen[0][0].get_header("Authorization") is None


def test_http_fetch_maps_errors_to_a_status_and_never_raises(monkeypatch):
    err = urllib.error.HTTPError("https://api.github.com/x", 403, "rate limited", {}, io.BytesIO(b'{"message": "x"}'))
    _opener(monkeypatch, err)
    assert github.http_fetch("https://api.github.com/x", TOKEN) == (403, None)
    for exc in (urllib.error.URLError("down"), TimeoutError(), OSError("reset"), ValueError("bad url")):
        _opener(monkeypatch, exc)
        assert github.http_fetch("https://api.github.com/x", TOKEN) == (0, None)


def test_http_fetch_treats_unparseable_or_oversized_bodies_as_no_data(monkeypatch):
    _opener(monkeypatch, Resp(b"<html>"))
    assert github.http_fetch("https://api.github.com/x", None) == (200, None)
    _opener(monkeypatch, Resp(b" " * (github.MAX_BODY + 1)))
    assert github.http_fetch("https://api.github.com/x", None) == (200, None)


def test_http_fetch_only_sends_the_token_to_https_api_github_com(monkeypatch):
    seen = _opener(monkeypatch, Resp(b"{}"))
    for url in ("http://api.github.com/x", "https://evil.example.com/x", "file:///etc/passwd"):
        assert github.http_fetch(url, TOKEN) == (0, None)
    assert seen == []


def test_a_redirect_off_github_is_not_followed():
    h = github._SameHostRedirect()
    req = github.urllib.request.Request("https://api.github.com/x", headers={"Authorization": "Bearer t"})
    assert h.redirect_request(req, None, 301, "m", {}, "https://evil.example.com/y") is None
    assert h.redirect_request(req, None, 301, "m", {}, "http://api.github.com/y") is None
    assert h.redirect_request(req, None, 301, "m", {}, "https://api.github.com/repositories/1/y") is not None
