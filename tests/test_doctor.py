"""`ha-deploy doctor` and the release-mode half of `ha-deploy list` (hadeploy/cli.py)."""
import fcntl
import json
import os
import types

import pytest

from hadeploy import cli, github, holds, jobs, notify, registry, status

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/{name} '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz')
REL2 = ('other name="Other" mode=release repo=example/other src=/srv/apps/other dest=/opt/{name} '
        'service=other user=other health=http://127.0.0.1:8901/healthz')
RECIPE = 'plain name="Plain" src=/srv/apps/plain recipe=copy service=plain dest=/opt/plain files=app.py'
A = "a" * 40
B = "b" * 40
C = "c" * 40
AT = "2026-12-05T10:00:00Z"
T0 = notify._epoch(AT)


class GitHub:
    """Stands in for github.http_fetch and answers the question about the request limit."""

    def __init__(self, status=200, limit=5000, remaining=4990, body=None):
        self.status, self.calls = status, []
        self.body = body if body is not None else {
            "resources": {"core": {"limit": limit, "remaining": remaining, "reset": T0 + 600}}}

    def __call__(self, url, token):
        self.calls.append((url, token))
        return self.status, self.body if self.status == 200 else None


@pytest.fixture
def world(tmp_path, monkeypatch):
    for sub in ("state", "status", "proc", "dest"):
        (tmp_path / sub).mkdir()
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    monkeypatch.setattr(cli, "PROC", str(tmp_path / "proc"))
    monkeypatch.setattr(cli, "CRONTAB", str(tmp_path / "crontab"))
    monkeypatch.setattr(cli, "LOGROTATE_PATH", str(tmp_path / "sbin"))
    monkeypatch.setattr(cli, "TIOCSTI", str(tmp_path / "tiocsti"))
    (tmp_path / "tiocsti").write_text("0\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(github, "http_fetch", GitHub())
    return tmp_path


def project(world, line, name, sub):
    """The registry's project, with its dest (and src) moved into the test's directory."""
    p = registry.parse_line(line.format(name=name), 1)
    return registry.Project(**{**p.__dict__, "dest": str(world / sub), "src": str(world / "src")})


def release(world, line=REL, sub="dest"):
    return project(world, line, "sample" if line is REL else "other", sub)


def heartbeat(world, at=AT, ok=True, problems=()):
    (world / "status" / "heartbeat.json").write_text(
        json.dumps({"schema": 1, "at": at, "ok": ok, "problems": list(problems)}))


def event(at):
    return {"topic": "homelab/deploy/sample/event",
            "payload": {"kind": "deployed", "project": "sample", "at": at}}


# ---------------------------------------------------------------- crond

def test_crond_running(world):
    (world / "proc" / "12").mkdir()
    (world / "proc" / "12" / "comm").write_text("crond\n")
    (world / "proc" / "self").mkdir()
    assert cli._doctor_crond() == ("OK", "running (pid 12)")


def test_crond_not_running_fails(world):
    (world / "proc" / "12").mkdir()
    (world / "proc" / "12" / "comm").write_text("sshd\n")
    level, detail = cli._doctor_crond()
    assert level == "FAIL" and "crond is not running" in detail


def test_crond_cannot_be_looked_for_warns(world, monkeypatch):
    monkeypatch.setattr(cli, "PROC", str(world / "no-proc"))
    level, detail = cli._doctor_crond()
    assert level == "WARN" and "cannot look for crond" in detail


# ---------------------------------------------------------------- crontab

def test_crontab_with_a_poll_line(world):
    (world / "crontab").write_text("# note\n*/5 * * * * /usr/local/bin/ha-deploy poll >>/x 2>&1\n")
    assert cli._doctor_crontab()[0] == "OK"


def test_crontab_commented_out_or_missing_fails(world):
    assert cli._doctor_crontab()[0] == "FAIL"                         # no file
    (world / "crontab").write_text("#*/5 * * * * /usr/local/bin/ha-deploy poll\n")
    level, detail = cli._doctor_crontab()
    assert level == "FAIL" and "commented out" in detail
    (world / "crontab").write_text("0 3 * * * /bin/true\n")
    level, detail = cli._doctor_crontab()
    assert level == "FAIL" and "no ha-deploy poll line" in detail


def test_unreadable_crontab_is_a_warning(world, monkeypatch):
    def deny(*a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr("builtins.open", deny)
    level, detail = cli._doctor_crontab()
    assert level == "WARN" and "cannot be read as deploy" in detail


# ---------------------------------------------------------------- heartbeat

def test_heartbeat_fresh_and_clean(world):
    heartbeat(world)
    assert cli._doctor_heartbeat(T0 + 120) == ("OK", "last run 2m ago, no problems")


def test_heartbeat_with_problems_warns(world):
    heartbeat(world, ok=False, problems=["mqtt", "stuck_ci"])
    level, detail = cli._doctor_heartbeat(T0 + 60)
    assert level == "WARN" and "mqtt, stuck_ci" in detail


def test_heartbeat_old_or_missing_fails(world):
    level, detail = cli._doctor_heartbeat(T0)
    assert level == "FAIL" and "no poll run has finished" in detail
    heartbeat(world)
    level, detail = cli._doctor_heartbeat(T0 + 31 * 60)
    assert level == "FAIL" and "31m ago" in detail
    assert cli._doctor_heartbeat(T0 + 29 * 60)[0] == "OK"
    (world / "status" / "heartbeat.json").write_text('{"at": "yesterday"}')
    assert cli._doctor_heartbeat(T0)[0] == "FAIL"


def test_heartbeat_unreadable_warns_and_future_warns(world):
    (world / "status" / "heartbeat.json").write_text("{not json")
    level, detail = cli._doctor_heartbeat(T0)
    assert level == "WARN" and "unreadable" in detail
    heartbeat(world)
    assert cli._doctor_heartbeat(T0 - 3600)[0] == "WARN"


# ---------------------------------------------------------------- outbox

def test_outbox_empty_or_absent_is_ok(world):
    assert cli._doctor_outbox(T0) == ("OK", "empty")
    (world / "state" / "outbox.json").write_text("[]")
    assert cli._doctor_outbox(T0) == ("OK", "empty")


def test_outbox_with_events_warns_with_count_and_age(world):
    (world / "state" / "outbox.json").write_text(json.dumps([event(AT), event("2026-12-05T10:30:00Z")]))
    level, detail = cli._doctor_outbox(T0 + 3600)
    assert level == "WARN" and detail.startswith("2 events waiting, the oldest 60m old")


def test_outbox_stuck_for_hours_fails(world):
    (world / "state" / "outbox.json").write_text(json.dumps([event(AT)]))
    assert cli._doctor_outbox(T0 + 7 * 3600)[0] == "FAIL"
    assert cli._doctor_outbox(T0 + 5 * 3600)[0] == "WARN"


def test_outbox_unreadable_warns(world):
    (world / "state" / "outbox.json").write_text("garbage")
    assert cli._doctor_outbox(T0)[0] == "WARN"


# ---------------------------------------------------------------- build lock

def hold_lock(world, record=None):
    fd = os.open(world / "state" / "build.lock", os.O_RDWR | os.O_CREAT, 0o640)
    fcntl.flock(fd, fcntl.LOCK_EX)
    if record is not None:
        os.write(fd, json.dumps(record).encode())
    return fd


def test_build_lock_free(world):
    assert cli._doctor_build_lock() == ("OK", "free")          # no file yet
    (world / "state" / "build.lock").write_text("")
    assert cli._doctor_build_lock() == ("OK", "free")          # a file nobody holds
    (world / "state" / "build.lock").write_text(json.dumps({"pid": os.getpid(), "started": 1}))
    assert cli._doctor_build_lock() == ("OK", "free")          # a leftover record is not a held lock


def test_build_lock_held_by_a_recorded_poll_run(world):
    fd = hold_lock(world, {"pid": os.getpid(), "started": __import__("time").time() - 120})
    try:
        level, detail = cli._doctor_build_lock()
    finally:
        os.close(fd)
    assert level == "OK" and f"held by poll run pid {os.getpid()} for 2m" in detail


def test_build_lock_held_for_too_long_fails(world):
    fd = hold_lock(world, {"pid": os.getpid(), "started": __import__("time").time() - 3600})
    try:
        level, detail = cli._doctor_build_lock()
    finally:
        os.close(fd)
    assert level == "FAIL" and "for 60m" in detail


def test_build_lock_held_by_an_unrecorded_job_warns(world):
    fd = hold_lock(world)
    try:
        level, detail = cli._doctor_build_lock()
    finally:
        os.close(fd)
    assert level == "WARN" and "left no record" in detail


def test_build_lock_that_cannot_be_opened_warns(world, monkeypatch):
    real_open = os.open

    def deny(path, *a, **k):
        if str(path).endswith("build.lock"):
            raise PermissionError(13, "Permission denied")
        return real_open(path, *a, **k)
    monkeypatch.setattr(os, "open", deny)
    level, detail = cli._doctor_build_lock()
    assert level == "WARN" and "cannot be opened: Permission denied" in detail


# ---------------------------------------------------------------- logrotate

def test_logrotate_found_on_path_or_in_sbin(world, monkeypatch):
    (world / "sbin").mkdir()
    exe = world / "sbin" / "logrotate"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    assert cli._doctor_logrotate() == ("OK", str(exe))          # only the sbin fallback has it


def test_logrotate_missing_warns(world):
    level, detail = cli._doctor_logrotate()
    assert level == "WARN" and "logrotate is not installed" in detail


# ---------------------------------------------------------------- GITHUB_TOKEN

def test_token_warning_needs_two_release_projects_and_no_token(world):
    one = {"sample": release(world)}
    two = {**one, "other": release(world, REL2)}
    assert cli._doctor_token(one, {})[0] == "OK"
    level, detail = cli._doctor_token(two, {})
    assert level == "WARN" and "unauthenticated" in detail
    assert cli._doctor_token(two, {"GITHUB_TOKEN": "  "})[0] == "WARN"
    level, detail = cli._doctor_token(two, {"GITHUB_TOKEN": "ghp_SECRETVALUE"})
    assert level == "OK" and "SECRET" not in detail and "ghp_" not in detail


def two_projects(world):
    return {"sample": release(world), "other": release(world, REL2)}


def ask(world, monkeypatch, env, **answer):
    gh = GitHub(**answer)
    monkeypatch.setattr(github, "http_fetch", gh)
    level, detail = cli._doctor_token(two_projects(world), env)
    assert "SECRET" not in detail and "ghp_" not in detail
    return level, detail, gh


TOKEN = {"GITHUB_TOKEN": "ghp_SECRETVALUE"}


def test_a_token_github_accepts_is_ok(world, monkeypatch):
    level, detail, gh = ask(world, monkeypatch, TOKEN)
    assert level == "OK" and "4990 of 5000" in detail
    assert gh.calls == [("https://api.github.com/rate_limit", "ghp_SECRETVALUE")]     # which costs no request


def test_a_token_github_rejects_fails(world, monkeypatch):
    """With it, no release-mode project deploys."""
    level, detail, _ = ask(world, monkeypatch, TOKEN, status=401)
    assert level == "FAIL" and "401" in detail and "remove it" in detail


@pytest.mark.parametrize("answer", [
    {"status": 0}, {"status": 503}, {"body": []}, {"body": {"resources": {"core": {"limit": "x"}}}}])
def test_a_token_that_could_not_be_checked_warns(world, monkeypatch, answer):
    level, detail, _ = ask(world, monkeypatch, TOKEN, **answer)
    assert level == "WARN" and "not checked" in detail


@pytest.mark.parametrize("env, limit", [(TOKEN, 5000), ({}, 60)])
def test_a_used_up_request_limit_warns_and_says_until_when(world, monkeypatch, env, limit):
    level, detail, _ = ask(world, monkeypatch, env, limit=limit, remaining=0)
    assert level == "WARN" and f"0 of {limit}" in detail and "10:10 UTC" in detail and "wait" in detail


def test_without_a_token_the_requests_left_are_named(world, monkeypatch):
    level, detail, gh = ask(world, monkeypatch, {}, limit=60, remaining=12)
    assert level == "WARN" and "unauthenticated" in detail and "12 of 60" in detail
    assert gh.calls[0][1] is None
    level, detail, _ = ask(world, monkeypatch, {}, status=0)
    assert level == "WARN" and "unauthenticated" in detail


def test_github_is_not_asked_when_no_token_is_needed(world, monkeypatch):
    gh = GitHub()
    monkeypatch.setattr(github, "http_fetch", gh)
    assert cli._doctor_token({"sample": release(world)}, {})[0] == "OK" and gh.calls == []


def test_recipe_projects_do_not_count_for_the_token(world):
    recipe = project(world, RECIPE, "plain", "d")
    projects = {"plain": recipe, "sample": release(world)}
    assert cli._doctor_token(projects, {})[0] == "OK"


# ---------------------------------------------------------------- release-mode projects

def test_project_not_adopted_warns(world):
    level, detail = cli._doctor_project(release(world))
    assert level == "WARN" and "ha-deploy adopt sample" in detail


def test_project_current_matching_running_is_ok(world):
    p = release(world)
    status.write(p, running=A, result="adopted")
    os.symlink(f"releases/{A}", world / "dest" / "current")
    level, detail = cli._doctor_project(p)
    assert level == "OK" and "matches running aaaaaaa" in detail
    holds.set(p, "pausing", "cli")
    assert cli._doctor_project(p)[1].endswith("(held)")


def test_project_current_mismatch_missing_or_no_running_fails(world):
    p = release(world)
    status.write(p, running=A, result="deployed")
    level, detail = cli._doctor_project(p)
    assert level == "FAIL" and "cannot be read" in detail                    # no link at all
    os.symlink(f"releases/{B}", world / "dest" / "current")
    level, detail = cli._doctor_project(p)
    assert level == "FAIL" and f"points at releases/{B}" in detail
    status.write(p, running=None)
    level, detail = cli._doctor_project(p)
    assert level == "FAIL" and "no running release" in detail


# ---------------------------------------------------------------- check (config)

def fake_check(monkeypatch, rc, text):
    def run(projects, env):
        print(text)
        return rc
    monkeypatch.setattr(cli, "cmd_check", run)


def test_config_reuses_check_in_three_outcomes(world, monkeypatch):
    projects = {"sample": release(world)}
    fake_check(monkeypatch, 0, "registry OK: 1 projects (sample)\nenv OK")
    assert cli._doctor_config(projects, {}) == ("OK", "1 projects, env file read")
    fake_check(monkeypatch, 0, "registry OK\n  WARNING sample: no checkout at /srv\nenv OK")
    level, detail = cli._doctor_config(projects, {})
    assert level == "WARN" and "WARNING sample: no checkout" in detail and "env OK" not in detail
    fake_check(monkeypatch, 1, "env missing: ['MQTT_HOST']")
    level, detail = cli._doctor_config(projects, {})
    assert level == "FAIL" and "env missing" in detail


def test_config_check_that_cannot_run_warns(world, monkeypatch):
    def boom(projects, env):
        raise FileNotFoundError("doas")
    monkeypatch.setattr(cli, "cmd_check", boom)
    level, detail = cli._doctor_config({}, {})
    assert level == "WARN" and "could not run" in detail


def test_config_check_that_hangs_warns(world, monkeypatch):
    import time
    monkeypatch.setattr(cli, "CHECK_TIMEOUT", 1)
    monkeypatch.setattr(cli, "cmd_check", lambda projects, env: time.sleep(10))
    level, detail = cli._doctor_config({}, {})
    assert level == "WARN" and "no result within 1s" in detail


# ---------------------------------------------------------------- the whole command

def setup_host(world, monkeypatch, token="ghp_SECRETVALUE"):
    (world / "etc").mkdir()
    reg = world / "etc" / "projects.conf"
    reg.write_text(REL.format(name="sample") + "\n" + REL2.format(name="other") + "\n")
    env = world / "etc" / "ha-deploy.env"
    env.write_text("MQTT_HOST=192.0.2.10\nMQTT_USER=u\nMQTT_PASSWORD=p\n" + (f"GITHUB_TOKEN={token}\n" if token else ""))
    monkeypatch.setattr(cli, "REGISTRY", str(reg))
    monkeypatch.setattr(cli, "ENV_FILE", str(env))
    real_load = registry.load
    moved = {"sample": "dest", "other": "dest2"}

    def load(path):                    # the registry requires /opt/ destinations; the test uses its own
        projects = real_load(path)
        return {k: registry.Project(**{**p.__dict__, "dest": str(world / moved[k])}) for k, p in projects.items()}
    monkeypatch.setattr(registry, "load", load)
    monkeypatch.setattr(cli, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1)))
    (world / "dest2").mkdir()


