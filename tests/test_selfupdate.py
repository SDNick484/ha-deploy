"""ha-deploy telling Home Assistant that it is behind a green main (hadeploy/selfupdate.py): the
COMMIT file install.sh writes, the check the poll makes once per run, the `update` entity, and
self.json. Nothing here reaches GitHub or a broker: the GitHub fetch and the git remote are fakes."""
import dataclasses
import json
import os
import re
import stat
import subprocess
import types

import pytest

from hadeploy import cli, discovery, jobs, listener, notify, poll, registry, selfupdate, status
from hadeploy.poll import Event
from hadeploy.release import Outcome

INSTALLED, HEAD, NEWER = "a" * 40, "b" * 40, "c" * 40
T0 = 1_796_292_000.0
HOUR = 3600.0
TOKEN = "ghp_TESTONLYnotarealtokenvalue123456"
REPO = "example/ha-deploy"
CHECKOUT = "/srv/ops/ha-deploy"
MANIFEST = ('schema = 1\nservice_user = "sample"\nservices = ["sample"]\ndata_dirs = ["/var/lib/sample"]\n'
            'build = ["sh", "deploy/build.sh"]\n[init_scripts]\nsample = "deploy/sample.initd"\n')
LINE = ('sample name="Sample" mode=release repo=example/sample src=/srv/apps/sample dest=/opt/sample '
        'service=sample user=sample health=http://127.0.0.1:8900/healthz')


class GitHub:
    """A fake GitHub API: check runs per commit, recording every call."""

    def __init__(self):
        self.runs, self.status, self.calls, self.tokens = {}, 200, [], []

    def __call__(self, url, token):
        self.calls.append(url)
        self.tokens.append(token)
        if self.status != 200:
            return self.status, None
        sha = re.search(r"/commits/([0-9a-f]{40})/", url).group(1)
        if "/pulls" in url:
            return 200, []
        runs = self.runs.get(sha, [])
        return 200, {"total_count": len(runs), "check_runs": [
            {"id": i, "name": n, "status": s, "conclusion": c} for i, (n, s, c) in enumerate(runs, 1)]}


GREEN = [("test", "completed", "success"), ("container", "completed", "success")]


class Probe:
    def __init__(self, installed=INSTALLED, head=HEAD):
        self.installed = selfupdate.Installed(installed, CHECKOUT, REPO) if installed else None
        self.head, self.head_error, self.commit_error, self.asked = head, None, None, []

    def commit(self):
        if self.commit_error:
            raise self.commit_error
        return self.installed

    def remote_head(self, repo):
        self.asked.append(repo)
        if self.head_error:
            raise self.head_error
        return self.head


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace(tmp=tmp_path)
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    monkeypatch.setattr(selfupdate, "COMMIT_FILE", str(tmp_path / "COMMIT"))
    monkeypatch.setattr(selfupdate, "TRUSTED_UID", os.getuid())
    w.gh, w.probe, w.t, w.cache = GitHub(), Probe(), [T0], {}
    w.gh.runs[HEAD] = GREEN
    w.check = lambda: selfupdate.check(w.probe, TOKEN, w.gh, lambda: w.t[0], w.cache)
    w.commit_file = tmp_path / "COMMIT"
    return w


# ---------------------------------------------------------------- COMMIT

def write_commit(world, text=None, mode=0o644):
    text = f"{INSTALLED}\n{CHECKOUT}\n{REPO}\n" if text is None else text
    world.commit_file.write_text(text)
    os.chmod(world.commit_file, mode)


def test_a_valid_commit_file_is_read(world):
    write_commit(world)
    assert selfupdate.read_commit() == selfupdate.Installed(INSTALLED, CHECKOUT, REPO)
    write_commit(world, f"{INSTALLED}\n{CHECKOUT}\n{REPO}")          # no final newline is fine
    assert selfupdate.read_commit() is not None


