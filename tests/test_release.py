"""The release-mode deploy, rollback, and adopt flows (hadeploy/release.py).

The `world` fixture is a real jobs.Job whose `run` is replaced by a fake that plays git, the root
helper, and rc-service: it reads request.json the way the helper does (and deletes it, so a verb
whose request was not written fresh fails), keeps track of where `current` points, and can be
told to fail one step for the new commit. verify.wait is faked from the same state, so a health
check only passes when `current` really points at the commit it expects.
"""
import json
import os
import types

import pytest

from hadeploy import RC_SERVICE, ROOT_HELPER, jobs, registry, release, status, verify
from hadeploy.release import Outcome

OLD = "a" * 40
NEW = "b" * 40
PREV = "c" * 40

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz')

MANIFEST = '''
schema = 1
service_user = "sample"
services = ["sample"]
data_dirs = ["/var/lib/sample"]
build = ["sh", "deploy/build.sh"]
health_timeout_s = 30
[init_scripts]
sample = "deploy/sample.initd"
'''


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace()
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    monkeypatch.setattr(release, "ROOT", str(tmp_path / "root"))
    w.p = registry.parse_line(REL, 1)
    w.releases = tmp_path / "root" / "opt" / "sample" / "releases"
    w.art = tmp_path / "state" / "artifacts" / "sample"
    w.verbs, w.requests, w.git, w.waits = [], [], [], []
    w.failing, w.fail_rollback_verify = None, False
    w.bad_sha = NEW                  # the commit a failing step fails for
    w.changed = []
    w.current = OLD
    w.snapshot_name = None
    w.reported = OLD                 # what a health read reports before anything is restarted

    def place(sha, manifest=MANIFEST):
        d = w.releases / sha
        (d / ".ha-deploy").mkdir(parents=True, exist_ok=True)
        (d / ".ha-deploy" / "app.toml").write_text(manifest)
        (d / "COMMIT").write_text(f"{sha}\nexample/app\n")

    w.place = place
    place(OLD)
    w.link = tmp_path / "root" / "opt" / "sample" / "current"
    w.link.symlink_to(f"releases/{OLD}")
    status.write(w.p, running=OLD, previous=PREV, result="deployed")

    def fail(step):
        w.failing = step

    w.fail = fail

    def helper(verb):
        path = w.art / "request.json"
        req = json.loads(path.read_text())          # FileNotFoundError when not written fresh
        path.unlink()
        w.requests.append(req)
        w.verbs.append(verb)
        sha = req["sha"]
        step = verb.replace("-", "_")
        if w.failing == step and sha == w.bad_sha:
            raise jobs.StepFailed(f"ha-deploy-root exited 1 ({verb})")
        if verb == "build":
            # The request, read above, is all the helper gets: it fetches the source itself.
            assert os.listdir(w.art) == [], "something besides the request was handed over"
            if not (w.releases / sha / "COMMIT").exists():
                place(sha)
            return [f"built sample {sha[:7]}"]
        if verb == "apply-system":
            return ["something on stderr", json.dumps({"changed": w.changed})]
        if verb == "snapshot":
            w.snapshot_name = f"20261203-100000-{(w.current or sha)[:7]}"   # no current: adoption
            return ["skipped 1 entries that are not regular files or directories", w.snapshot_name]
        if verb == "activate":
            w.current = sha
            tmp = w.link.with_name(".current.tmp")
            tmp.symlink_to(f"releases/{sha}")
            os.replace(tmp, w.link)
            return [f"activated sample {sha[:7]}"]
        if verb == "restore":
            assert req["snapshot"].endswith(f"-{sha[:7]}")
            return ["restored"]
        if verb == "migrate":
            return ["no migrate"]
        raise AssertionError(verb)

    def fake_run(argv, cwd=None, env=None, timeout=900):
        argv = list(argv)
        if argv[0] == "git":
            w.git.append(argv[3:])
            if argv[3] == "fetch" and w.failing == "fetch":
                raise jobs.StepFailed("git exited 128")
            return []
        if argv[:3] == [jobs.DOAS, "-n", ROOT_HELPER]:
            assert argv[4:] == ["sample"] and len(argv) == 5
            return helper(argv[3])
        if argv[:3] == [jobs.DOAS, "-n", RC_SERVICE]:
            assert argv[4] == "restart"
            w.verbs.append(f"restart:{argv[3]}")
            if w.failing == "restart" and w.current == w.bad_sha:
                raise jobs.StepFailed("rc-service exited 1")
            w.reported = w.current
            return []
        raise AssertionError(argv)

    def fake_wait(url, expect, deadline_s, **kw):
        w.waits.append((url, expect, deadline_s))
        if expect == w.bad_sha and w.failing == "verify":
            return verify.Verdict("UNREACHABLE", None, "no answer (ConnectionRefusedError)")
        if expect != w.bad_sha and w.fail_rollback_verify:
            return verify.Verdict("UNREACHABLE", None, "no answer (ConnectionRefusedError)")
        if w.reported == expect:
            return verify.Verdict("CURRENT", expect, f"HTTP 200, commit {expect[:7]}")
        return verify.Verdict("MISMATCH", w.reported, "HTTP 200")

    def fake_read(url, expect, timeout=5):
        if w.reported is None:
            return verify.Verdict("NO_COMMIT", None, "HTTP 200 without a valid commit")
        return verify.Verdict("CURRENT" if w.reported.startswith(expect) else "MISMATCH",
                              w.reported, "HTTP 200")

    def fake_git(p, *args, check=True):
        w.git.append(list(args))
        if args[0] == "rev-list":
            return "3"
        if args[0] == "rev-parse":
            ref = args[-1].split("^")[0]
            for sha in (OLD, NEW, PREV):
                if sha.startswith(ref):
                    return sha
            if ref in ("HEAD", f"origin/{p.branch}"):
                return NEW
            raise jobs.StepFailed(f"git rev-parse: unknown revision {ref}")
        return ""

    monkeypatch.setattr(release.verify, "wait", fake_wait)
    monkeypatch.setattr(release.verify, "read", fake_read)
    monkeypatch.setattr(jobs, "git", fake_git)

    def new_job(action="deploy"):
        job = jobs.Job(w.p, action, "test", lambda _p, _s: None)
        monkeypatch.setattr(job, "run", fake_run)
        monkeypatch.setattr(job, "push", lambda: None)
        return job

    w.new_job = new_job
    w.job = new_job()

    def log():
        w.job._log.flush()
        with open(w.job.logfile) as f:
            return f.read()

    w.log = log
    return w