def test_doctor_prints_one_line_per_check_and_exits_1_on_a_fail(world, monkeypatch, capsys):
    setup_host(world, monkeypatch)
    assert cli.cmd_doctor() == 1                         # no crond, no crontab, no heartbeat here
    out = capsys.readouterr().out
    for name in ("config", "crond", "crontab", "heartbeat", "outbox", "build lock", "logrotate",
                 "terminal", "github token", "project sample", "project other"):
        assert f"  {name}: " in out
    levels = [ln.split()[0] for ln in out.splitlines() if ln.split()[0] in ("OK", "WARN", "FAIL")]
    assert levels == ["WARN", "FAIL", "FAIL", "FAIL", "OK", "OK", "WARN", "OK", "OK", "WARN", "WARN"]
    assert "ghp_" not in out and "SECRETVALUE" not in out
    assert out.splitlines()[-1] == "11 checks: 3 failed, 4 warnings"


def test_doctor_exits_0_when_nothing_failed(world, monkeypatch, capsys):
    setup_host(world, monkeypatch)
    (world / "proc" / "7").mkdir()
    (world / "proc" / "7" / "comm").write_text("crond\n")
    (world / "crontab").write_text("*/5 * * * * /usr/local/bin/ha-deploy poll\n")
    monkeypatch.setattr(cli.time, "time", lambda: T0 + 60)
    heartbeat(world)
    for pid in ("sample", "other"):
        p = registry.load(cli.REGISTRY)[pid]
        status.write(p, running=A, result="adopted")
        os.makedirs(p.dest, exist_ok=True)
        os.symlink(f"releases/{A}", os.path.join(p.dest, "current"))
    assert cli.cmd_doctor() == 0
    out = capsys.readouterr().out
    assert "FAIL" not in out and "checks: 0 failed" in out