@pytest.mark.parametrize("text", [
    "",
    f"{INSTALLED}\n{CHECKOUT}\n",                                    # two lines
    f"{INSTALLED}\n{CHECKOUT}\n{REPO}\nextra\n",                     # four lines
    f"{'A' * 40}\n{CHECKOUT}\n{REPO}\n",                             # not lowercase hex
    f"{INSTALLED[:39]}\n{CHECKOUT}\n{REPO}\n",
    f"{INSTALLED}\nsrv/ops/ha-deploy\n{REPO}\n",                     # relative path
    f"{INSTALLED}\n/srv/ops/../ha-deploy\n{REPO}\n",                 # not normalised
    f"{INSTALLED}\n{CHECKOUT}\nnot a repo\n",
    f"{INSTALLED}\n{CHECKOUT}\nexample/../x\n",
    f"{INSTALLED}\n{CHECKOUT}\n{REPO}/extra\n",
    "x" * 5000,
    "\xff\xfe\n",
])
def test_a_malformed_commit_file_reads_as_nothing(world, text):
    write_commit(world, text)
    assert selfupdate.read_commit() is None


def test_a_missing_or_untrusted_commit_file_reads_as_nothing(world, monkeypatch):
    assert selfupdate.read_commit() is None                          # missing
    write_commit(world, mode=0o664)                                  # group can write it
    assert selfupdate.read_commit() is None
    write_commit(world, mode=0o646)                                  # so can everyone
    assert selfupdate.read_commit() is None
    write_commit(world)
    assert selfupdate.read_commit() is not None
    monkeypatch.setattr(selfupdate, "TRUSTED_UID", os.getuid() + 1)  # owned by someone else
    assert selfupdate.read_commit() is None
    monkeypatch.setattr(selfupdate, "TRUSTED_UID", os.getuid())
    real = world.tmp / "real"
    real.write_text(f"{INSTALLED}\n{CHECKOUT}\n{REPO}\n")
    world.commit_file.unlink()
    world.commit_file.symlink_to(real)                               # a symlink is never followed
    assert selfupdate.read_commit() is None


def test_a_commit_that_is_a_directory_reads_as_nothing(world):
    world.commit_file.mkdir()
    assert selfupdate.read_commit() is None


def git(cwd, *args, check=True):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", "-C", str(cwd), *args], env=env, check=check, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def github_mirror(world, monkeypatch):
    """https://github.com/ is a directory of this test, through git's own `insteadOf`."""
    base = world.tmp / "github"
    origin, work = base / f"{REPO}.git", world.tmp / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "a").write_text("a\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "A")
    git(work, "push", "-q", str(origin), "main")
    home = world.tmp / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f'[url "{base}/"]\n\tinsteadOf = https://github.com/\n'
                                     "[safe]\n\tdirectory = *\n")
    monkeypatch.setattr(selfupdate, "STATE_DIR", str(home))
    return types.SimpleNamespace(origin=origin, work=work)


def test_remote_head_reads_main_of_the_recorded_repository(github_mirror):
    work = github_mirror.work
    assert selfupdate.remote_head(REPO) == git(work, "rev-parse", "HEAD")
    (work / "a").write_text("b\n")
    git(work, "commit", "-q", "-am", "B")
    git(work, "push", "-q", str(github_mirror.origin), "main")
    assert selfupdate.remote_head(REPO) == git(work, "rev-parse", "HEAD")
    with pytest.raises(RuntimeError):
        selfupdate.remote_head("example/gone")


def test_the_check_never_uses_the_recorded_checkout(world, github_mirror, monkeypatch):
    """Whoever recreates that path owns its git config, and git runs programs a config names."""
    checkout, ran = world.tmp / "tmp-checkout", world.tmp / "ran"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    git(checkout, "config", "remote.origin.url", "ssh://git@github.com/example/app")
    git(checkout, "config", "core.sshCommand", f"touch {ran}; false")
    (world.tmp / "COMMIT").write_text(f"{INSTALLED}\n{checkout}\n{REPO}\n")
    os.chmod(world.tmp / "COMMIT", 0o644)
    monkeypatch.setattr(selfupdate, "TRUSTED_UID", os.getuid())
    monkeypatch.chdir(checkout)
    head = git(github_mirror.work, "rev-parse", "HEAD")
    world.gh.runs[head] = GREEN
    r = selfupdate.check(selfupdate.Probe(), TOKEN, world.gh, lambda: 0.0, {})
    assert not ran.exists() and r == selfupdate.Result("behind", INSTALLED, head)


# ---------------------------------------------------------------- the check

def test_a_green_head_that_is_not_installed_is_behind(world):
    r = world.check()
    assert r == selfupdate.Result("behind", INSTALLED, HEAD)
    assert world.probe.asked == [REPO]
    assert set(world.gh.tokens) == {TOKEN}