def _marker(w):
    return os.path.exists(os.path.join(status.STATUS_DIR, "sample.deploying"))


# ---------------------------------------------------------------- deploy

def test_deploy_happy_path_runs_the_verbs_in_order(world):
    assert release.deploy(world.job, NEW) is Outcome.DEPLOYED
    assert world.verbs == ["build", "apply-system", "snapshot", "activate", "migrate", "restart:sample"]
    s = status.read(world.p)
    assert (s["running"], s["previous"], s["result"]) == (NEW, OLD, "deployed")
    assert (s["failed_sha"], s["failed_step"], s["target"], s["commits"]) == (None, None, None, 3)
    assert s["log"] == world.job.logfile and s["bad"] == []
    assert world.waits == [("http://127.0.0.1:8900/healthz", NEW, 30)]      # the manifest's timeout


def test_deploy_names_the_exact_commit_and_makes_no_archive_of_it(world):
    release.deploy(world.job, NEW)
    assert world.git[0][0] == "fetch" and not [g for g in world.git if g[0] == "archive"]
    assert world.requests[0] == {"id": "sample", "sha": NEW}


def test_the_build_verb_gets_time_for_the_fetch_and_the_build(world, monkeypatch):
    from hadeploy import mirror, rootrel
    limits, run = {}, world.job.run

    def record(argv, **kw):
        if argv[0] == jobs.DOAS:
            limits[argv[3]] = kw.get("timeout", jobs.CMD_TIMEOUT)
        return run(argv, **kw)
    monkeypatch.setattr(world.job, "run", record)
    release.deploy(world.job, NEW)
    assert limits["build"] >= rootrel.BUILD_TIMEOUT + 2 * mirror.FETCH_TIMEOUT


