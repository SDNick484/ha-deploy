"""The poll run (hadeploy/poll.py). Every collaborator is injected: the remote head, the deploy,
the GitHub fetch (a fake API that github.py's real parsing runs against), the clock, and the
git checkout. Nothing here reaches GitHub or the network."""
import dataclasses
import json
import os
import re
import subprocess
import types

import pytest

from hadeploy import cli, github, holds, jobs, poll, registry, release, status
from hadeploy.poll import Event
from hadeploy.release import Outcome

OLD, NEW, NEWER = "a" * 40, "b" * 40, "c" * 40
T0 = 1_796_292_000.0                     # 2026-12-03T10:00:00Z
HOUR, DAY = 3600.0, 86400.0
TOKEN = "ghp_TESTONLYnotarealtokenvalue123456"
LOG = "/var/log/ha-deploy/sample/20261203-100000-deploy.log"

LINE = ('{id} name="{id}" mode=release repo=example/{id} src=/srv/apps/{id} dest=/opt/{id} '
        'service={id} user={id} health=http://127.0.0.1:8900/healthz')

MANIFEST = '''
schema = 1
service_user = "{user}"
services = ["{id}"]
data_dirs = ["/var/lib/{id}"]
build = ["sh", "deploy/build.sh"]
{extra}
[init_scripts]
{id} = "deploy/{id}.initd"
'''


def manifest(id="sample", user=None, extra=""):
    return MANIFEST.format(id=id, user=user or id, extra=extra)


class GitHub:
    """A fake GitHub API: check-runs and pulls per commit, recording every call."""

    def __init__(self):
        self.runs, self.pulls, self.status, self.calls, self.tokens = {}, {}, 200, [], []

    def __call__(self, url, token):
        self.calls.append(url)
        self.tokens.append(token)
        if self.status != 200:
            return self.status, None
        sha = re.search(r"/commits/([0-9a-f]{40})/", url).group(1)
        if "check-runs" in url:
            runs = self.runs.get(sha, [])
            return 200, {"total_count": len(runs), "check_runs": [
                {"id": i, "name": n, "status": s, "conclusion": c} for i, (n, s, c) in enumerate(runs, 1)]}
        return 200, self.pulls.get(sha, [])


CI = {"green": [("test", "completed", "success")], "pending": [("test", "in_progress", None)],
      "failed": [("test", "completed", "failure")], "missing": [],
      "cancelled": [("test", "completed", "cancelled")], "other": [("docs", "completed", "success")]}


class Checkout:
    def __init__(self):
        self.is_dirty, self.fetched, self.manifests, self.diffs = False, [], {}, {}
        self.default_manifest, self.diff_error = None, None

    def dirty(self, p):
        return self.is_dirty

    def fetch(self, p):
        self.fetched.append(p.id)

    def manifest(self, p, sha):
        return self.manifests.get((p.id, sha), self.manifests.get(p.id, manifest(p.id)))

    def changed(self, p, old, new):
        if self.diff_error:
            raise jobs.StepFailed("git diff failed")
        return self.diffs.get((p.id, new), ["app.py"])

    def commits(self, p, old, new, limit):
        return [new]                                             # the real walk is tested on a real repository

    def contains(self, p, new, old):
        return old <= new                                        # OLD, NEW, NEWER


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace()
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    w.tmp = tmp_path
    w.p = registry.parse_line(LINE.format(id="sample"), 1)
    w.projects = {"sample": w.p}
    status.write(w.p, running=OLD, previous=None, result="deployed")
    w.heads = {"sample": OLD}
    w.head_errors = set()
    w.t = [T0]
    w.gh, w.checkout = GitHub(), Checkout()
    w.deploys, w.outcomes, w.hook = [], {}, None
    w.env = {"GITHUB_TOKEN": TOKEN}

    def remote_head(p):
        if p.id in w.head_errors:
            raise RuntimeError("git ls-remote failed")
        return w.heads[p.id]

    def deploy(p, sha):
        w.deploys.append((p.id, sha))
        if w.hook:
            w.hook()
        out = w.outcomes.get(sha, Outcome.DEPLOYED)
        st = status.read(p)
        if out is Outcome.DEPLOYED:
            status.write(p, running=sha, previous=st["running"], result="deployed", target=None,
                         failed_sha=None, failed_step=None, commits=2, log=LOG)
        else:
            running = None if out is Outcome.ROLLBACK_FAILED else st["running"]
            step = "restore" if out is Outcome.ROLLBACK_FAILED else (
                "build" if out is Outcome.FAILED_BEFORE_SWITCH else "verify")
            status.write(p, running=running, result=out.value, target=None, failed_sha=sha,
                         failed_step=step, bad=st["bad"] + [sha], log=LOG)
        return out

    w.remote_head, w.deploy = remote_head, deploy
    w.now = lambda: w.t[0]
    w.advance = lambda s: w.t.__setitem__(0, w.t[0] + s)

    def ci(sha, kind):
        w.gh.runs[sha] = CI[kind]

    w.ci = ci

    def run(**over):
        kw = dict(remote_head=w.remote_head, deploy=w.deploy, fetch=w.gh, now=w.now, checkout=w.checkout)
        kw.update(over)
        return poll.run_once(w.projects, w.env, **kw)

    w.run = run
    w.status = lambda p=None: status.read(p or w.p)
    w.pstate = lambda p=None: jobs.StateStore(p or w.p).load()
    return w


def kinds(events):
    return [(e.kind, e.project, e.fields.get("reason")) for e in events]


# ---------------------------------------------------------------- decide

@pytest.mark.parametrize("head, bad, hold, want", [
    (OLD, [], None, "skip_current"),
    (OLD, [OLD], {"x": 1}, "skip_current"),
    (NEW, [NEW], None, "skip_bad"),
    (NEW, [NEW], {"x": 1}, "skip_bad"),
    (NEW, [OLD], {"x": 1}, "skip_held"),
    (NEW, [OLD], None, "consider"),
    (NEW, [], None, "consider"),
])
def test_decide(world, head, bad, hold, want):
    st = {"running": OLD, "bad": bad}
    assert poll.decide(world.p, head, st, hold) == want


# ---------------------------------------------------------------- the common paths

def test_current_head_does_nothing(world):
    assert world.run() == []
    assert world.gh.calls == [] and world.checkout.fetched == [] and world.deploys == []
    assert world.status() == status.read(world.p) and world.status()["target"] is None