def test_the_installed_head_is_current_and_asks_github_nothing(world):
    world.probe.head = INSTALLED
    assert world.check() == selfupdate.Result("current", INSTALLED, None)
    assert world.gh.calls == [] and world.cache == {}


def test_no_commit_file_is_unknown_and_asks_nothing(world):
    world.probe.installed = None
    assert world.check() == selfupdate.Result("unknown", None, None)
    assert world.probe.asked == [] and world.gh.calls == []


@pytest.mark.parametrize("error", [RuntimeError("git ls-remote exited 128"), OSError("no git"),
                                   subprocess.TimeoutExpired("git", 60)])
def test_an_unreachable_remote_is_unknown(world, error):
    world.probe.head_error = error
    assert world.check() == selfupdate.Result("unknown", INSTALLED, None)
    assert world.gh.calls == []


@pytest.mark.parametrize("head", [None, "nonsense", "B" * 40, 7])
def test_a_remote_head_that_is_not_a_commit_is_unknown(world, head):
    world.probe.head = head
    assert world.check().state == "unknown" and world.gh.calls == []


@pytest.mark.parametrize("answer", [403, 429, 500, 502, 401, 0])
def test_an_unreachable_or_rate_limited_github_is_unknown(world, answer):
    world.gh.status = answer
    assert world.check() == selfupdate.Result("unknown", INSTALLED, None)


@pytest.mark.parametrize("runs", [[("test", "in_progress", None)], [("test", "completed", "failure")], []])
def test_a_head_that_is_not_green_is_unknown(world, runs):
    world.gh.runs[HEAD] = runs
    assert world.check() == selfupdate.Result("unknown", INSTALLED, None)


def test_a_green_head_is_asked_about_once(world):
    for _ in range(5):
        assert world.check().state == "behind"
        world.t[0] += 24 * HOUR
    assert len(world.gh.calls) == 1


def test_a_head_that_is_not_green_is_asked_about_at_most_once_an_hour(world):
    world.gh.runs[HEAD] = [("test", "in_progress", None)]
    assert world.check().state == "unknown"
    world.t[0] += HOUR - 1
    assert world.check().state == "unknown"
    assert len(world.gh.calls) == 1                                   # within the hour: no new call
    world.gh.runs[HEAD] = GREEN
    world.t[0] += 1
    assert world.check().state == "behind"                            # the hour is up
    assert len(world.gh.calls) == 2


def test_a_rate_limited_answer_is_not_retried_within_the_hour(world):
    world.gh.status = 403
    world.check()
    world.check()
    assert len(world.gh.calls) == 1


def test_a_new_head_is_asked_about_at_once(world):
    world.gh.runs[NEWER] = GREEN
    world.gh.runs[HEAD] = [("test", "in_progress", None)]
    assert world.check().state == "unknown"
    world.probe.head = NEWER
    assert world.check() == selfupdate.Result("behind", INSTALLED, NEWER)
    assert len(world.gh.calls) == 2


def test_the_required_names_are_not_part_of_the_question(world):
    world.gh.runs[HEAD] = [("anything", "completed", "success")]
    assert world.check().state == "behind"


# ---------------------------------------------------------------- what Home Assistant is told

def test_the_state_when_behind(world):
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=HEAD)
    assert selfupdate.state() == {
        "installed_version": "aaaaaaa", "latest_version": "bbbbbbb", "title": "ha-deploy",
        "release_url": f"https://github.com/{REPO}/compare/aaaaaaa...bbbbbbb", "in_progress": False}


def test_the_state_when_current_or_not_green_says_the_installed_version_twice(world):
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=None)
    s = selfupdate.state()
    assert s["installed_version"] == s["latest_version"] == "aaaaaaa"
    assert s["release_url"] == f"https://github.com/{REPO}/commit/{INSTALLED}"
    assert s["in_progress"] is False


@pytest.mark.parametrize("green", [None, HEAD])
def test_home_assistant_accepts_every_state_of_a_recorded_install(world, green):
    """Home Assistant drops the whole message when one value is not valid, and keeps showing the last
    one it took: with a null release_url, an update that was installed was offered for ever. A key that
    is left out keeps its old value there, so the link has to be sent each time."""
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=green)
    sent = json.loads(notify.self_state_message("homelab/deploy")[1])
    assert set(sent) == {"installed_version", "latest_version", "title", "release_url", "in_progress"}
    assert all(isinstance(sent[k], str) and sent[k] for k in sent if k != "in_progress")
    assert sent["release_url"].startswith("https://github.com/") and sent["in_progress"] is False