def test_deploy_updates_what_the_home_assistant_sensors_read(world):
    release.deploy(world.job, NEW)
    st = world.job.store.load()
    assert (st["deployed_sha"], st["prev_sha"]) == (NEW, OLD)


@pytest.mark.parametrize("step", ["fetch", "build", "apply_system", "snapshot"])
def test_failure_before_the_switch_changes_nothing_running(world, step):
    world.fail(step)
    assert release.deploy(world.job, NEW) is Outcome.FAILED_BEFORE_SWITCH
    assert "activate" not in world.verbs and status.read(world.p)["running"] == OLD
    assert NEW in status.read(world.p)["bad"] and status.read(world.p)["failed_step"] == step
    s = status.read(world.p)
    assert (s["result"], s["failed_sha"], s["previous"], s["target"]) == ("failed_before_switch", NEW, PREV, None)
    assert not any(v.startswith("restart") for v in world.verbs)


@pytest.mark.parametrize("step", ["migrate", "restart", "verify"])
def test_failure_after_the_switch_rolls_back_with_the_snapshot(world, step):
    world.fail(step)
    assert release.deploy(world.job, NEW) is Outcome.ROLLED_BACK
    tail = world.verbs[world.verbs.index("activate") + 1:]
    assert [v for v in tail if not v.startswith("migrate")][-4:] == ["activate", "apply-system", "restore", "restart:sample"]
    assert world.requests[-1] == {"id": "sample", "sha": OLD, "snapshot": world.snapshot_name}
    assert status.read(world.p)["result"] == "rolled_back"
    s = status.read(world.p)
    assert (s["running"], s["previous"], s["failed_sha"], s["failed_step"]) == (OLD, PREV, NEW, step)
    assert s["bad"] == [NEW] and world.current == OLD
    assert world.waits[-1][1] == OLD


def test_failure_at_activate_rolls_back_too(world):
    world.fail("activate")
    assert release.deploy(world.job, NEW) is Outcome.ROLLED_BACK
    assert world.verbs[-4:] == ["activate", "apply-system", "restore", "restart:sample"]
    assert world.current == OLD


def test_rollback_that_fails_verify_reports_rollback_failed(world):
    world.fail("verify")
    world.fail_rollback_verify = True
    assert release.deploy(world.job, NEW) is Outcome.ROLLBACK_FAILED
    s = status.read(world.p)
    assert s["result"] == "rollback_failed" and s["running"] is None
    assert (s["failed_sha"], s["failed_step"], s["previous"]) == (NEW, "verify", OLD)
    assert NEW in s["bad"]
    assert "ROLLBACK FAILED" in world.log()


def test_rollback_that_fails_a_root_verb_reports_rollback_failed(world, monkeypatch):
    world.fail("verify")
    real = world.job.run

    def run(argv, **kw):
        if argv[3:4] == ["restore"]:
            raise jobs.StepFailed("ha-deploy-root exited 1")
        return real(argv, **kw)

    monkeypatch.setattr(world.job, "run", run)
    assert release.deploy(world.job, NEW) is Outcome.ROLLBACK_FAILED
    assert "restore" in world.log()


def test_apply_system_failure_reapplies_the_previous_manifest(world):
    world.fail("apply_system")
    assert release.deploy(world.job, NEW) is Outcome.FAILED_BEFORE_SWITCH
    assert world.verbs == ["build", "apply-system", "apply-system"]
    assert [r["sha"] for r in world.requests] == [NEW, NEW, OLD]


def test_snapshot_failure_reapplies_the_previous_manifest(world):
    world.fail("snapshot")
    assert release.deploy(world.job, NEW) is Outcome.FAILED_BEFORE_SWITCH
    assert world.verbs == ["build", "apply-system", "snapshot", "apply-system"]
    assert world.requests[-1]["sha"] == OLD