def test_doctor_with_an_unreadable_registry_fails_the_config_line(world, monkeypatch, capsys):
    setup_host(world, monkeypatch)
    monkeypatch.setattr(cli, "REGISTRY", str(world / "etc" / "missing.conf"))
    assert cli.cmd_doctor() == 1
    out = capsys.readouterr().out
    assert "FAIL  config: cannot use the registry" in out and "github token" not in out


def test_doctor_with_an_unreadable_env_file_fails_the_config_line(world, monkeypatch, capsys):
    setup_host(world, monkeypatch)
    monkeypatch.setattr(cli, "ENV_FILE", str(world / "etc" / "missing.env"))
    assert cli.cmd_doctor() == 1
    assert "FAIL  config: cannot read" in capsys.readouterr().out


def test_a_probe_that_raises_becomes_a_warning(world, monkeypatch):
    setup_host(world, monkeypatch)
    monkeypatch.setattr(cli, "_doctor_logrotate", lambda: 1 / 0)
    results = cli.doctor_results({}, {}, T0)
    assert ("WARN", "logrotate", "could not run: ZeroDivisionError: division by zero") in results


# ---------------------------------------------------------------- list

def list_registry(world):
    (world / "src").mkdir()
    return {"plain": project(world, RECIPE, "plain", "d"), "sample": release(world)}