def test_the_state_with_nothing_installed_is_unknown(world):
    s = selfupdate.state()
    assert s == {"installed_version": None, "latest_version": None, "title": "ha-deploy",
                 "release_url": None, "in_progress": False}


def test_a_recorded_answer_about_an_older_install_is_not_used(world):
    write_commit(world, f"{HEAD}\n{CHECKOUT}\n{REPO}\n")              # upgraded since the poll last looked
    status.write_self(installed=INSTALLED, latest_green=HEAD)
    s = selfupdate.state()
    assert s["installed_version"] == s["latest_version"] == "bbbbbbb"
    assert s["release_url"] == f"https://github.com/{REPO}/commit/{HEAD}"


def test_the_state_has_only_the_listed_keys(world):
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=HEAD)
    assert set(selfupdate.state()) == {"installed_version", "latest_version", "title", "release_url",
                                       "in_progress"}


# ---------------------------------------------------------------- self.json

def test_self_json_schema_and_mode(world):
    s = status.write_self(installed=INSTALLED, latest_green=HEAD, checked_at="2026-12-03T10:00:00Z")
    path = world.tmp / "status" / "self.json"
    assert json.loads(path.read_text()) == s == {
        "schema": 1, "installed": INSTALLED, "latest_green": HEAD, "checked_at": "2026-12-03T10:00:00Z"}
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert status.read_self() == s
    assert status.write_self(installed=None)["latest_green"] is None   # a write replaces, it does not merge


def test_self_json_rejects_unknown_fields_and_bad_values(world):
    with pytest.raises(TypeError):
        status.write_self(installed=INSTALLED, token="x")
    with pytest.raises(TypeError):
        status.write_self(schema=2)
    for bad in ({"installed": "nope"}, {"latest_green": "A" * 40}, {"checked_at": "yesterday"}):
        with pytest.raises(ValueError):
            status.write_self(**bad)
    assert not os.path.exists(world.tmp / "status" / "self.json")


def test_a_damaged_self_json_reads_as_all_null(world):
    (world.tmp / "status").mkdir()
    (world.tmp / "status" / "self.json").write_text(json.dumps({"installed": "nope", "latest_green": HEAD}))
    assert status.read_self() == {"schema": 1, "installed": None, "latest_green": HEAD, "checked_at": None}
    (world.tmp / "status" / "self.json").write_text("not json")
    assert status.read_self()["installed"] is None


def test_the_id_self_is_reserved():
    with pytest.raises(registry.RegistryError, match="reserved"):
        registry.parse_line("self name=X mode=release repo=example/x src=/srv/apps/x dest=/opt/x service=x "
                            "user=x health=http://127.0.0.1:1/h", 1)


# ---------------------------------------------------------------- the poll

@pytest.fixture
def run(world):
    """One poll run over one adopted release-mode project (at INSTALLED, so it is current)."""
    p = registry.parse_line(LINE, 1)
    status.write(p, running=INSTALLED, result="deployed")
    deploys, heads = [], {"sample": INSTALLED}
    world.p, world.deploys, world.heads = p, deploys, heads

    def deploy(pr, sha):
        deploys.append(sha)
        status.write(pr, running=sha, previous=INSTALLED, result="deployed", commits=1)
        return Outcome.DEPLOYED

    def go(**over):
        kw = dict(remote_head=lambda pr: heads[pr.id], deploy=deploy, fetch=world.gh, now=lambda: world.t[0],
                  checkout=types.SimpleNamespace(dirty=lambda pr: False, fetch=lambda pr: None,
                                                 manifest=lambda pr, sha: MANIFEST),
                  self_probe=world.probe)
        kw.update(over)
        return poll.run_once({"sample": p}, {"GITHUB_TOKEN": TOKEN}, **kw)

    world.run = go
    return world


def self_json(w):
    return json.loads((w.tmp / "status" / "self.json").read_text())


def test_the_poll_records_behind_only_for_a_green_head(run):
    run.run()
    assert self_json(run) == {"schema": 1, "installed": INSTALLED, "latest_green": HEAD,
                              "checked_at": "2026-12-03T10:00:00Z"}
    run.t[0] += 300
    run.probe.head = NEWER                                            # a head that is not green yet
    run.gh.runs[NEWER] = [("test", "in_progress", None)]
    run.run()
    assert self_json(run)["latest_green"] is None and self_json(run)["installed"] == INSTALLED