def test_system_changed_is_recorded_from_apply_system_output(world):
    world.changed = ["init_script"]
    release.deploy(world.job, NEW)
    assert status.read(world.p)["system_changed"] == ["init_script"]


def test_system_changed_ignores_names_it_does_not_know(world):
    world.changed = ["packages", "rm -rf"]
    release.deploy(world.job, NEW)
    assert status.read(world.p)["system_changed"] == ["packages"]


@pytest.mark.parametrize("how", ["deployed", "before", "rolled_back", "rollback_failed", "crash"])
def test_deploying_marker_is_removed_on_every_exit_path(world, monkeypatch, how):
    seen = []
    real_wait = release.verify.wait

    def wait(*a, **kw):
        seen.append(_marker(world))
        if how == "crash":
            raise RuntimeError("boom")
        return real_wait(*a, **kw)

    monkeypatch.setattr(release.verify, "wait", wait)
    if how == "before":
        world.fail("build")
    elif how == "rolled_back":
        world.fail("verify")
    elif how == "rollback_failed":
        world.fail("verify")
        world.fail_rollback_verify = True
    release.deploy(world.job, NEW)
    if how != "before":
        assert seen and seen[0] is True
    assert not _marker(world)


def test_an_unexpected_error_in_a_step_after_the_switch_still_rolls_back(world, monkeypatch):
    real_wait = release.verify.wait

    def wait(url, expect, deadline_s, **kw):
        if expect == NEW:
            raise RuntimeError("boom")
        return real_wait(url, expect, deadline_s, **kw)

    monkeypatch.setattr(release.verify, "wait", wait)
    assert release.deploy(world.job, NEW) is Outcome.ROLLED_BACK
    assert status.read(world.p)["failed_step"] == "verify"


def test_request_file_is_written_before_each_verb_that_reads_it(world):
    world.fail("verify")
    release.deploy(world.job, NEW)       # the fake deletes request.json after each verb reads it
    by_verb = list(zip([v for v in world.verbs if not v.startswith("restart")], world.requests))
    assert [(v, r["sha"]) for v, r in by_verb] == [
        ("build", NEW), ("apply-system", NEW), ("snapshot", NEW), ("activate", NEW), ("migrate", NEW),
        ("activate", OLD), ("apply-system", OLD), ("restore", OLD)]
    assert all(set(r) <= {"id", "sha", "snapshot"} and r["id"] == "sample" for r in world.requests)


def test_deploy_refuses_a_project_that_is_not_adopted(world):
    status.write(world.p, running=None)
    with pytest.raises(jobs.StepFailed, match="adopt"):
        release.deploy(world.job, NEW)
    assert world.verbs == []


def test_deploy_refuses_when_current_disagrees_with_the_state_file(world):
    world.place(NEW)
    os.unlink(world.link)
    world.link.symlink_to(f"releases/{NEW}")          # a deploy killed after activate
    with pytest.raises(jobs.StepFailed, match="current points at releases/" + NEW):
        release.deploy(world.job, "d" * 40)
    with pytest.raises(jobs.StepFailed, match="current"):
        release.manual_rollback(world.job)
    assert world.verbs == []


def test_deploy_of_the_running_commit_does_nothing(world):
    assert release.deploy(world.job, OLD) is Outcome.DEPLOYED
    assert world.verbs == [] and world.git == []


def test_deploy_refuses_a_sha_that_is_not_40_hex(world):
    with pytest.raises(jobs.StepFailed):
        release.deploy(world.job, "abc1234")


def test_deploy_refuses_a_recipe_project(world, monkeypatch):
    p = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)
    job = jobs.Job(p, "deploy", "t", lambda _p, _s: None)
    with pytest.raises(jobs.StepFailed, match="release"):
        release.deploy(job, NEW)