def test_list_json_has_both_kinds(world, capsys):
    projects = list_registry(world)
    p = projects["sample"]
    status.write(p, running=A, target=B, result="deployed", bad=[C, C],
                 waiting={"reason": "ci_pending", "since": AT})
    holds.set(p, "wait for the vendor", "cli", now=lambda: AT)
    assert cli.cmd_list(projects, as_json=True) == 0
    rows = {r["id"]: r for r in json.loads(capsys.readouterr().out)}
    assert rows["plain"]["mode"] == "recipe" and rows["plain"]["recipe"] == "copy"
    assert set(rows["plain"]) >= {"checkout", "deployed", "origin", "behind", "dirty", "error"}
    s = rows["sample"]
    assert (s["mode"], s["running"], s["target"], s["waiting"], s["held"], s["bad"], s["result"]) == \
        ("release", A, B, "ci_pending", True, 2, "deployed")
    assert s["hold"]["reason"] == "wait for the vendor" and s["waiting_since"] == AT


def test_list_json_release_project_before_adoption(world, capsys):
    p = release(world)
    assert cli.cmd_list({"sample": p}, as_json=True) == 0
    row = json.loads(capsys.readouterr().out)[0]
    assert (row["running"], row["target"], row["waiting"], row["held"], row["bad"], row["result"]) == \
        (None, None, None, False, 0, None)