def test_new_green_head_is_deployed(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    events = world.run()
    assert world.deploys == [("sample", NEW)]
    assert events == [Event("deployed", "sample", {"sha": NEW, "previous": OLD, "log": LOG, "commits": 2})]
    assert world.checkout.fetched == ["sample"]
    assert world.status()["running"] == NEW and world.status()["waiting"] is None
    assert set(world.gh.tokens) == {TOKEN}                       # the token went to the fetch only
    assert world.pstate().get("target_seen") is None


def test_the_required_checks_come_from_the_registry(world):
    world.p = dataclasses.replace(world.p, checks=("container",))
    world.projects = {"sample": world.p}
    world.heads["sample"] = NEW
    world.ci(NEW, "green")                                       # only "test" ran
    assert world.run() == [] and world.deploys == []
    assert world.status()["waiting"]["reason"] == "ci_missing"


def test_bad_sha_is_never_retried(world):
    status.write(world.p, bad=[NEW], result="rolled_back", failed_sha=NEW, failed_step="verify")
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    for _ in range(3):
        assert world.run() == []
    assert world.deploys == [] and world.gh.calls == []
    # a newer green commit is deployed
    world.heads["sample"] = NEWER
    world.ci(NEWER, "green")
    assert [e.kind for e in world.run()] == ["deployed"] and world.deploys == [("sample", NEWER)]


def test_held_project_is_checked_and_reported_but_not_deployed(world):
    holds.set(world.p, "vendor outage", "cli", now=lambda: "2026-12-03T09:00:00Z")
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    events = world.run()
    assert status.read(world.p)["target"] == NEW and world.deploys == []
    assert events == [Event("held", "sample", {"sha": NEW, "reason": "vendor outage", "by": "cli", "pr": None})]
    assert world.checkout.fetched == ["sample"]                  # once, to find the candidate
    assert world.run() == []                                     # reported once per head
    assert world.checkout.fetched == ["sample"]
    world.heads["sample"] = NEWER
    world.ci(NEWER, "green")
    assert [e.kind for e in world.run()] == ["held"]
    holds.clear(world.p)                                         # released: the next run deploys the newest
    assert [e.kind for e in world.run()] == ["deployed"] and world.deploys == [("sample", NEWER)]


def test_held_project_with_red_ci_reports_why_not_held(world):
    holds.set(world.p, "x", "cli")
    world.heads["sample"] = NEW
    world.ci(NEW, "failed")
    assert world.run() == [] and world.status()["waiting"]["reason"] == "ci_failed"


def test_hold_label_sets_a_hold_naming_the_pr_and_emits_held(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.pulls[NEW] = [{"number": 12, "labels": [{"name": "hold-deploy"}]}]
    events = world.run()
    h = holds.get(world.p)
    assert (h["by"], h["pr"]) == ("label", 12) and "12" in h["reason"]
    assert status.read(world.p)["hold"] == h
    assert events == [Event("held", "sample", {"sha": NEW, "reason": h["reason"], "by": "label", "pr": 12})]
    assert world.deploys == []
    assert world.run() == [] and world.deploys == []             # and it stays held when the label goes
    world.gh.pulls[NEW] = []
    assert world.run() == [] and world.deploys == []


def test_an_existing_hold_is_not_replaced_by_a_label(world):
    holds.set(world.p, "by hand", "cli")
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.pulls[NEW] = [{"number": 12, "labels": [{"name": "hold-deploy"}]}]
    world.run()
    assert holds.get(world.p)["by"] == "cli" and holds.get(world.p)["reason"] == "by hand"


def test_unknown_label_answer_is_a_wait_not_a_deploy(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    real = world.gh

    def fetch(url, token):
        return (500, None) if "/pulls" in url else real(url, token)

    assert world.run(fetch=fetch) == [] and world.deploys == []
    assert world.pstate().get("down_since")


# ---------------------------------------------------------------- CI states

def test_pending_ci_waits_and_reports_after_two_hours(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "pending")
    assert world.run() == [] and world.deploys == []
    assert world.status()["waiting"] is None and world.status()["target"] == NEW
    world.advance(2 * HOUR - 1)
    assert world.run() == [] and world.status()["waiting"] is None
    world.advance(2)
    events = world.run()
    w = world.status()["waiting"]
    assert w["reason"] == "ci_pending" and w["since"] == "2026-12-03T10:00:00Z"
    assert kinds(events) == [("stuck", "sample", "ci_pending")]
    assert world.run() == []                                     # once per 24 hours
    world.advance(DAY)
    assert kinds(world.run()) == [("stuck", "sample", "ci_pending")]
    assert world.deploys == []
    world.ci(NEW, "green")                                       # it finishes: deployed, waiting gone
    assert [e.kind for e in world.run()] == ["deployed"] and world.status()["waiting"] is None


def test_missing_ci_reports_waiting_at_once_and_never_deploys(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "missing")
    assert world.run() == []
    assert world.status()["waiting"]["reason"] == "ci_missing" and world.deploys == []
    world.advance(2 * HOUR + 1)
    assert kinds(world.run()) == [("stuck", "sample", "ci_missing")] and world.deploys == []


def test_failed_ci_is_skipped_quietly(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "failed")
    world.advance(5 * DAY)
    assert world.run() == [] and world.run() == []
    assert world.status()["waiting"]["reason"] == "ci_failed" and world.deploys == []


@pytest.mark.parametrize("code", [0, 403, 429, 500, 502])
def test_unknown_ci_is_treated_as_wait(world, code):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.status = code
    assert world.run() == [] and world.deploys == [] and world.status()["waiting"] is None
    assert world.status()["target"] == NEW


def test_github_unreachable_for_over_an_hour_emits_stuck_once_per_day(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.status = 503
    assert world.run() == []
    world.advance(HOUR - 1)
    assert world.run() == []
    world.advance(2)
    events = world.run()
    assert kinds(events) == [("stuck", "sample", "github_unreachable")] and "503" in events[0].fields["detail"]
    assert world.run() == []
    world.advance(DAY)
    assert len(world.run()) == 1
    world.gh.status = 200                                        # it comes back: the clock resets
    assert [e.kind for e in world.run()] == ["deployed"]
    assert "down_since" not in world.pstate()


@pytest.mark.parametrize("where", ["check-runs", "/pulls"])
def test_the_second_run_without_an_answer_says_what_it_waits_for(world, where):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    real, code = world.gh, [403]

    def fetch(url, token):
        return (code[0], None) if where in url and code[0] != 200 else real(url, token)

    assert world.run(fetch=fetch) == [] and world.status()["waiting"] is None      # one miss says nothing
    world.advance(300)
    assert world.run(fetch=fetch) == []
    want = {"reason": "github_unreachable", "since": "2026-12-03T10:00:00Z"}
    assert world.status()["waiting"] == want
    world.advance(300)
    assert world.run(fetch=fetch) == [] and world.status()["waiting"] == want
    code[0] = 200
    assert [e.kind for e in world.run(fetch=fetch)] == ["deployed"] and world.status()["waiting"] is None


def test_a_label_question_that_stays_unanswered_raises_the_alarm_too(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")                                       # GitHub answers this one every time
    real = world.gh

    def fetch(url, token):
        return (500, None) if "/pulls" in url else real(url, token)

    assert world.run(fetch=fetch) == []
    world.advance(HOUR + 1)
    assert kinds(world.run(fetch=fetch)) == [("stuck", "sample", "github_unreachable")] and world.deploys == []
    assert [e.kind for e in world.run()] == ["deployed"] and "down_since" not in world.pstate()


def test_a_dry_run_records_no_wait(world):
    world.heads["sample"] = NEW
    world.gh.status = 403
    world.run()
    world.advance(300)
    before = world.status()
    world.run(dry_run=True)
    assert world.status() == before


def test_a_refusal_by_github_names_the_request_limit(world, caplog):
    caplog.set_level("INFO")
    world.heads["sample"] = NEW
    for code in (403, 429):
        world.gh.status = code
        world.run()
        assert f"HTTP {code}" in caplog.text and "request limit" in caplog.text
        caplog.clear()
    world.gh.status = 503
    world.run()
    assert "HTTP 503" in caplog.text and "request limit" not in caplog.text


def test_a_remote_that_does_not_answer_counts_the_same_way(world):
    world.head_errors = {"sample"}
    assert world.run() == []
    world.advance(HOUR + 1)
    assert kinds(world.run()) == [("stuck", "sample", "github_unreachable")]
    assert world.deploys == []


def test_a_head_that_is_not_a_commit_is_not_deployed(world):
    for bad in ("main", "", None, "A" * 40):
        world.heads["sample"] = bad
        assert world.run() == []
    assert world.deploys == [] and world.gh.calls == []


# ---------------------------------------------------------------- ignore_paths

def _ignoring(world, files, extra='ignore_paths = ["docs", "README.md"]'):
    world.checkout.manifests["sample"] = manifest(extra=extra)
    world.checkout.diffs[("sample", NEW)] = files
    world.heads["sample"] = NEW
    world.ci(NEW, "green")


def test_ignore_paths_counts_as_current(world):
    _ignoring(world, ["docs/a.md", "docs/deep/b.md", "README.md"])
    assert world.run() == [] and world.deploys == []
    s = world.status()
    assert (s["running"], s["result"], s["target"], s["waiting"]) == (OLD, "current", None, None)
    assert world.gh.calls == []                                  # decided without asking for CI
    assert world.run() == [] and world.gh.calls == []            # remembered: the same head costs nothing
    assert world.checkout.fetched == ["sample"]
    world.heads["sample"] = NEWER                                # a later real change deploys, and the
    world.ci(NEWER, "green")                                     # diff is against what is running
    world.checkout.diffs[("sample", NEWER)] = ["docs/c.md", "app.py"]
    assert [e.kind for e in world.run()] == ["deployed"] and world.deploys == [("sample", NEWER)]


def test_ignore_paths_does_not_hide_a_mixed_change(world):
    _ignoring(world, ["docs/a.md", "app.py"])
    assert [e.kind for e in world.run()] == ["deployed"]


@pytest.mark.parametrize("files", [["docsx/a.md"], ["README.md.bak"], ["a/docs/x"], ["docs"] + ["src/x"]])
def test_ignore_paths_match_whole_path_components(world, files):
    _ignoring(world, files)
    assert [e.kind for e in world.run()] == ["deployed"]


def test_without_ignore_paths_every_change_deploys(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.diffs[("sample", NEW)] = ["docs/a.md"]
    assert [e.kind for e in world.run()] == ["deployed"]


def test_a_diff_that_cannot_be_read_deploys(world):
    _ignoring(world, ["docs/a.md"])
    world.checkout.diff_error = True
    assert [e.kind for e in world.run()] == ["deployed"]


# ---------------------------------------------------------------- what is judged before CI

def test_a_second_poll_on_a_pending_head_makes_no_fetch(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "pending")
    world.run()
    assert world.checkout.fetched == ["sample"] and len(world.gh.calls) == 1
    world.run()
    assert world.checkout.fetched == ["sample"] and len(world.gh.calls) == 2
    world.ci(NEW, "green")
    assert [e.kind for e in world.run()] == ["deployed"] and world.checkout.fetched == ["sample"]


def test_without_ignore_paths_the_history_is_never_read(world, monkeypatch):
    for name in ("changed", "commits", "contains"):
        monkeypatch.setattr(world.checkout, name, lambda *a: pytest.fail("read the history"))
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    assert [e.kind for e in world.run()] == ["deployed"]


@pytest.mark.parametrize("kind, reason", [("pending", None), ("missing", "ci_missing"), ("failed", "ci_failed")])
def test_without_ignore_paths_the_pins_are_checked_only_once_ci_is_green(world, kind, reason):
    world.heads["sample"] = NEW
    world.ci(NEW, kind)
    world.checkout.manifests["sample"] = manifest(user="intruder")
    assert world.run() == []
    assert (world.status()["waiting"] or {}).get("reason") == reason


@pytest.mark.parametrize("text", [None, "not = [valid", manifest(user="intruder", extra='ignore_paths = ["docs"]')])
def test_an_unusable_manifest_is_reported_without_waiting_for_ci(world, text):
    """The head may be a data commit that never gets CI, so `ci_missing` would hide the cause."""
    world.heads["sample"] = NEW
    world.checkout.manifests["sample"] = text
    assert kinds(world.run()) == [("stuck", "sample", "needs_registry_edit")]
    s = world.status()
    assert s["waiting"]["reason"] == "needs_registry_edit" and s["target"] == NEW and world.gh.calls == []
    world.ci(NEW, "green")
    assert world.run() == [] and world.deploys == []             # green CI does not get it past the check


@pytest.mark.parametrize("problem", ["dirty", "manifest"])
def test_a_held_project_reports_the_hold_and_not_the_checkout(world, problem):
    holds.set(world.p, "vendor outage", "cli")
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    if problem == "dirty":
        world.checkout.is_dirty = True
    else:
        world.checkout.manifests["sample"] = "not = [valid"
    assert kinds(world.run()) == [("held", "sample", "vendor outage")]
    holds.clear(world.p)
    want = {"dirty": "dirty_checkout", "manifest": "needs_registry_edit"}[problem]
    assert kinds(world.run()) == [("stuck", "sample", want)] and world.deploys == []


def test_a_checkout_that_turns_dirty_while_ci_runs_is_not_deployed(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "pending")
    world.run()
    world.checkout.is_dirty = True
    world.ci(NEW, "green")
    assert kinds(world.run()) == [("stuck", "sample", "dirty_checkout")] and world.deploys == []


def test_a_failed_fetch_waits_and_is_reported_after_an_hour(world, monkeypatch):
    def fail(p):
        raise jobs.StepFailed("no route")

    monkeypatch.setattr(world.checkout, "fetch", fail)
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    assert world.run() == [] and world.deploys == [] and world.gh.calls == []
    world.advance(HOUR + 1)
    assert kinds(world.run()) == [("stuck", "sample", "github_unreachable")] and world.deploys == []


# ---------------------------------------------------------------- newest head, overlap

def test_only_the_newest_head_is_considered(world):
    world.heads["sample"] = NEWER                                # NEW came and went between runs
    world.ci(NEW, "green")
    world.ci(NEWER, "green")
    world.run()
    assert world.deploys == [("sample", NEWER)]
    assert not any(NEW in url for url in world.gh.calls)


def test_second_run_exits_quietly_while_the_first_holds_the_lock(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    nested = []

    def during():                                                # cron fires mid-deploy; two merges land
        nested.append(world.run())
        world.heads["sample"] = NEWER
        world.ci(NEWER, "green")

    world.hook = during
    first = world.run()
    assert nested == [[]] and [e.kind for e in first] == ["deployed"]
    assert world.deploys == [("sample", NEW)]                    # the nested run did nothing
    assert [e.kind for e in world.run()] == ["deployed"]         # the next run: the newest only
    assert world.deploys == [("sample", NEW), ("sample", NEWER)]
    assert world.status()["running"] == NEWER


def test_the_lock_is_free_again_after_a_run_and_after_a_crash(world):
    world.run()
    lock = jobs.FileLock(os.path.join(jobs.STATE_DIR, "build.lock"))
    assert lock.acquire() and open(lock.path).read() == ""       # nothing stale left in it
    lock.release()
    world.heads["sample"] = NEW
    world.ci(NEW, "green")

    def boom(p, sha):
        raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        world.run(deploy=boom)
    assert lock.acquire()
    lock.release()


def _hold_lock(world, started, pid=None):
    lock = jobs.FileLock(os.path.join(jobs.STATE_DIR, "build.lock"))
    assert lock.acquire()
    os.write(lock.fd, json.dumps({"pid": pid or os.getpid(), "started": started}).encode())
    return lock


def test_lock_older_than_thirty_minutes_emits_stuck(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    lock = _hold_lock(world, T0 - 31 * 60)
    try:
        events = world.run()
        assert kinds(events) == [("stuck", None, "lock_held")] and "31 minutes" in events[0].fields["detail"]
        assert world.deploys == [] and world.gh.calls == []
        assert not os.path.exists(os.path.join(status.STATUS_DIR, "heartbeat.json"))
        assert world.run() == []                                 # once per day
    finally:
        lock.release()


def test_a_younger_lock_or_one_with_no_live_owner_is_quiet(world):
    lock = _hold_lock(world, T0 - 29 * 60)
    try:
        assert world.run() == []
    finally:
        lock.release()
    lock = _hold_lock(world, T0 - 5 * DAY, pid=2 ** 22 + 12345)  # a record from a run that is gone
    try:
        assert world.run() == []
    finally:
        lock.release()
    lock = jobs.FileLock(os.path.join(jobs.STATE_DIR, "build.lock"))   # a button job writes no record
    assert lock.acquire()
    try:
        assert world.run() == []
    finally:
        lock.release()


# ---------------------------------------------------------------- failures of the deploy

@pytest.mark.parametrize("outcome, step", [(Outcome.ROLLED_BACK, "verify"), (Outcome.FAILED_BEFORE_SWITCH, "build")])
def test_a_failed_deploy_is_reported_and_marked_bad(world, outcome, step):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.outcomes[NEW] = outcome
    events = world.run()
    assert events == [Event(outcome.value, "sample", {"sha": NEW, "previous": OLD, "log": LOG, "step": step})]
    assert NEW in world.status()["bad"] and holds.get(world.p) is None
    assert world.run() == [] and len(world.deploys) == 1         # and it is not retried


def test_rollback_failed_sets_a_hold_by_cli_with_the_reason(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.outcomes[NEW] = Outcome.ROLLBACK_FAILED
    events = world.run()
    assert [e.kind for e in events] == ["rollback_failed"] and events[0].fields["step"] == "restore"
    h = holds.get(world.p)
    assert h["by"] == "cli" and NEW[:7] in h["reason"] and "restore" in h["reason"] and "release" in h["reason"]
    assert status.read(world.p)["hold"] == h
    assert json.load(open(os.path.join(status.STATUS_DIR, "heartbeat.json")))["ok"] is False


def test_a_refused_deploy_is_stuck_not_bad(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")

    def refuse(p, sha):
        raise jobs.StepFailed("/opt/sample/current points at nothing,\nbut the state file says x")

    events = world.run(deploy=refuse)
    assert kinds(events) == [("stuck", "sample", "deploy_refused")]
    assert "\n" not in events[0].fields["detail"] and world.status()["bad"] == []
    assert world.run(deploy=refuse) == []                        # once per day, not every 5 minutes


def test_a_deploy_that_finds_the_project_busy_is_skipped_quietly(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")

    def busy(p, sha):
        raise jobs.Busy("sample already has a job running")

    assert world.run(deploy=busy) == []
    assert [e.kind for e in world.run()] == ["deployed"]


# ---------------------------------------------------------------- many projects, odd states

def _second(world):
    p2 = registry.parse_line(LINE.format(id="other"), 2)
    status.write(p2, running=OLD, result="deployed")
    world.projects = {"sample": world.p, "other": p2}
    world.heads["other"] = OLD
    return p2


def test_one_project_failing_does_not_stop_the_others(world):
    p2 = _second(world)
    world.head_errors = {"sample"}
    world.heads["other"] = NEW
    world.ci(NEW, "green")
    events = world.run()
    assert world.deploys == [("other", NEW)] and [(e.kind, e.project) for e in events] == [("deployed", "other")]
    assert status.read(p2)["running"] == NEW


def test_an_unexpected_error_in_one_project_is_reported_and_the_rest_carry_on(world):
    _second(world)
    world.heads["sample"], world.heads["other"] = NEW, NEW
    world.ci(NEW, "green")
    world.checkout.dirty = lambda p: 1 // 0 if p.id == "sample" else False
    events = world.run()
    assert [(e.kind, e.project) for e in events] == [("stuck", "sample"), ("deployed", "other")]
    assert events[0].fields["reason"] == "internal_error" and "ZeroDivisionError" in events[0].fields["detail"]


def test_unadopted_release_project_is_skipped(world):
    p2 = _second(world)
    status.write(p2, running=None)
    world.heads["other"] = NEW
    seen = []
    world.run(remote_head=lambda p: seen.append(p.id) or OLD)
    assert seen == ["sample"] and world.deploys == []


def test_a_recipe_project_is_not_polled(world):
    recipe = registry.parse_line('r name=R src=/srv/apps/r recipe=copy files=a service=r dest=/opt/r', 3)
    world.projects = {"r": recipe}
    seen = []
    assert world.run(remote_head=lambda p: seen.append(p.id) or NEW) == [] and seen == []


def test_dirty_checkout_emits_stuck_and_skips(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.is_dirty = True
    assert kinds(world.run()) == [("stuck", "sample", "dirty_checkout")]
    assert world.deploys == [] and world.checkout.fetched == []
    world.checkout.is_dirty = False
    assert [e.kind for e in world.run()] == ["deployed"]


def test_rejected_token_emits_stuck_naming_the_token_not_its_value(world, caplog):
    caplog.set_level("DEBUG")
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.status = 401
    events = world.run()
    assert kinds(events) == [("stuck", None, "token_rejected")]
    assert "GITHUB_TOKEN" in events[0].fields["detail"] and "401" in events[0].fields["detail"]
    assert world.deploys == []
    assert world.status()["waiting"]["reason"] == "token_rejected"
    assert world.run() == []                                     # once per day
    blob = repr(events) + caplog.text + open(world.p and os.path.join(status.STATUS_DIR, "sample.json")).read()
    for root, _d, names in os.walk(world.tmp):                   # and nowhere on disk
        for n in names:
            blob += open(os.path.join(root, n), errors="replace").read()
    assert TOKEN not in blob and "ghp_" not in blob


def test_manifest_outside_pins_sets_waiting_and_emits_stuck(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.manifests["sample"] = manifest(user="intruder")
    events = world.run()
    assert kinds(events) == [("stuck", "sample", "needs_registry_edit")]
    assert "intruder" in events[0].fields["detail"]
    assert world.status()["waiting"]["reason"] == "needs_registry_edit" and world.deploys == []
    assert world.run() == []
    world.checkout.manifests["sample"] = manifest()              # the registry (or repo) is fixed
    assert [e.kind for e in world.run()] == ["deployed"] and world.status()["waiting"] is None


@pytest.mark.parametrize("text", ["not = [valid", 'schema = 2\n', "\x00" * 10, None])
def test_an_invalid_or_missing_manifest_is_waiting_needs_registry_edit(world, text):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.manifests[("sample", NEW)] = text
    events = world.run()
    assert kinds(events) == [("stuck", "sample", "needs_registry_edit")]
    assert "\n" not in events[0].fields["detail"] and len(events[0].fields["detail"]) <= 200
    assert world.status()["waiting"]["reason"] == "needs_registry_edit" and world.deploys == []


def test_stale_hold_event_after_three_days_only_when_behind(world):
    holds.set(world.p, "vendor outage", "cli", now=lambda: "2026-11-30T10:00:00Z")      # exactly 3 days
    assert world.run() == []                                     # not behind: head is what runs
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.t[0] = T0 - 1
    assert [e.kind for e in world.run()] == ["held"]             # 2 days 23:59:59, no reminder yet
    world.t[0] = T0
    events = world.run()
    assert kinds(events) == [("stale_hold", "sample", "vendor outage")]
    assert events[0].fields["since"] == "2026-11-30T10:00:00Z" and events[0].fields["sha"] == NEW
    assert world.run() == []
    world.advance(DAY)
    assert [e.kind for e in world.run()] == ["stale_hold"]
    status.write(world.p, bad=[NEW])                             # a bad head is not "behind"
    world.advance(DAY)
    assert world.run() == []


def test_heartbeat_is_written_at_the_end_of_every_run(world):
    path = os.path.join(status.STATUS_DIR, "heartbeat.json")
    world.run()
    hb = json.load(open(path))
    assert hb["ok"] is True and hb["problems"] == [] and hb["schema"] == 1
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.is_dirty = True
    world.run()
    hb = json.load(open(path))
    assert hb["ok"] is False and hb["problems"] == ["sample:dirty_checkout"]


def test_registry_summary_is_written_with_every_run(world):
    path = os.path.join(status.STATUS_DIR, "registry.json")
    world.run()
    summary = json.load(open(path))
    assert [(x["id"], x["mode"], x["adopted"]) for x in summary["projects"]] == [("sample", "release", True)]


# ---------------------------------------------------------------- dry run

def test_dry_run_writes_and_deploys_nothing(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    before = open(os.path.join(status.STATUS_DIR, "sample.json")).read()
    events = world.run(dry_run=True)
    assert events == [Event("would_deploy", "sample", {"sha": NEW, "previous": OLD})]
    assert world.deploys == [] and open(os.path.join(status.STATUS_DIR, "sample.json")).read() == before
    assert not os.path.exists(os.path.join(status.STATUS_DIR, "heartbeat.json"))
    assert not os.path.exists(os.path.join(status.STATUS_DIR, "registry.json"))
    assert not os.path.exists(os.path.join(jobs.STATE_DIR, "poll.json"))
    assert "target_seen" not in world.pstate()


def test_dry_run_with_a_label_does_not_set_the_hold(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.pulls[NEW] = [{"number": 7, "labels": [{"name": "hold-deploy"}]}]
    events = world.run(dry_run=True)
    assert [e.kind for e in events] == ["held"] and events[0].fields["pr"] == 7
    assert holds.get(world.p) is None


# ---------------------------------------------------------------- the CLI

def test_cli_poll_passes_the_real_collaborators_and_dry_run(world, monkeypatch, capsys):
    got = {}

    def fake_run_once(projects, env, **kw):
        got.update(projects=projects, env=env, **kw)
        return [Event("stuck", None, {"reason": "x", "detail": "y"})]

    monkeypatch.setattr(poll, "run_once", fake_run_once)
    monkeypatch.setattr(cli.registry, "load", lambda path: world.projects)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "ENV_FILE", str(world.tmp / "missing.env"))
    assert cli.main(["poll", "--dry-run"]) == 0
    assert got["projects"] is world.projects and got["dry_run"] is True and got["env"] == {}
    assert got["remote_head"] is poll.git_remote_head and got["deploy"] is poll.run_deploy
    assert got["fetch"] is github.http_fetch
    assert "stuck - " in capsys.readouterr().out
    (world.tmp / "e.env").write_text(f"GITHUB_TOKEN={TOKEN}\n")
    monkeypatch.setattr(cli, "ENV_FILE", str(world.tmp / "e.env"))
    assert cli.main(["poll"]) == 0 and got["dry_run"] is False and got["env"]["GITHUB_TOKEN"] == TOKEN


def test_cli_poll_refuses_to_run_as_root(world, monkeypatch):
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    assert cli.main(["poll"]) == 2


# ---------------------------------------------------------------- judge: a deploy asked for over MQTT

def judge(world, **over):
    kw = dict(remote_head=world.remote_head, fetch=world.gh, now=world.now, checkout=world.checkout)
    kw.update(over)
    return poll.judge(world.p, world.env, **kw)


def test_judge_names_the_commit_the_poll_would_deploy_and_changes_nothing(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    before = world.status(), world.pstate()
    assert judge(world) == (NEW, "")
    assert (world.status(), world.pstate()) == before and world.deploys == []
    assert not os.path.exists(poll._poll_json())                 # no event is counted as sent
    assert [e.kind for e in world.run()] == ["deployed"]         # the poll itself is not affected


def test_judge_has_nothing_to_say_against_what_already_runs(world):
    assert judge(world) == (OLD, "") and world.gh.calls == []


def test_judge_takes_a_head_that_changes_only_ignored_paths_as_what_runs(world):
    world.checkout.manifests["sample"] = manifest(extra='ignore_paths = ["docs"]')
    world.checkout.diffs["sample", NEW] = ["docs/a.md"]
    world.heads["sample"] = NEW
    assert judge(world) == (OLD, "")


@pytest.mark.parametrize("kind, why", [
    ("failed", "CI failed"), ("pending", "CI pending"), ("missing", "CI missing")])
def test_judge_refuses_a_commit_that_is_not_green(world, kind, why):
    world.heads["sample"] = NEW
    world.ci(NEW, kind)
    sha, reason = judge(world)
    assert sha is None and why in reason and NEW[:7] in reason


def test_judge_refuses_a_held_project_without_asking_github(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    holds.set(world.p, "vendor outage", "cli")
    sha, reason = judge(world)
    assert sha is None and "held" in reason and "vendor outage" in reason
    assert world.gh.calls == []


def test_judge_refuses_a_bad_commit(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    status.write(world.p, bad=[NEW])
    sha, reason = judge(world)
    assert sha is None and "marked bad" in reason


def test_judge_refuses_a_labelled_pull_request_and_leaves_the_hold_to_the_poll(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.gh.pulls[NEW] = [{"number": 7, "labels": [{"name": "hold-deploy"}]}]
    sha, reason = judge(world)
    assert sha is None and "hold-deploy" in reason
    assert holds.get(world.p) is None


def test_judge_refuses_when_github_or_the_remote_does_not_answer(world):
    world.heads["sample"] = NEW
    world.gh.status = 503
    sha, reason = judge(world)
    assert sha is None and "no usable answer" in reason
    world.head_errors.add("sample")
    sha, reason = judge(world)
    assert sha is None and "no usable answer" in reason


def test_judge_names_the_token_when_github_rejects_it(world):
    world.heads["sample"] = NEW
    world.gh.status = 401
    sha, reason = judge(world)
    assert sha is None and "GITHUB_TOKEN" in reason and TOKEN not in reason


def test_judge_refuses_a_manifest_outside_the_pins_a_dirty_checkout_and_an_unadopted_project(world):
    world.heads["sample"] = NEW
    world.ci(NEW, "green")
    world.checkout.manifests["sample"] = manifest(user="other")
    assert judge(world)[0] is None and "registry pins" in judge(world)[1]
    del world.checkout.manifests["sample"]
    world.checkout.is_dirty = True
    assert judge(world)[0] is None and "local changes" in judge(world)[1]
    world.checkout.is_dirty = False
    status.write(world.p, running=None)
    assert judge(world)[0] is None and "not adopted" in judge(world)[1]


# ---------------------------------------------------------------- the real collaborators

def _git(cwd, *args):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def repo(world):
    origin, work, clone = (world.tmp / n for n in ("origin.git", "work", "clone"))
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "deploy").mkdir()
    (work / "deploy" / "app.toml").write_text(manifest())
    (work / "app.py").write_text("one\n")
    (work / "docs").mkdir()
    (work / "docs" / "a.md").write_text("a\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "A")
    a = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(origin), "main")
    subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True)
    p = dataclasses.replace(world.p, src=str(clone))
    return types.SimpleNamespace(origin=origin, work=work, clone=clone, p=p, a=a,
                                 commit=lambda m: (_git(work, "add", "-A"), _git(work, "commit", "-q", "-m", m),
                                                   _git(work, "push", "-q", str(origin), "main"),
                                                   _git(work, "rev-parse", "HEAD"))[-1])


class Spy(poll.Checkout):
    """The real git reads, counting the fetches."""

    def __init__(self):
        self.fetches = 0

    def fetch(self, p):
        self.fetches += 1
        super().fetch(p)


@pytest.fixture
def app(world, repo, monkeypatch):
    """A real repository whose manifest ignores `data`, adopted at its first commit. `code` and
    `data` push one commit each and return its SHA."""
    clock = [1_796_000_000]

    def commit(msg, *files, push=True, text=None):
        clock[0] += 60                                           # an order that does not depend on the test's speed
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"{clock[0]} +0000")
        for f in files:
            path = repo.work / f
            path.parent.mkdir(exist_ok=True)
            path.write_text(text or msg)
        _git(repo.work, "add", "-A")
        _git(repo.work, "commit", "-q", "--allow-empty", "-m", msg)
        if push:
            a.push()
        return _git(repo.work, "rev-parse", "HEAD")

    def merge(branch, *args):
        clock[0] += 60
        monkeypatch.setenv("GIT_COMMITTER_DATE", f"{clock[0]} +0000")
        _git(repo.work, "merge", "-q", "--no-ff", "-m", f"merge {branch}", *args, branch)
        a.push()
        return _git(repo.work, "rev-parse", "HEAD")

    def run(**over):
        return world.run(checkout=a.co, remote_head=poll.git_remote_head, **over)

    def asked():
        """The commits GitHub was asked about, in order, each named once."""
        return list(dict.fromkeys(re.search(r"/commits/([0-9a-f]{40})/", u).group(1) for u in world.gh.calls))

    a = types.SimpleNamespace(commit=commit, merge=merge, run=run, asked=asked, co=Spy(), n=0)
    a.git = lambda *args: _git(repo.work, *args)
    a.push = lambda: _git(repo.work, "push", "-q", "--force", str(repo.origin), "HEAD:main")
    a.code = lambda msg, **kw: commit(msg, "app.py", **kw)

    def data(**kw):
        a.n += 1
        return commit(f"data {a.n}", "data/log.json", **kw)

    a.data = data
    world.p = repo.p
    world.projects = {"sample": repo.p}
    a.base = commit("manifest", "deploy/app.toml", text=manifest(extra='ignore_paths = ["data"]'))
    a.runs = lambda sha: (poll.Checkout().fetch(world.p), status.write(world.p, running=sha))
    a.runs(a.base)                                               # what runs was fetched once, to deploy it
    return a


def test_code_below_data_commits_is_deployed_and_the_next_polls_settle(world, app):
    a = app.code("A")
    world.ci(a, "green")
    app.data()
    head = app.data()
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("deployed", a)]
    assert world.deploys == [("sample", a)] and app.asked() == [a]
    calls = len(world.gh.calls)
    assert app.run() == []                                       # the head is still not what runs
    s = world.status()
    assert (s["running"], s["result"], s["target"], s["waiting"]) == (a, "current", None, None)
    fetches, before = app.co.fetches, open(status._path(world.p)).read()
    for _ in range(3):
        assert app.run() == []
    assert app.co.fetches == fetches and open(status._path(world.p)).read() == before
    app.data()                                                   # and data after that is `current` too
    assert app.run() == [] and world.status()["running"] == a
    assert world.deploys == [("sample", a)] and len(world.gh.calls) == calls
    assert poll.git_remote_head(world.p) != head


def test_only_data_since_the_running_commit_is_current_without_a_ci_call(world, app):
    status.write(world.p, target="d" * 40, waiting={"reason": "ci_missing", "since": "2026-12-03T09:00:00Z"})
    app.data()
    app.data()
    assert app.run() == [] and world.gh.calls == [] and world.deploys == []
    s = world.status()
    assert (s["running"], s["result"], s["target"], s["waiting"]) == (app.base, "current", None, None)


def test_a_new_data_commit_does_not_restart_the_clock_of_a_pending_candidate(world, app):
    a = app.code("A")
    world.ci(a, "pending")
    assert app.run() == [] and world.status()["target"] == a
    seen = world.pstate()["target_seen"]
    world.advance(HOUR)
    d1 = app.data()
    assert app.run() == [] and world.pstate()["target_seen"] == seen
    world.advance(HOUR + 1)
    d2 = app.data()
    assert kinds(app.run()) == [("stuck", "sample", "ci_pending")]
    s = world.status()
    assert s["target"] == a and s["waiting"] == {"reason": "ci_pending", "since": seen["at"]}
    assert app.asked() == [a, d1, d2] and world.deploys == []
    world.ci(a, "green")
    assert [e.kind for e in app.run()] == ["deployed"] and world.deploys == [("sample", a)]


def test_a_failed_candidate_below_data_is_ci_failed(world, app):
    good = app.code("good")
    a = app.code("A")
    world.ci(good, "green")
    world.ci(a, "failed")
    d = app.data()
    assert app.run() == [] and world.deploys == [] and app.asked() == [a, d]
    assert world.status()["target"] == a and world.status()["waiting"]["reason"] == "ci_failed"


def test_a_candidate_whose_ci_was_cancelled_is_deployed_when_a_later_data_commit_passed(world, app):
    """A second merge cancels the CI run of the first one. The second changes only ignored paths, so
    its run tested the same code."""
    a = app.code("A")
    world.ci(a, "cancelled")
    d = app.data()
    world.ci(d, "pending")
    assert app.run() == [] and world.status()["waiting"]["reason"] == "ci_failed"
    world.ci(d, "green")
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("deployed", a)]
    assert world.deploys == [("sample", a)] and world.status()["waiting"] is None


def test_a_later_data_commit_without_the_candidates_checks_does_not_release_it(world, app):
    a = app.code("A")
    world.ci(a, "failed")
    world.ci(app.data(), "other")
    assert app.run() == [] and world.deploys == []
    assert world.status()["waiting"]["reason"] == "ci_failed"


def test_an_older_code_commit_that_passed_says_nothing_about_the_candidate(world, app):
    world.ci(app.code("good"), "green")
    world.ci(app.data(), "green")
    a = app.code("A")
    world.ci(a, "cancelled")
    d = app.data()
    assert app.run() == [] and world.deploys == [] and app.asked() == [a, d]


def test_only_the_newest_later_commits_are_asked_about(world, app, monkeypatch):
    monkeypatch.setattr(poll, "SAME_CODE_LIMIT", 2)
    a = app.code("A")
    world.ci(a, "cancelled")
    world.ci(app.data(), "green")
    d2, d3 = app.data(), app.data()
    assert app.run() == [] and app.asked() == [a, d3, d2]


def test_a_history_that_cannot_be_read_leaves_the_candidate_to_its_own_ci(world, app, monkeypatch):
    a = app.code("A")
    world.ci(a, "cancelled")
    d = app.data()
    app.run()                                                    # the candidate is remembered now
    world.ci(d, "green")

    def broken(*_a):
        raise jobs.StepFailed("git rev-list failed")

    monkeypatch.setattr(app.co, "commits", broken, raising=False)
    assert app.run() == [] and world.deploys == [] and world.status()["waiting"]["reason"] == "ci_failed"


def test_a_held_project_with_a_cancelled_candidate_stays_held(world, app):
    holds.set(world.p, "vendor outage", "cli")
    a = app.code("A")
    world.ci(a, "cancelled")
    world.ci(app.data(), "green")
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("held", a)] and world.deploys == []


def test_the_hold_label_still_counts_when_a_later_commit_passed_the_checks(world, app):
    a = app.code("A")
    world.ci(a, "cancelled")
    world.gh.pulls[a] = [{"number": 7, "labels": [{"name": "hold-deploy"}]}]
    world.ci(app.data(), "green")
    assert [(e.kind, e.fields["pr"]) for e in app.run()] == [("held", 7)] and world.deploys == []


def test_a_bad_candidate_below_data_is_not_retried_and_nothing_older_is_tried(world, app):
    good = app.code("good")
    a = app.code("A")
    for sha in (good, a, app.data()):
        world.ci(sha, "green")
    status.write(world.p, bad=[a], result="rolled_back", target="d" * 40,
                 waiting={"reason": "ci_missing", "since": "2026-12-03T09:00:00Z"})
    for _ in range(3):
        assert app.run() == []
    assert world.deploys == [] and world.gh.calls == [] and app.co.fetches == 1
    s = world.status()                                           # nothing is left waiting, and it is not `current`
    assert (s["target"], s["waiting"], s["result"]) == (None, None, "rolled_back")


def test_a_deploy_that_fails_below_data_is_not_repeated_by_the_next_data_commit(world, app):
    a = app.code("A")
    world.ci(a, "green")
    world.outcomes[a] = Outcome.ROLLED_BACK
    app.data()
    assert [e.kind for e in app.run()] == ["rolled_back"]
    for _ in range(3):
        app.data()
        assert app.run() == []
    assert world.deploys == [("sample", a)]


def test_a_data_commit_that_failed_by_hand_keeps_its_code_from_being_deployed(world, app):
    """The deploy button takes the head. When that data commit failed or was rolled back by hand, the
    code commit below it is the same code, although only the data commit is on the bad list."""
    a = app.code("A")
    world.ci(a, "green")
    d = app.data()
    status.write(world.p, bad=[d], result="rolled_back")
    assert app.run() == [] and app.co.fetches == 0               # the head itself is bad
    app.data()
    assert app.run() == [] and world.deploys == [] and world.gh.calls == []
    fixed = app.code("fix")                                      # new code is a new candidate
    world.ci(fixed, "green")
    app.data()
    assert [e.kind for e in app.run()] == ["deployed"] and world.deploys == [("sample", fixed)]


def test_the_newer_of_two_code_commits_is_the_candidate(world, app):
    first = app.code("first")
    app.data()
    second = app.code("second")
    app.data()
    for sha in (first, second):
        world.ci(sha, "green")
    app.run()
    assert world.deploys == [("sample", second)] and app.asked() == [second]


def test_a_merge_commit_is_judged_by_what_it_brought_in(world, app):
    app.git("checkout", "-q", "-b", "feature")
    side = app.code("feature", push=False)
    app.git("checkout", "-q", "main")
    app.data()
    m = app.merge("feature")
    app.data()
    for sha in (side, m):
        world.ci(sha, "green")
    app.run()
    assert world.deploys == [("sample", m)] and app.asked() == [m]


def test_commits_that_only_a_merged_branch_has_are_never_the_candidate(world, app):
    a = app.code("A")
    app.git("checkout", "-q", "-b", "side")
    tried = app.commit("try", "extra.py", push=False)
    app.git("rm", "-q", "extra.py")
    undone = app.commit("undo", "data/side.json", push=False)
    app.git("checkout", "-q", "main")
    app.data()
    m = app.merge("side")                                        # brings only data/side.json
    app.data()
    for sha in (a, tried, undone, m):
        world.ci(sha, "green")
    app.run()
    assert world.deploys == [("sample", a)] and app.asked() == [a]


def test_a_commit_with_data_and_code_is_a_candidate(world, app):
    both = app.commit("both", "data/log.json", "app.py")
    world.ci(both, "green")
    app.data()
    app.run()
    assert world.deploys == [("sample", both)]


def test_a_change_and_its_revert_are_current(world, app):
    app.code("change")
    app.git("revert", "--no-edit", "HEAD")
    app.push()
    app.data()
    assert app.run() == [] and world.gh.calls == [] and world.deploys == []
    assert world.status()["result"] == "current"


def test_rewritten_history_judges_the_head_as_before(world, app, repo):
    app.git("reset", "-q", "--hard", repo.a)
    app.commit("manifest again", "deploy/app.toml", text=manifest(extra='ignore_paths = ["data"]'))
    code = app.code("rewritten code")
    head = app.data()
    world.ci(code, "green")
    assert app.run() == [] and world.deploys == []               # the head has no CI, and nothing else is tried
    assert world.status()["waiting"]["reason"] == "ci_missing" and app.asked() == [head]
    fetches = app.co.fetches
    app.run()
    assert app.co.fetches == fetches                             # remembered as well
    world.ci(head, "green")
    assert [e.kind for e in app.run()] == ["deployed"] and world.deploys == [("sample", head)]


def test_a_candidate_without_the_running_commit_is_not_deployed(world, app):
    """What runs came in through a merge that brought only data, so the newest code commit on the
    first-parent line does not contain it: deploying it would drop what is running."""
    app.git("checkout", "-q", "-b", "side")
    app.commit("hotfix", "hotfix.py", push=False)
    app.git("rm", "-q", "hotfix.py")
    running = app.commit("undo", "data/side.json", push=False)
    app.git("checkout", "-q", "main")
    code = app.code("code")
    head = app.merge("side")
    world.ci(code, "green")
    app.runs(running)
    assert app.run() == [] and world.deploys == [] and app.asked() == [head]
    world.ci(head, "green")
    app.run()
    assert world.deploys == [("sample", head)]


def test_a_head_older_than_what_runs_is_not_deployed(world, app):
    old = app.code("old")
    running = app.code("new")
    for sha in (old, running):
        world.ci(sha, "green")
    app.runs(running)
    app.git("reset", "-q", "--hard", old)
    app.push()
    holds.set(world.p, "x", "cli")
    app.run()                                                    # held: only the hold is reported
    holds.clear(world.p)
    events = app.run()
    assert kinds(events) == [("stuck", "sample", "deploy_refused")] and "older" in events[0].fields["detail"]
    assert app.run() == [] and world.deploys == [] and world.status()["target"] is None


def test_the_walk_is_bounded_and_past_it_the_head_is_judged(world, app, monkeypatch, caplog):
    monkeypatch.setattr(poll, "WALK_LIMIT", 3)
    a = app.code("A")
    world.ci(a, "green")
    app.data()
    app.data()
    third = app.data()
    assert app.run() == [] and app.asked() == [third] and world.deploys == []
    assert "no candidate in the newest 3 commits" in caplog.text
    app.git("reset", "-q", "--hard", "HEAD~1")                   # A is the third newest: inside the bound
    app.push()
    app.run()
    assert world.deploys == [("sample", a)]


def test_history_that_cannot_be_read_judges_the_head_and_is_looked_at_again(world, app, monkeypatch):
    a = app.code("A")
    world.ci(a, "green")
    head = app.data()
    with monkeypatch.context() as m:
        m.setattr(app.co, "commits", lambda *args: 1 // 0)
        assert app.run() == [] and app.asked() == [head] and world.deploys == []
    app.run()
    assert world.deploys == [("sample", a)]


def test_a_held_project_with_data_on_top_reports_the_candidate_once(world, app):
    holds.set(world.p, "vendor outage", "cli", now=lambda: "2026-12-03T09:00:00Z")
    app.data()
    assert app.run() == [] and world.status()["target"] is None  # nothing waits behind the hold
    a = app.code("A")
    world.ci(a, "green")
    app.data()
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("held", a)]
    app.data()
    assert app.run() == [] and world.status()["target"] == a     # a data commit is not news
    world.advance(3 * DAY)
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("stale_hold", a)]
    assert world.deploys == []
    holds.clear(world.p)
    app.run()
    assert world.deploys == [("sample", a)]


def test_the_hold_label_of_the_candidate_counts_below_data(world, app):
    a = app.code("A")
    world.ci(a, "green")
    world.gh.pulls[a] = [{"number": 12, "labels": [{"name": "hold-deploy"}]}]
    app.data()
    assert [(e.kind, e.fields["sha"], e.fields["pr"]) for e in app.run()] == [("held", a, 12)]
    assert holds.get(world.p)["by"] == "label" and world.deploys == []


def test_a_commit_outside_the_pins_is_passed_over_for_the_head_that_mends_it(world, app):
    """The manifest is never an ignored path, so the head's manifest is the candidate's too."""
    app.runs(app.commit("ignore deploy", "deploy/app.toml",
                        text=manifest(extra='ignore_paths = ["data", "deploy"]')))
    app.commit("wrong user", "deploy/app.toml", "app.py",
               text=manifest(user="intruder", extra='ignore_paths = ["data", "deploy"]'))
    b = app.commit("right user", "deploy/app.toml", text=manifest(extra='ignore_paths = ["data", "deploy"] '))
    world.ci(b, "green")
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("deployed", b)]
    assert app.asked() == [b]


def test_a_head_cannot_get_an_earlier_commit_deployed_by_ignoring_what_it_changes(world, app):
    """A: harmless code and a hostile init script. B: the script put back, and `deploy` ignored.
    Together the two change nothing worth a second look, so A must never run on its own."""
    a = app.commit("A", "app.py", "deploy/sample.initd", text="hostile")
    app.commit("B", "deploy/sample.initd", text="harmless", push=False)
    b = app.commit("B2", "deploy/app.toml", text=manifest(extra='ignore_paths = ["data", "deploy"]'))
    world.ci(b, "green")
    assert [(e.kind, e.fields["sha"]) for e in app.run()] == [("deployed", b)]
    assert a not in app.asked() and world.deploys == [("sample", b)]


def test_a_path_the_head_starts_to_ignore_counts_once_a_release_that_ignores_it_runs(world, app):
    app.commit("A", "app.py", "docs/a.md")
    b = app.commit("ignore docs", "docs/b.md", "deploy/app.toml", text=manifest(extra='ignore_paths = ["data", "docs"]'))
    c = app.commit("only docs", "docs/c.md")
    world.ci(b, "green")
    world.ci(c, "pending")
    assert app.run() == [] and app.asked() == [c]                # docs is not ignored by what runs
    world.ci(c, "green")
    assert [e.fields["sha"] for e in app.run()] == [c]
    app.commit("only docs again", "docs/d.md")
    assert app.run() == [] and world.status()["result"] == "current"


@pytest.mark.parametrize("path", ["deploy/app.toml", "deploy/sample.initd", "deploy/build.sh", "deploy/backup.sh",
                                  "deploy/migrate.sh"])
def test_what_the_deployer_runs_or_installs_is_never_an_ignored_path(world, path):
    extra = """ignore_paths = ["deploy"]
migrate = ["sh", "deploy/migrate.sh"]
cron = [{name = "backup", period = "daily", script = "deploy/backup.sh"}]"""
    _ignoring(world, ["deploy/notes.md"], extra=extra)
    assert world.run() == [] and world.status()["result"] == "current"
    world.heads["sample"] = NEWER
    world.ci(NEWER, "green")
    world.checkout.diffs[("sample", NEWER)] = ["deploy/notes.md", path]
    assert [e.kind for e in world.run()] == ["deployed"]


def test_a_running_manifest_that_cannot_be_read_ignores_nothing(world):
    _ignoring(world, ["docs/a.md"])
    world.checkout.manifests[("sample", OLD)] = "not = [valid"
    assert [e.kind for e in world.run()] == ["deployed"]


def test_a_remembered_candidate_is_only_good_for_the_same_head_and_release(world, app):
    a = app.code("A")
    b = app.code("B")
    head = app.data()
    world.ci(b, "pending")
    app.run()
    assert world.pstate()["candidate"] == {"head": head, "running": app.base, "sha": b}
    status.write(world.p, running=b)                             # deployed by hand meanwhile
    assert app.run() == [] and world.status()["result"] == "current"
    status.write(world.p, running=app.base)
    for memo in ({"head": head, "running": a, "sha": a}, {"head": a, "running": app.base, "sha": a},
                 {"head": head, "running": app.base, "sha": "main"}, "x"):
        jobs.StateStore(world.p).update(candidate=memo, ignored_head=None)
        world.gh.calls.clear()
        app.run()
        assert app.asked() == [b, head]                          # never `a`, the remembered one


def test_dry_run_names_the_candidate_when_it_is_not_the_head(world, app):
    a = app.code("A")
    world.ci(a, "pending")
    head = app.data()
    before = open(status._path(world.p)).read()
    note = Event("candidate", "sample", {"sha": a, "head": head, "detail":
                                         "not the head: the commits after it change only ignore_paths"})
    assert app.run(dry_run=True) == [note]
    world.ci(a, "green")
    assert app.run(dry_run=True) == [note, Event("would_deploy", "sample", {"sha": a, "previous": app.base})]
    assert world.deploys == [] and "candidate" not in world.pstate()
    assert open(status._path(world.p)).read() == before


def test_git_remote_head_reads_the_branch_on_the_remote(repo):
    assert poll.git_remote_head(repo.p) == repo.a
    (repo.work / "app.py").write_text("two\n")
    b = repo.commit("B")
    assert poll.git_remote_head(repo.p) == b != repo.a           # without fetching anything
    with pytest.raises(jobs.StepFailed):
        poll.git_remote_head(dataclasses.replace(repo.p, branch="nope"))
    with pytest.raises(jobs.StepFailed):
        poll.git_remote_head(dataclasses.replace(repo.p, src=str(repo.work.parent / "elsewhere")))


def test_checkout_reads(repo):
    co = poll.Checkout()
    assert co.dirty(repo.p) is False
    (repo.clone / "app.py").write_text("edited\n")
    assert co.dirty(repo.p) is True
    (repo.clone / "app.py").write_text("one\n")
    (repo.work / "app.py").write_text("two\n")
    (repo.work / "docs" / "a.md").write_text("changed\n")
    (repo.work / "new file.txt").write_text("x\n")
    b = repo.commit("B")
    co.fetch(repo.p)
    assert co.changed(repo.p, repo.a, b) == ["app.py", "docs/a.md", "new file.txt"]
    assert co.manifest(repo.p, b) == manifest()
    assert co.manifest(repo.p, repo.a) == manifest()
    (repo.work / "deploy" / "app.toml").unlink()
    c = repo.commit("C")
    co.fetch(repo.p)
    assert co.manifest(repo.p, c) is None
    assert co.manifest(repo.p, "d" * 40) is None
    (repo.work / "deploy").mkdir(exist_ok=True)
    (repo.work / "deploy" / "app.toml").write_text("x" * (mf_max() + 10))
    d = repo.commit("D")
    co.fetch(repo.p)
    assert len(co.manifest(repo.p, d)) == mf_max() + 1           # never reads the whole thing


@pytest.mark.parametrize("rc", [-13, 141, None])   # killed by SIGPIPE, sh's 128+13, still running
def test_an_oversized_manifest_is_returned_even_when_git_dies_first(repo, monkeypatch, rc):
    """Closing the pipe early can kill `git show` with SIGPIPE before poll() looks; the read must
    still come back as text (so the manifest parser says it is too large), never as None (missing)."""
    import io

    class Gone:
        def __init__(self, *a, **kw):
            self.stdout, self.rc, self.killed = io.BytesIO(b"x" * (mf_max() + 10)), rc, False

        def poll(self):
            return self.rc

        def kill(self):
            self.killed = True
            if self.rc is None:
                self.rc = -9

        def wait(self):
            return self.rc

    monkeypatch.setattr(poll.subprocess, "Popen", Gone)
    assert len(poll.Checkout().manifest(repo.p, "d" * 40)) == mf_max() + 1


def mf_max():
    from hadeploy import manifest as m
    return m.MAX_BYTES


def test_a_move_out_of_an_ignored_directory_is_not_ignorable(repo):
    co = poll.Checkout()
    (repo.work / "docs" / "a.md").rename(repo.work / "app2.py")
    b = repo.commit("move")
    co.fetch(repo.p)
    assert sorted(co.changed(repo.p, repo.a, b)) == ["app2.py", "docs/a.md"]


def test_run_deploy_takes_the_project_lock_and_runs_release_deploy(world, monkeypatch):
    seen = []
    monkeypatch.setattr(release, "deploy", lambda job, sha: seen.append((job.p.id, sha, job.action)) or Outcome.DEPLOYED)
    assert poll.run_deploy(world.p, NEW) is Outcome.DEPLOYED and seen == [("sample", NEW, "deploy")]
    lock = jobs.FileLock(os.path.join(jobs.project_dir(world.p), "lock"))
    assert lock.acquire()                                        # released afterwards
    try:
        with pytest.raises(jobs.Busy):
            poll.run_deploy(world.p, NEW)
    finally:
        lock.release()


def test_a_full_disk_in_one_project_does_not_stop_the_others(world, monkeypatch):
    """The error handler records what it sent in poll.json, which fails the same way."""
    _second(world)
    world.heads["sample"], world.heads["other"] = NEW, NEW
    world.ci(NEW, "green")
    world.checkout.dirty = lambda p: (_ for _ in ()).throw(OSError(28, "No space left on device")) \
        if p.id == "sample" else False
    real = poll._save_json

    def full(path, data):
        if path == poll._poll_json():
            raise OSError(28, "No space left on device")
        real(path, data)
    monkeypatch.setattr(poll, "_save_json", full)
    events = world.run()
    assert [(e.kind, e.project) for e in events] == [("stuck", "sample"), ("deployed", "other")]


# ---------------------------------------------------------------- two projects from one repository

@pytest.fixture
def pair(world, app, repo):
    """The app of `app` and its sidecar, each with its own checkout, both running the newest commit."""
    clone = world.tmp / "clone-mcp"
    subprocess.run(["git", "clone", "-q", str(repo.origin), str(clone)], check=True)
    line = LINE.format(id="sample-mcp").replace("repo=example/sample-mcp", "repo=example/sample") \
        + " manifest=deploy/mcp/app.toml"
    both = registry.parse(LINE.format(id="sample") + "\n" + line.replace(":8900/", ":8901/"))
    world.mcp = dataclasses.replace(both["sample-mcp"], src=str(clone))
    world.projects = {"sample": world.p, "sample-mcp": world.mcp}
    (repo.work / "deploy" / "mcp").mkdir()
    app.commit("app manifest", "deploy/app.toml", text=manifest(extra='ignore_paths = ["mcp", "deploy"]'))
    base = app.commit("mcp manifest", "deploy/mcp/app.toml",
                      text=manifest("sample-mcp", extra='ignore_paths = ["app.py", "deploy"]')
                      .replace("deploy/build.sh", "deploy/mcp/build.sh"))
    for p in world.projects.values():
        poll.Checkout().fetch(p)
        status.write(p, running=base, result="deployed")
    return types.SimpleNamespace(base=base, running=lambda: tuple(
        world.status(p)["running"] for p in world.projects.values()))


@pytest.mark.parametrize("path, moved", [
    ("app.py", "sample"), ("mcp/server.py", "sample-mcp"),
    # Both manifests ignore all of deploy/. What a project itself is deployed from counts all the same, and
    # only for that project.
    ("deploy/app.toml", "sample"), ("deploy/build.sh", "sample"), ("deploy/sample.initd", "sample"),
    ("deploy/mcp/app.toml", "sample-mcp"), ("deploy/mcp/build.sh", "sample-mcp"),
    ("deploy/sample-mcp.initd", "sample-mcp"),
])
def test_a_commit_for_one_of_two_projects_deploys_exactly_that_one(world, app, pair, path, moved):
    text = (world.tmp / "work" / path).read_text() + "# changed\n" if path.endswith("app.toml") else None
    new = app.commit("change", path, text=text)
    world.ci(new, "green")
    assert [(e.kind, e.project) for e in app.run()] == [("deployed", moved)]
    assert world.deploys == [(moved, new)]
    other = world.mcp if moved == "sample" else world.p
    assert (world.status(other)["running"], world.status(other)["result"]) == (pair.base, "current")
    assert app.run() == [] and world.deploys == [(moved, new)]


def test_a_commit_for_both_deploys_both_and_a_failure_or_hold_stays_with_its_project(world, app, pair):
    new = app.commit("both", "app.py", "mcp/server.py")
    world.ci(new, "green")
    holds.set(world.p, "busy", "cli")
    world.outcomes[new] = Outcome.ROLLED_BACK
    assert [(e.kind, e.project) for e in app.run()] == [("held", "sample"), ("rolled_back", "sample-mcp")]
    assert world.status(world.mcp)["bad"] == [new] and world.status()["bad"] == []
    assert holds.get(world.mcp) is None and world.status(world.mcp)["hold"] is None
    holds.clear(world.p)
    del world.outcomes[new]
    assert [(e.kind, e.project) for e in app.run()] == [("deployed", "sample")]
    assert pair.running() == (new, pair.base)


def test_a_missing_sidecar_manifest_is_named_and_stops_only_the_sidecar(world, app, pair):
    app.git("rm", "-q", "deploy/mcp/app.toml")
    new = app.commit("gone", "app.py")
    world.ci(new, "green")
    events = app.run()
    assert [(e.kind, e.project) for e in events] == [("deployed", "sample"), ("stuck", "sample-mcp")]
    assert events[1].fields["detail"].startswith("deploy/mcp/app.toml does not exist at")


def test_nothing_on_disk_is_keyed_by_the_repository(world, pair):
    a, b = world.p, world.mcp
    assert a.repo == b.repo
    for path in (jobs.project_dir, jobs.artifact_dir, status._path, holds._path, lambda p: jobs.StateStore(p).path):
        assert path(a) != path(b) and os.path.basename(path(a)).replace("sample", "sample-mcp") in path(b)
    lock = jobs.FileLock(os.path.join(jobs.project_dir(a), "lock"))
    assert lock.acquire()
    try:
        assert cli.cmd_reset(a, True) == 3 and cli.cmd_reset(b, True) == 0
    finally:
        lock.release()