def test_the_poll_records_current_for_the_installed_head(run):
    run.probe.head = INSTALLED
    run.run()
    assert self_json(run)["installed"] == INSTALLED and self_json(run)["latest_green"] is None
    assert run.gh.calls == []                                         # no GitHub call for a current install


@pytest.mark.parametrize("what", ["no_commit", "no_remote", "github_down"])
def test_the_poll_records_unknown_without_guessing(run, what):
    if what == "no_commit":
        run.probe.installed = None
    elif what == "no_remote":
        run.probe.head_error = RuntimeError("git ls-remote exited 128")
    else:
        run.gh.status = 503
    run.run()
    d = self_json(run)
    assert d["latest_green"] is None
    assert d["installed"] == (None if what == "no_commit" else INSTALLED)


def test_the_poll_asks_github_once_per_head_across_runs(run):
    for _ in range(4):
        run.run()
        run.t[0] += 300
    assert len(run.gh.calls) == 1
    assert json.loads((run.tmp / "state" / "poll.json").read_text())["self_update"]["head"] == HEAD


def test_the_check_runs_once_per_run_not_once_per_project(run):
    run.p2 = dataclasses.replace(run.p, id="other", dest="/opt/other", src="/srv/apps/other")
    status.write(run.p2, running=INSTALLED, result="deployed")
    run.heads["other"] = INSTALLED
    poll.run_once({"sample": run.p, "other": run.p2}, {}, remote_head=lambda pr: run.heads[pr.id],
                  deploy=None, fetch=run.gh, now=lambda: run.t[0], self_probe=run.probe)
    assert run.probe.asked == [REPO]


def test_a_failing_check_leaves_the_apps_and_the_heartbeat_alone(run, caplog):
    run.probe.commit_error = RuntimeError("boom")
    run.heads["sample"] = NEWER
    run.gh.runs[NEWER] = GREEN
    with caplog.at_level("ERROR", logger="hadeploy.poll"):
        events = run.run()
    assert run.deploys == [NEWER] and [e.kind for e in events] == ["deployed"]
    hb = json.loads((run.tmp / "status" / "heartbeat.json").read_text())
    assert hb["ok"] is True and hb["problems"] == []
    assert (run.tmp / "status" / "registry.json").exists()
    assert any("self update check failed" in r.getMessage() for r in caplog.records)
    assert not (run.tmp / "status" / "self.json").exists()


def test_a_check_that_cannot_write_its_file_leaves_the_heartbeat_alone(run, monkeypatch):
    monkeypatch.setattr(status, "write_self", lambda **kw: (_ for _ in ()).throw(OSError("read-only")))
    run.run()
    assert json.loads((run.tmp / "status" / "heartbeat.json").read_text())["ok"] is True


def test_a_bad_head_for_one_app_does_not_stop_the_check(run):
    run.heads["sample"] = "not a sha"
    run.run()
    assert self_json(run)["latest_green"] == HEAD


def test_the_poll_without_a_probe_does_not_look(run):
    run.run(self_probe=None)
    assert not (run.tmp / "status" / "self.json").exists() and run.gh.calls == []


def test_a_dry_run_does_not_look_or_write(run):
    run.run(dry_run=True)
    assert not (run.tmp / "status" / "self.json").exists() and run.probe.asked == []
    assert not (run.tmp / "state" / "poll.json").exists()


def test_the_check_runs_even_with_no_release_projects(run):
    poll.run_once({}, {}, remote_head=None, deploy=None, fetch=run.gh, now=lambda: run.t[0],
                  self_probe=run.probe)
    assert self_json(run)["latest_green"] == HEAD


def test_nothing_the_check_writes_carries_the_token(run):
    run.run()
    blob = ""
    for root, _dirs, names in os.walk(run.tmp):
        for n in names:
            blob += (open(os.path.join(root, n), errors="replace").read())
    assert TOKEN not in blob and "ghp_" not in blob


