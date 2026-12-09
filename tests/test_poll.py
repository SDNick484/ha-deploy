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
      "failed": [("test", "completed", "failure")], "missing": []}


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
    assert world.checkout.fetched == []
    assert world.run() == []                                     # reported once per head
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
    calls = len(world.gh.calls)
    assert world.run() == [] and len(world.gh.calls) == calls    # remembered: the same head costs nothing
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