def test_bad_shas_accumulate(world):
    world.fail("build")
    release.deploy(world.job, NEW)
    third = "d" * 40
    world.bad_sha = third
    release.deploy(world.new_job(), third)
    assert status.read(world.p)["bad"] == [NEW, third]


def test_the_state_file_never_holds_verify_details(world, monkeypatch):
    def wait(url, expect, deadline_s, **kw):
        return verify.Verdict("NO_COMMIT", None, "HTTP 200 without a valid commit")

    monkeypatch.setattr(release.verify, "wait", wait)
    assert release.deploy(world.job, NEW) is Outcome.ROLLBACK_FAILED
    text = json.dumps(status.read(world.p))
    assert "NO_COMMIT" not in text and "HTTP" not in text


# ---------------------------------------------------------------- manual rollback

def test_manual_rollback_goes_to_previous_with_its_snapshot(world):
    release.deploy(world.job, NEW)
    snap = world.snapshot_name                       # taken while OLD was running
    world.verbs.clear()
    world.requests.clear()
    job = world.new_job("rollback")
    assert release.manual_rollback(job) is Outcome.ROLLED_BACK
    assert world.verbs == ["build", "snapshot", "activate", "apply-system", "restore", "restart:sample"]
    assert world.requests[1] == {"id": "sample", "sha": NEW, "snapshot": snap}    # so pruning keeps it
    assert world.requests[-1] == {"id": "sample", "sha": OLD, "snapshot": snap}
    s = status.read(world.p)
    assert (s["running"], s["previous"], s["result"], s["failed_sha"], s["failed_step"]) == (
        OLD, None, "rolled_back", NEW, "manual")
    assert NEW in s["bad"]


def test_manual_rollback_says_where_the_data_it_replaces_is_kept(world):
    release.deploy(world.job, NEW)
    job = world.new_job("rollback")
    release.manual_rollback(job)
    kept = world.snapshot_name
    assert kept.endswith(f"-{NEW[:7]}") and kept in job.store.load()["snapshots"]
    assert f"/var/backups/ha-deploy/sample/{kept}" in "\n".join(job.state()["log"])


def test_manual_rollback_goes_on_when_the_current_data_cannot_be_saved(world):
    """A damaged database fails its snapshot, and is a reason to roll back."""
    release.deploy(world.job, NEW)
    world.fail("snapshot")
    job = world.new_job("rollback")
    assert release.manual_rollback(job) is Outcome.ROLLED_BACK
    assert status.read(world.p)["running"] == OLD
    assert "could not be saved" in "\n".join(job.state()["log"])


def test_manual_rollback_without_a_previous_release_refuses(world):
    status.write(world.p, previous=None)
    with pytest.raises(jobs.StepFailed, match="previous"):
        release.manual_rollback(world.job)
    assert world.verbs == []


def test_manual_rollback_without_a_snapshot_of_that_release_refuses(world):
    with pytest.raises(jobs.StepFailed, match="snapshot"):
        release.manual_rollback(world.job)        # previous is PREV; no snapshot was taken with it
    assert world.verbs == []


# ---------------------------------------------------------------- adopt

@pytest.fixture
def fresh(world, tmp_path):
    """An app installed the old way: no state file, no `current`, health reports OLD."""
    os.unlink(os.path.join(status.STATUS_DIR, "sample.json"))
    os.unlink(world.link)
    world.current = None
    world.reported = OLD
    world.bad_sha = OLD
    initd = tmp_path / "root" / "etc" / "init.d"
    initd.mkdir(parents=True)
    (initd / "sample").write_text("#!/sbin/openrc-run\ncommand=/opt/sample/app.py\n")
    return world


def test_adopt_builds_release_zero_from_the_running_commit(fresh):
    world = fresh
    assert release.adopt(world.job, None) is Outcome.DEPLOYED
    assert status.read(world.p)["result"] == "adopted" and status.read(world.p)["previous"] is None
    assert world.verbs == ["build", "apply-system", "snapshot", "activate", "migrate", "restart:sample"]
    assert {r["sha"] for r in world.requests} == {OLD}
    s = status.read(world.p)
    assert (s["running"], s["target"], s["bad"]) == (OLD, None, [])
    assert world.waits[-1][1] == OLD and not _marker(world)
    assert world.job.store.load()["deployed_sha"] == OLD