def test_the_check_installs_nothing(run, monkeypatch):
    """The only subprocess the real probe starts is a read-only `git ls-remote`."""
    calls = []
    monkeypatch.setattr(selfupdate.subprocess, "run", lambda cmd, **kw: (
        calls.append(cmd), types.SimpleNamespace(returncode=0, stdout=f"{HEAD}\trefs/heads/main\n"))[1])
    assert selfupdate.remote_head(REPO) == HEAD
    assert [c[c.index("ls-remote")] for c in calls] == ["ls-remote"]
    assert not {"pull", "fetch", "merge", "reset", "checkout", "clone"} & set(calls[0])


# ---------------------------------------------------------------- the entity

def update_components(d):
    return {k: c for k, c in d["cmps"].items() if c.get("p") == "update"}


def test_discovery_has_exactly_one_update_component_and_no_way_to_install(world):
    p = registry.parse_line(LINE, 1)
    for projects in ({}, {"sample": p}):
        d = discovery.device_payload(projects, "homelab/deploy")
        ups = update_components(d)
        assert list(ups) == ["self_update"]
        c = ups["self_update"]
        assert c["stat_t"] == "homelab/deploy/self/state"
        assert c["unique_id"] == "ha_deploy_self_update" and c["default_entity_id"] == "update.deploy_self"
        assert not [k for k in c if "cmd" in k or "command" in k or "install" in k or k in ("pl_inst", "payload_install")]
    d = discovery.device_payload({}, "homelab/deploy", device_id="rack-2_deploy")
    assert d["cmps"]["self_update"]["unique_id"] == "rack-2_deploy_self_update"


def test_the_update_component_is_not_dropped_as_a_stale_one(world):
    prev = {"self_update": "update", "x_btn_deploy": "button"}
    d = discovery.device_payload({}, "homelab/deploy", prev)
    assert d["cmps"]["self_update"]["stat_t"] == "homelab/deploy/self/state"
    assert d["cmps"]["x_btn_deploy"] == {"p": "button"}


class Recorder:
    def __init__(self):
        self.sent = []

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, qos, retain))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=None: None, is_published=lambda: True)

    def disconnect(self):
        pass

    def loop_stop(self):
        pass


ENV = {"MQTT_HOST": "192.0.2.10", "MQTT_USER": "ha-deploy", "MQTT_PASSWORD": "not-a-real-password"}


def test_notify_publishes_the_self_state_retained_and_an_idle_run_does_not_connect(world):
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=HEAD)
    rec, made = Recorder(), []
    factory = lambda env: (made.append(1), rec)[1]  # noqa: E731
    assert notify.publish(ENV, [], factory, projects={}) == 0 and made == []            # idle: no connection
    notify.publish(ENV, [], factory, projects={}, self_state=True)
    [(topic, payload, qos, retain)] = rec.sent
    assert (topic, qos, retain) == ("homelab/deploy/self/state", 1, True)
    assert json.loads(payload)["latest_version"] == "bbbbbbb"


def test_the_listener_publishes_the_self_state_at_start(world):
    pytest.importorskip("paho.mqtt.client")
    write_commit(world)
    status.write_self(installed=INSTALLED, latest_green=HEAD)
    published = []
    lst = object.__new__(listener.Listener)
    lst.projects, lst.running, lst.base = {}, {}, "homelab/deploy"
    lst.client = types.SimpleNamespace(publish=lambda topic, payload=None, **kw: published.append((topic, payload, kw)))
    lst.publish_everything()
    [(topic, payload, kw)] = published
    assert topic == "homelab/deploy/self/state" and kw == {"qos": 1, "retain": True}
    assert json.loads(payload)["installed_version"] == "aaaaaaa"


def test_cli_poll_republishes_the_self_state_only_when_it_changed(world, monkeypatch, tmp_path):
    write_commit(world)
    seen = []
    monkeypatch.setattr(cli, "ENV_FILE", str(tmp_path / "missing.env"))
    monkeypatch.setattr(notify, "publish", lambda env, events, **kw: seen.append(kw["self_state"]))
    changes = iter([True, False])

    def fake_run_once(projects, env, **kw):
        assert isinstance(kw["self_probe"], selfupdate.Probe)
        if next(changes):
            status.write_self(installed=INSTALLED, latest_green=HEAD)
        return [Event("stuck", None, {"reason": "x", "detail": "y"})]

    monkeypatch.setattr(poll, "run_once", fake_run_once)
    assert cli.cmd_poll({}, False) == 0
    assert cli.cmd_poll({}, False) == 0
    assert seen == [True, False]


# ---------------------------------------------------------------- install.sh: the COMMIT file