def test_list_table_shows_recipe_columns_for_recipe_and_release_columns_for_release(world, capsys):
    projects = list_registry(world)
    status.write(projects["sample"], running=A, result="rolled_back", bad=[C],
                 waiting={"reason": "ci_failed", "since": AT})
    assert cli.cmd_list(projects) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0].split() == ["project", "recipe", "checkout", "deployed", "origin", "behind", "dirty"]
    assert out[1].startswith("plain") and "no checkout" in out[1]
    assert out[2] == ""
    assert out[3].split() == ["project", "running", "target", "waiting", "held", "bad", "result"]
    assert out[4].split() == ["sample", "aaaaaaa", "None", "ci_failed", "no", "1", "rolled_back"]


def test_list_table_with_only_recipe_projects_is_unchanged(world, capsys):
    projects = {"plain": list_registry(world)["plain"]}
    assert cli.cmd_list(projects) == 0
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 2 and out[0].startswith("project            recipe checkout deployed origin   behind dirty")


# ---------------------------------------------------------------- typing into root's terminal

@pytest.mark.parametrize("value, level", [("1\n", "WARN"), ("0\n", "OK")])
def test_doctor_warns_when_the_kernel_lets_a_process_type_into_its_terminal(world, monkeypatch, value, level):
    path = world / "legacy_tiocsti"
    path.write_text(value)
    monkeypatch.setattr(cli, "TIOCSTI", str(path))
    [(got, detail)] = [(lv, d) for lv, name, d in cli.doctor_results({}, {}, T0) if name == "terminal"]
    assert got == level and (level == "OK" or "dev.tty.legacy_tiocsti=0" in detail)


@pytest.mark.parametrize("kernel, level", [("6.1.0-13-amd64", "WARN"), ("5.15.0", "WARN"), ("6.2.0", "OK"),
                                           ("6.12.1-lts", "OK"), ("odd", "OK")])
def test_doctor_warns_about_a_kernel_too_old_for_the_setting(world, monkeypatch, kernel, level):
    monkeypatch.setattr(cli, "TIOCSTI", str(world / "missing"))
    monkeypatch.setattr(cli.os, "uname", lambda: types.SimpleNamespace(release=kernel))
    [got] = [lv for lv, name, _ in cli.doctor_results({}, {}, T0) if name == "terminal"]
    assert got == level