def test_adopt_resolves_a_short_reported_commit(fresh):
    fresh.reported = OLD[:7]
    assert release.adopt(fresh.job, None) is Outcome.DEPLOYED
    assert status.read(fresh.p)["running"] == OLD


def test_adopt_with_sha_does_not_need_a_reported_commit(fresh):
    fresh.reported = None
    fresh.bad_sha = None
    fake_wait = release.verify.wait
    release.verify.wait = lambda url, expect, d, **kw: verify.Verdict("CURRENT", expect, "HTTP 200")
    try:
        assert release.adopt(fresh.job, OLD[:10]) is Outcome.DEPLOYED
    finally:
        release.verify.wait = fake_wait
    assert status.read(fresh.p)["running"] == OLD


def test_adopt_without_a_reported_commit_needs_sha(fresh):
    fresh.reported = None
    with pytest.raises(jobs.StepFailed, match="--sha"):
        release.adopt(fresh.job, None)
    assert fresh.verbs == [] and status.read(fresh.p)["result"] is None


def test_adopt_leaves_saving_the_init_script_to_the_root_helper(fresh, tmp_path):
    release.adopt(fresh.job, None)          # root copies it back by hand, so deploy must not hold it
    assert not (tmp_path / "state" / "sample" / "adopt").exists()


@pytest.mark.parametrize("step", ["restart", "verify"])
def test_adopt_failure_after_the_switch_says_how_to_recover(fresh, step):
    world = fresh
    world.fail(step)
    with pytest.raises(jobs.StepFailed) as e:
        release.adopt(world.job, None)
    assert "restore" not in world.verbs                         # no automatic rollback
    assert world.verbs.count("activate") == 1
    log = world.log()
    assert world.snapshot_name in log and "/opt/sample" in log
    assert "/var/backups/ha-deploy/sample/init.d/" in log
    assert world.snapshot_name in str(e.value)
    assert status.read(world.p)["result"] is None and not _marker(world)


def test_adopt_failure_before_the_switch_moves_nothing(fresh):
    fresh.fail("build")
    with pytest.raises(jobs.StepFailed, match="build"):
        release.adopt(fresh.job, None)
    assert fresh.verbs == ["build"] and status.read(fresh.p)["result"] is None


def test_adopt_refuses_a_project_that_is_already_adopted(world):
    with pytest.raises(jobs.StepFailed, match="already"):
        release.adopt(world.job, None)
    assert world.verbs == [] and world.git == []


def test_adopt_is_allowed_again_after_a_failed_rollback(world):
    status.write(world.p, running=None, result="rollback_failed")
    world.current = None
    world.bad_sha = None
    assert release.adopt(world.job, OLD) is Outcome.DEPLOYED
    assert status.read(world.p)["result"] == "adopted"


# ---------------------------------------------------------------- routing through jobs.Job

def test_run_deploy_routes_by_mode(world, monkeypatch):
    calls = []
    monkeypatch.setattr(release, "deploy", lambda job, sha: calls.append(("release", sha)) or Outcome.DEPLOYED)
    monkeypatch.setattr(jobs.Job, "fetch", lambda self: calls.append(("fetch",)))
    final = world.new_job("deploy").execute()
    assert final["status"] == "succeeded" and calls == [("fetch",), ("release", NEW)]

    recipe = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)
    calls.clear()
    for name in ("do_pull", "build_artifact", "promote", "do_restart", "check_guard"):
        monkeypatch.setattr(jobs.Job, name, lambda self, *a, _n=name: calls.append((_n,)))
    final = jobs.Job(recipe, "deploy", "t", lambda _p, _s: None).execute()
    assert final["status"] == "succeeded"
    assert ("promote",) in calls and not any(c[0] == "release" for c in calls)