INSTALL_SH = os.path.join(os.path.dirname(__file__), "..", "install.sh")


def record_commit_function():
    text = open(INSTALL_SH, encoding="utf-8").read()
    m = re.search(r"^record_commit\(\) \{\n.*?^\}\n", text, re.M | re.S)
    assert m, "install.sh has no record_commit function"
    return m.group(0)


@pytest.fixture
def installer(tmp_path):
    """Run install.sh's record_commit against a checkout and a stand-in for /opt/ha-deploy."""
    prefix, here = tmp_path / "prefix", tmp_path / "checkout"
    prefix.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(here)], check=True)
    (here / "hadeploy").mkdir()
    (here / "hadeploy" / "__init__.py").write_text("VERSION = '0'\n")
    git(here, "add", "-A")
    git(here, "commit", "-q", "-m", "A")
    w = types.SimpleNamespace(prefix=prefix, here=here, commit=prefix / "COMMIT")

    def run():
        script = f'PREFIX={prefix}\nHERE={here}\n{record_commit_function()}\nrecord_commit\n'
        r = subprocess.run(["sh", "-c", script], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
        return r.stdout

    w.run = run
    return w


def test_install_records_the_sha_the_checkout_and_the_repo(installer, monkeypatch):
    git(installer.here, "remote", "add", "origin", "https://github.com/example/ha-deploy.git")
    installer.run()
    sha = git(installer.here, "rev-parse", "HEAD")
    assert installer.commit.read_text() == f"{sha}\n{installer.here}\nexample/ha-deploy\n"
    assert stat.S_IMODE(os.stat(installer.commit).st_mode) == 0o644
    assert not (installer.prefix / "COMMIT.new").exists()
    monkeypatch.setattr(selfupdate, "TRUSTED_UID", os.getuid())      # as root in CI, the owner is root anyway
    assert selfupdate.read_commit(str(installer.commit)) == selfupdate.Installed(
        sha, str(installer.here), "example/ha-deploy")                # what install.sh writes, read_commit reads


@pytest.mark.parametrize("url", [
    "https://github.com/example/ha-deploy.git", "https://github.com/example/ha-deploy",
    "https://github.com/example/ha-deploy/", "git@github.com:example/ha-deploy.git",
    "ssh://git@github.com/example/ha-deploy.git", "git@github.com:example/ha-deploy",
])
def test_install_parses_the_usual_github_origin_urls(installer, url):
    git(installer.here, "remote", "add", "origin", url)
    installer.run()
    assert installer.commit.read_text().splitlines()[2] == "example/ha-deploy"


@pytest.mark.parametrize("url", [
    "https://gitlab.com/example/ha-deploy.git", "https://user:secret@github.com/example/ha-deploy.git",
    "https://github.com/example", "https://github.com/example/ha deploy", "/srv/origin/app.git",
    "https://github.com.example.net/example/ha-deploy",
])
def test_install_records_nothing_for_an_origin_it_cannot_read_as_owner_and_name(installer, url):
    git(installer.here, "remote", "add", "origin", url)
    installer.run()
    assert not installer.commit.exists()


def test_install_records_nothing_without_an_origin(installer):
    installer.run()
    assert not installer.commit.exists()


def test_install_records_nothing_for_a_dirty_checkout(installer):
    git(installer.here, "remote", "add", "origin", "https://github.com/example/ha-deploy.git")
    (installer.here / "hadeploy" / "__init__.py").write_text("VERSION = 'edited'\n")
    installer.run()
    assert not installer.commit.exists()
    git(installer.here, "checkout", "--", ".")
    (installer.here / "stray.txt").write_text("untracked\n")
    installer.run()
    assert not installer.commit.exists()


def test_install_records_nothing_outside_a_git_repository(installer, tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "hadeploy").mkdir()
    installer.here = plain
    script = f'PREFIX={installer.prefix}\nHERE={plain}\n{record_commit_function()}\nrecord_commit\n'
    assert subprocess.run(["sh", "-c", script], capture_output=True, text=True).returncode == 0
    assert not installer.commit.exists()


def test_install_removes_the_old_record_before_it_installs_anything():
    text = open(INSTALL_SH, encoding="utf-8").read()
    rm = text.index('rm -f "$PREFIX/COMMIT"')
    assert rm < text.index('cp -r "$HERE/hadeploy"') < text.index("\nrecord_commit\n")