@pytest.mark.parametrize("outcome", [Outcome.ROLLED_BACK, Outcome.FAILED_BEFORE_SWITCH, Outcome.ROLLBACK_FAILED])
def test_run_deploy_fails_the_job_unless_deployed(world, monkeypatch, outcome):
    monkeypatch.setattr(release, "deploy", lambda job, sha: outcome)
    monkeypatch.setattr(jobs.Job, "fetch", lambda self: None)
    final = world.new_job("deploy").execute()
    assert final["status"] == "failed" and outcome.value.replace("_", " ") in final["error"]


def test_a_judged_deploy_takes_the_commit_it_is_told(world, monkeypatch):
    calls = []
    monkeypatch.setattr(release, "deploy", lambda job, sha: calls.append(sha) or Outcome.DEPLOYED)
    job = world.new_job("deploy")
    job.judge = lambda p: (PREV, "")                 # not the head, which is NEW
    assert job.execute()["status"] == "succeeded" and calls == [PREV]


def test_a_judged_deploy_that_is_refused_says_why_and_deploys_nothing(world, monkeypatch):
    monkeypatch.setattr(release, "deploy", lambda job, sha: pytest.fail("deployed"))
    before = status.read(world.p)
    job = world.new_job("deploy")
    job.judge = lambda p: (None, "it is held (vendor outage)")
    final = job.execute()
    assert final["status"] == "failed" and "vendor outage" in final["error"]
    assert "ha-deploy run sample deploy" in final["error"]            # where the override is
    assert status.read(world.p) == before


def test_a_judged_rollback_does_not_go_back_to_a_bad_release(world, monkeypatch):
    monkeypatch.setattr(release, "manual_rollback", lambda job: Outcome.ROLLED_BACK)
    status.write(world.p, previous=PREV, bad=[PREV])
    job = world.new_job("rollback")
    job.judge = lambda p: pytest.fail("a rollback does not ask GitHub")
    final = job.execute()
    assert final["status"] == "failed" and "marked bad" in final["error"]
    assert world.new_job("rollback").execute()["status"] == "succeeded"       # on the host it is allowed
    status.write(world.p, bad=[])
    job = world.new_job("rollback")
    job.judge = lambda p: (None, "it is held")
    assert job.execute()["status"] == "succeeded"                     # a hold is about new code


def test_run_rollback_routes_to_the_manual_rollback(world, monkeypatch):
    monkeypatch.setattr(release, "manual_rollback", lambda job: Outcome.ROLLED_BACK)
    assert world.new_job("rollback").execute()["status"] == "succeeded"
    monkeypatch.setattr(release, "manual_rollback", lambda job: Outcome.ROLLBACK_FAILED)
    assert world.new_job("rollback").execute()["status"] == "failed"


def test_run_build_for_a_release_project_only_builds(world, monkeypatch):
    job = world.new_job("build")
    assert job.execute()["status"] == "succeeded"
    assert world.verbs == ["build"] and world.requests == [{"id": "sample", "sha": NEW}]
    assert status.read(world.p)["running"] == OLD


def test_cli_adopt(world, monkeypatch, capsys):
    from hadeploy import cli
    seen = []

    def adopt(job, sha):
        seen.append(sha)
        job.log("-- build")
        return Outcome.DEPLOYED

    monkeypatch.setattr(release, "adopt", adopt)
    monkeypatch.setattr(cli.registry, "load", lambda path: {"sample": world.p})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["adopt", "sample", "--sha", OLD]) == 0
    assert seen == [OLD] and "-- build" in capsys.readouterr().out
    monkeypatch.setattr(release, "adopt", lambda job, sha: (_ for _ in ()).throw(jobs.StepFailed("nope")))
    assert cli.main(["adopt", "sample"]) == 1


def test_cli_adopt_refuses_a_recipe_project(world, monkeypatch, capsys):
    from hadeploy import cli
    recipe = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)
    monkeypatch.setattr(cli.registry, "load", lambda path: {"x": recipe})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["adopt", "x"]) == 2
    assert "release" in capsys.readouterr().err


# ---------------------------------------------------------------- reset

def _cli_reset(world, monkeypatch, *argv):
    from hadeploy import cli
    monkeypatch.setattr(cli.registry, "load", lambda path: {"sample": world.p})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "_tell_home_assistant", lambda p: None)
    return cli.main(["reset", "sample", *argv])


def test_reset_clears_running_target_and_waiting_and_keeps_the_rest(world, monkeypatch, capsys):
    hold = {"reason": "rollback failed", "by": "cli", "at": "2026-12-01T10:00:00Z", "pr": None}
    status.write(world.p, target=NEW, waiting={"reason": "ci_pending", "since": "2026-12-01T10:00:00Z"},
                 bad=[NEW], result="rollback_failed", failed_sha=NEW, failed_step="verify", hold=hold)
    before = status.read(world.p)
    assert _cli_reset(world, monkeypatch, "--yes") == 0
    after = status.read(world.p)
    assert (after["running"], after["target"], after["waiting"]) == (None, None, None)
    for k in before:
        if k not in ("running", "target", "waiting"):
            assert after[k] == before[k], k
    assert after["previous"] == PREV and after["bad"] == [NEW] and after["hold"] == hold
    assert os.readlink(world.link) == f"releases/{OLD}"           # nothing under the destination
    out = capsys.readouterr().out
    assert OLD in out and PREV in out and f"releases/{OLD}" in out
    assert "ha-deploy adopt sample" in out and "--sha" in out
    assert world.verbs == []


def test_adopt_is_accepted_after_a_reset(world, monkeypatch):
    with pytest.raises(jobs.StepFailed, match="already"):
        release.adopt(world.job, OLD)
    assert _cli_reset(world, monkeypatch, "--yes") == 0
    assert release.adopt(world.new_job("adopt"), OLD) is Outcome.DEPLOYED
    assert status.read(world.p)["running"] == OLD and status.read(world.p)["result"] == "adopted"


def test_deploy_refusal_names_reset(world):
    world.place(NEW)
    os.unlink(world.link)
    world.link.symlink_to(f"releases/{NEW}")
    with pytest.raises(jobs.StepFailed, match="ha-deploy reset sample"):
        release.deploy(world.job, "d" * 40)


def test_reset_refuses_a_recipe_project(world, monkeypatch, capsys):
    from hadeploy import cli
    recipe = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)
    monkeypatch.setattr(cli.registry, "load", lambda path: {"x": recipe})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    assert cli.main(["reset", "x", "--yes"]) == 2
    assert "release" in capsys.readouterr().err


def test_reset_refuses_while_a_job_holds_the_project_lock(world, monkeypatch, capsys):
    held = jobs.FileLock(os.path.join(jobs.project_dir(world.p), "lock"))
    assert held.acquire()
    try:
        assert _cli_reset(world, monkeypatch, "--yes") == 3
    finally:
        held.release()
    assert "busy" in capsys.readouterr().err
    assert status.read(world.p)["running"] == OLD


def test_reset_without_yes_needs_a_terminal_and_an_answer(world, monkeypatch, capsys):
    from hadeploy import cli
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False)
    assert _cli_reset(world, monkeypatch) == 2
    assert "--yes" in capsys.readouterr().err and status.read(world.p)["running"] == OLD
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt="": "n")
    assert _cli_reset(world, monkeypatch) == 1
    assert status.read(world.p)["running"] == OLD
    monkeypatch.setattr("builtins.input", lambda prompt="": "y")
    assert _cli_reset(world, monkeypatch) == 0
    assert status.read(world.p)["running"] is None


def test_reset_republishes_the_retained_state(world, monkeypatch):
    from hadeploy import cli
    seen = []
    monkeypatch.setattr(cli.registry, "load", lambda path: {"sample": world.p})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "_tell_home_assistant", lambda p: seen.append(p.id))
    assert cli.main(["reset", "sample", "--yes"]) == 0
    assert seen == ["sample"]
