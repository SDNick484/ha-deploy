"""ha-deploy command line (runs as the deploy user).

  ha-deploy serve                         run the MQTT listener (OpenRC does this)
  ha-deploy check                         validate the registry and env file; warn about shippable
                                          top-level files in a checkout that files= doesn't list
                                          (silence deliberate ones with noship=)
  ha-deploy list                          projects with checkout / deployed / remote SHAs
  ha-deploy list --json                   the same as JSON; a release-mode project shows running, target,
                                          waiting reason, hold, the number of bad commits, and last result
                                          (the table shows those too)
  ha-deploy doctor                        read-only health report of the deployer: crond, the poll's cron
                                          line, heartbeat, event outbox, build lock, logrotate, GITHUB_TOKEN
                                          (asks GitHub whether it is accepted, and the requests left),
                                          each release-mode app, and each compose project as the last
                                          poll run found it; OK, WARN, or FAIL per line, exit 1
                                          when any FAIL
  ha-deploy run <id> <action>             run an action locally (same locks as the listener); for a compose
                                          project: `upgrade` pulls newer images, recreates what changed, and
                                          puts the previous images back when that is not healthy (it also
                                          finishes one that was cut off, and is not stopped by a hold), and
                                          `rollback` puts the images before the last upgrade back
  ha-deploy status <id>                   the same as `run <id> status`; for a compose project: its
                                          containers, and what each image's tag points at now in the
                                          registry (reads only, and records nothing)
  ha-deploy baseline <id> [--sha SHA]     record what is installed in /opt today
                                          (default: work it out from /opt and the git history)
  ha-deploy adopt <id> [--sha SHA]        bring an installed release-mode app under the deployer:
                                          build release zero from the commit it reports (or SHA),
                                          snapshot, switch, restart, verify; attended, prints each step
  ha-deploy manifest-check [PATH] [--project ID]
                                          validate a repo's deploy/app.toml; with --project also check it
                                          against that release-mode project's registry pins (exit 0 only
                                          when valid and inside the pins; problems on stderr), and without
                                          PATH read the manifest the registry names, in its checkout
  ha-deploy hold <id> [--reason TEXT]     stop automatic deploys of a release-mode app, or upgrades of a
                                          compose project, until released
  ha-deploy release <id>                  clear that hold
  ha-deploy reset <id> [--yes]            release mode: forget the running release in the state file
                                          (running, target, and waiting become null; previous, bad, result,
                                          and the hold stay) so `adopt` is accepted again; nothing under
                                          the destination, the backups, or /etc is touched
  ha-deploy poll [--dry-run | --fresh]    one poll run (cron does this every 5 minutes): deploy the
                                          newest green commit of every adopted release-mode project
                                          (passing over commits that only change ignore_paths),
                                          skipping held and known-bad ones, then publish failures and
                                          problems over MQTT; --dry-run only reports. It also records
                                          whether ha-deploy itself is behind a green main (notify only:
                                          the update entity and status/self.json; it never installs), and
                                          whether a compose project's images have a newer one, and with
                                          auto=yes installs it once it was there for an hour
  ha-deploy pub <id> <action> [--age S] [--retain] [--raw JSON]
                                          publish a test command (to see what the listener rejects)
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import itertools
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid

from . import ACTIONS, COMPOSE_ACTIONS, ENV_FILE, REGISTRY, discovery, guard, holds, jobs, manifest, mqttclient, registry
from . import DEPLOY_USER


def _blob_sha(path: str) -> str:
    with open(path, "rb") as f:
        data = f.read()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _opt_matches(p: registry.Project, sha: str) -> bool:
    files = [f for f in p.files if f != "node_modules"]
    out = jobs.git(p, "ls-tree", "-r", sha, "--", *files)
    if not out:
        return False
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        mode, kind, blob = meta.split()
        if kind != "blob" or mode == "120000":
            continue
        local = os.path.join(p.dest, path)
        if not os.path.isfile(local) or _blob_sha(local) != blob:
            return False
    return True


def _wheel_commit(p: registry.Project) -> str | None:
    pattern = os.path.join(p.venv or "", "lib", "python3*", "site-packages", "*.dist-info", "direct_url.json")
    name = os.path.basename(p.src).replace("-", "_").lower()
    for path in glob.glob(pattern):
        if os.path.basename(os.path.dirname(path)).lower().startswith(name):
            with open(path, encoding="utf-8") as f:
                commit = json.load(f).get("vcs_info", {}).get("commit_id")
            if commit:
                return commit
    stamp = os.path.join(p.dest, ".deployed-commit")    # written by a project's own installer, if it has one
    if os.path.isfile(stamp):
        with open(stamp, encoding="utf-8") as f:
            return f.read().strip() or None
    return None


def cmd_baseline(p: registry.Project, sha: str | None) -> int:
    if p.mode == "compose":
        print(f"{p.id} is a compose project; it has no commit to record", file=sys.stderr)
        return 2
    if sha:
        sha = jobs.git(p, "rev-parse", "--verify", f"{sha}^{{commit}}")
        how = "given"
    elif p.recipe == "wheel":
        sha, how = _wheel_commit(p), "venv metadata"
        if sha:
            sha = jobs.git(p, "rev-parse", "--verify", f"{sha}^{{commit}}")
    else:
        sha, how = None, "matching /opt against history"
        for cand in jobs.git(p, "rev-list", "--max-count=400", f"origin/{p.branch}").splitlines():
            if _opt_matches(p, cand):
                sha = cand
                break
    if not sha:
        print(f"{p.id}: could not determine the installed commit ({how}); "
              f"pass --sha, or run the repo's installer from a clone that belongs to root (not from "
              f"{p.src}, which deploy can change) and use --sha HEAD", file=sys.stderr)
        return 1
    jobs.StateStore(p).update(deployed_sha=sha, deployed_at=jobs.utcnow(), prev_sha=None)
    print(f"{p.id}: baseline {sha[:7]} ({how})")
    return 0


def lint_registry(projects) -> tuple[int, list[str]]:
    """Registry lint: for each copy/node project with a checkout, the shippable top-level
    entries tracked at HEAD that neither files= nor noship= covers. Those are what a deploy
    would silently leave behind. Returns (projects checked, warning lines)."""
    checked, warnings = 0, []
    for p in projects.values():
        if p.recipe not in ("copy", "node") or not os.path.isdir(os.path.join(p.src, ".git")):
            continue          # wheel projects ship what the wheel contains; a missing checkout is reported elsewhere
        try:
            names = jobs.git(p, "ls-tree", "--name-only", "HEAD").splitlines()
        except jobs.StepFailed as e:
            warnings.append(f"WARNING {p.id}: registry lint could not read {p.src}: {e}")
            continue
        checked += 1
        missed = guard.unshipped(names, p.files, p.noship)
        if missed:
            warnings.append(f"WARNING {p.id}: tracked at HEAD but not in files=: {' '.join(missed)} "
                            "(add to files=, or to noship= if deliberately not deployed)")
    return checked, warnings


def cmd_check(projects, env) -> int:
    missing = [k for k in ("MQTT_HOST", "MQTT_USER", "MQTT_PASSWORD") if not env.get(k)]
    print(f"registry OK: {len(projects)} projects ({', '.join(projects)})")
    refused = [p for p in projects.values() if p.refused]
    for p in refused:
        print(f"{p.id}: refused: {p.refused}")
    for p in projects.values():
        if p.mode == "compose":
            continue
        if not os.path.isdir(os.path.join(p.src, ".git")):
            print(f"  WARNING {p.id}: no checkout at {p.src}")
        if not os.path.isdir(p.dest):
            print(f"  WARNING {p.id}: {p.dest} does not exist yet")
    for a, b in itertools.combinations(projects.values(), 2):
        if (a.src and b.src and registry.must_be_separate(a, b)
                and os.path.realpath(a.src) == os.path.realpath(b.src)):
            print(f"  WARNING {b.id}: {b.src} is the same directory as {a.src} of {a.id}; give each its own checkout")
    checked, warnings = lint_registry(projects)     # warnings only: they never change the exit status
    for w in warnings:
        print(f"  {w}")
    if not warnings:
        print(f"registry lint OK (copy/node projects checked: {checked})")
    bad_id = ""
    try:
        discovery.identity(env)
    except ValueError as e:
        bad_id = str(e)
    print("env OK" if not missing else f"env missing: {missing}")
    if bad_id:
        print(f"env: {bad_id}")
    tls_errors, tls_warnings = mqttclient.check(env)
    for e in tls_errors:
        print(f"env: {e}")
    for w in tls_warnings:
        print(f"  WARNING env: {w}")
    if env.get("PUBLISH_LOG", "") not in ("", "0", "1"):
        print("  WARNING env: PUBLISH_LOG must be 1 to publish job output; any other value leaves it off")
    r = subprocess.run(["doas", "-n", "true"], capture_output=True)
    print("doas: deploy has no blanket root (good)" if r.returncode else "doas: WARNING deploy can run anything as root!")
    return 1 if missing or bad_id or tls_errors or refused else 0


def _list_row(p: registry.Project) -> dict:
    """One project as the `list` table and `list --json` show it; release mode reads only the status
    and hold files, compose mode the status file, recipe mode also the checkout."""
    if p.mode == "compose":
        from . import compose, status
        c = compose.snapshot(p)
        return {"id": p.id, "mode": "compose", "recipe": p.recipe,
                **{k: c[k] for k in ("status", "image_state", "installed_version", "latest_version", "health", "error")},
                "checked_at": (status.read(p)["compose"] or {}).get("checked_at"), "services": c["services"]}
    if p.mode == "release":
        from . import status
        st = status.read(p)
        hold = holds.get(p)
        return {"id": p.id, "mode": "release", "recipe": p.recipe, "running": st["running"],
                "target": st["target"], "waiting": st["waiting"]["reason"] if st["waiting"] else None,
                "waiting_since": st["waiting"]["since"] if st["waiting"] else None,
                "held": hold is not None, "hold": hold, "bad": len(st["bad"]),
                "result": st["result"], "result_at": st["result_at"]}
    info, st = jobs.git_info(p), jobs.StateStore(p).load()
    row = {"id": p.id, "mode": "recipe", "recipe": p.recipe, "checkout": info.get("sha"),
           "deployed": st.get("deployed_sha"), "origin": info.get("remote_sha"),
           "behind": info.get("behind"), "dirty": info.get("dirty")}
    if info.get("error"):
        row["error"] = info["error"]
    return row


def cmd_list(projects, as_json: bool = False) -> int:
    rows = [_list_row(p) for p in projects.values()]
    if as_json:
        print(json.dumps(rows, indent=1))
        return 0
    recipe = [r for r in rows if r["mode"] == "recipe"]
    release = [r for r in rows if r["mode"] == "release"]
    composed = [r for r in rows if r["mode"] == "compose"]
    if recipe or not (release or composed):
        print(f"{'project':18} {'recipe':6} {'checkout':8} {'deployed':8} {'origin':8} behind dirty")
    for r in recipe:
        print(f"{r['id']:18} {r['recipe']:6} {str(r['checkout'])[:7]:8} "
              f"{str(r['deployed'])[:7]:8} {str(r['origin'])[:7]:8} "
              f"{str(r['behind']):6} {r['dirty']}" + (f"  !! {r['error']}" if r.get("error") else ""))
    if release:
        if recipe:
            print()
        print(f"{'project':18} {'running':8} {'target':8} {'waiting':19} {'held':5} {'bad':3} result")
        for r in release:
            print(f"{r['id']:18} {str(r['running'])[:7]:8} {str(r['target'])[:7]:8} "
                  f"{str(r['waiting'] or '-'):19} {'yes' if r['held'] else 'no':5} {r['bad']:<3} {r['result'] or '-'}")
    if composed:
        if recipe or release:
            print()
        print(f"{'project':18} {'status':9} {'image':8} {'installed':19} available")
        for r in composed:
            print(f"{r['id']:18} {r['status'] or '-':9} {r['image_state']:8} {r['installed_version'] or '-':19} "
                  f"{r['latest_version'] or '-'}" + (f"  !! {r['error']}" if r["error"] else ""))
    return 0


def cmd_compose_status(p: registry.Project) -> int:
    """A compose project as it is now. The registries are asked only what the poll does not know from the last
    hour, and nothing is written: the state file and what Home Assistant shows stay the poll's."""
    from . import compose, poll, status
    probe = compose.Probe()
    c = compose.look(p, compose.Upstream(poll.compose_cache()[0], time.time, probe.fetch), probe)
    health = f", {p.health} -> {c['health']}" if p.health else ""
    if c["error"]:
        print(f"{p.id}: cannot be inspected: {c['error']}{health}")
        return 1
    print(f"{p.id}: containers {c['status']}, images {c['image_state']}{health}")
    for s in c["services"]:
        print(f"  {s['name']}: {s['image'] or 'no image:'} is {s['state']}, container "
              f"{s['container'] or 'missing'}{', ' + s['health'] if s['health'] else ''}")
        for label, value in (("installed", s["installed"]), ("available", s["available"]),
                             ("reason", s["reason"]), ("note", s["note"]),
                             ("edited", s["edited"] and "the compose file changed since; an upgrade applies that")):
            if value:
                print(f"    {label:9} {value}")
    if c["blocked"]:
        print(f"  an upgrade would be refused: {c['blocked']}")
    if c["unfinished"]:
        print(f"  the last {c['unfinished']} was not finished; the next poll run goes on with it, "
              f"or `ha-deploy run {p.id} upgrade` now")
    st = status.read(p)
    if st["result"]:
        print(f"  last upgrade: {st['result']} at {st['result_at']}, {st['log']}")
    if st["hold"]:
        print(f"  held since {st['hold']['at']}: {st['hold']['reason']}")
    return 0


def cmd_compose_run(p: registry.Project, action: str, projects) -> int:
    """An upgrade or a rollback, printed as it goes, and then told to Home Assistant."""
    from . import poll
    from .listener import load_env
    job = jobs.Job(p, action, f"cli-{uuid.uuid4().hex[:8]}", lambda _p, _s: None)
    job.echo = True
    try:
        final = job.execute()
    except jobs.Busy as e:
        print(f"busy: {e}", file=sys.stderr)
        return 3
    print(f"log: {job.logfile}")
    try:
        poll.tell(load_env(ENV_FILE), p, job, projects)
    except OSError:
        pass                        # no MQTT settings on this machine: nobody to tell
    return 0 if final["job"]["status"] == "succeeded" else 1


def cmd_pub(env, pid, action, age, retain, raw) -> int:
    payload = raw or json.dumps({"action": action, "request_id": f"cli-{uuid.uuid4().hex[:8]}",
                                 "ts": time.time() - age})
    try:
        c = mqttclient.build_client(env, f"ha-deploy-cli-{os.getpid()}")
    except mqttclient.MqttConfigError as e:
        print(f"cannot connect: {e}", file=sys.stderr)
        return 1
    result = {}
    c.on_connect = lambda _c, _u, _f, rc, _p: result.setdefault("rc", rc)
    c.connect(env["MQTT_HOST"], int(env.get("MQTT_PORT", "1883")))
    c.loop_start()
    for _ in range(50):
        if "rc" in result:
            break
        time.sleep(0.1)
    if result.get("rc") is None or result["rc"].is_failure:
        c.loop_stop()
        print(f"broker refused {env['MQTT_USER']}@{env['MQTT_HOST']}: {result.get('rc', 'no answer')}", file=sys.stderr)
        return 1
    topic = f"{env.get('BASE_TOPIC', 'homelab/deploy')}/{pid}/set"
    c.publish(topic, payload, qos=1, retain=retain).wait_for_publish(5)
    if retain:
        print("NOTE: retained test message left on the broker; clear it with "
              f"`mosquitto_pub -r -n -t {topic}` (as a user allowed to publish there)")
    c.disconnect()
    c.loop_stop()
    print(f"published to {topic}: {payload}")
    return 0


def cmd_adopt(p: registry.Project, sha: str | None) -> int:
    if p.mode != "release":
        print(f"{p.id} is not a release-mode project; add mode=release to its registry line first",
              file=sys.stderr)
        return 2
    job = jobs.Job(p, "adopt", f"cli-{uuid.uuid4().hex[:8]}", lambda _p, _s: None)
    job.echo, job.adopt_sha = True, sha
    try:
        final = job.execute()
    except jobs.Busy as e:
        print(f"busy: {e}", file=sys.stderr)
        return 3
    print(f"log: {final['logfile']}")
    return 0 if final["status"] == "succeeded" else 1


def _tell_home_assistant(p: registry.Project) -> None:
    """Republish the project's retained hold state so the Home Assistant switch follows a hold set
    or cleared here. Best effort: the hold itself is already in place, and so is the state file."""
    from . import notify
    from .listener import load_env
    try:
        env = load_env(ENV_FILE)
    except OSError:
        return                      # no MQTT settings on this machine: nothing to tell
    if not notify.publish_state(env, [p]):
        print(f"{p.id}: could not reach the broker, so the Home Assistant switch is out of date "
              "until the listener next republishes (a restart or reload of ha-deploy does it)",
              file=sys.stderr)


def cmd_hold(p: registry.Project, reason: str) -> int:
    if p.mode not in registry.HOLD_MODES:
        print(f"{p.id} is not a release-mode or compose project; holds only apply to those", file=sys.stderr)
        return 2
    try:
        h = holds.set(p, reason, "cli")
    except ValueError as e:
        print(f"cannot hold {p.id}: {e}", file=sys.stderr)
        return 2
    print(f"{p.id}: held since {h['at']}: {h['reason']}")
    _tell_home_assistant(p)
    return 0


def cmd_release(p: registry.Project) -> int:
    if p.mode not in registry.HOLD_MODES:
        print(f"{p.id} is not a release-mode or compose project; holds only apply to those", file=sys.stderr)
        return 2
    print(f"{p.id}: hold cleared" if holds.clear(p) else f"{p.id}: no hold to clear")
    _tell_home_assistant(p)
    return 0


def cmd_reset(p: registry.Project, yes: bool) -> int:
    """Forget the running release in the state file, so `adopt` can record the one that really is.
    The way back from `rollback_failed` and from a `current` link that disagrees with the state
    file. It changes only the state file's running, target, and waiting."""
    from . import release, status
    if p.mode != "release":
        print(f"{p.id} is not a release-mode project; reset only applies to those", file=sys.stderr)
        return 2
    plock = jobs.FileLock(os.path.join(jobs.project_dir(p), "lock"))
    if not plock.acquire():
        print(f"busy: {p.id} already has a job running", file=sys.stderr)
        return 3
    try:
        st = status.read(p)
        try:
            link = os.readlink(release._host(f"{p.dest}/current"))
        except OSError:
            link = None
        print(f"{p.id}: state file says running {st['running'] or 'nothing'}, "
              f"previous {st['previous'] or 'nothing'}, result {st['result'] or 'none'}")
        print(f"{p.id}: {p.dest}/current points at {link or 'nothing'}")
        if not yes:
            if not sys.stdin.isatty():
                print("refusing without --yes: stdin is not a terminal", file=sys.stderr)
                return 2
            try:
                answer = input(f"Clear running, target, and waiting for {p.id}? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                print("nothing changed")
                return 1
        status.write(p, running=None, target=None, waiting=None)
        print(f"{p.id}: running, target, and waiting cleared; previous, bad, result, and the hold are "
              "as they were")
        print(f"next: check the app by hand; then `ha-deploy adopt {p.id}`, adding `--sha <commit>` when "
              "the app does not report its commit")
    finally:
        plock.release()
    _tell_home_assistant(p)
    return 0


def cmd_poll(projects, dry_run: bool, fresh: bool = False) -> int:
    """One poll run with the real git, GitHub, clock, and deploy. Exit 0 whenever the run
    completed or quietly yielded to another; what needs a person is in the events and heartbeat.
    The events and any changed state go to the broker afterwards, after the outbox of events an
    earlier run could not deliver (even when this run has nothing new to say). The broker being away
    changes nothing about the run: undelivered events are queued and the heartbeat gets `mqtt`."""
    from . import compose, github, notify, poll, selfupdate
    from .listener import load_env
    try:
        env = load_env(ENV_FILE)
    except OSError:
        env = {}                    # the token is optional; without MQTT settings nothing is published
    before = None if dry_run else notify.states(projects)
    self_before = None if dry_run else selfupdate.state()
    events = poll.run_once(projects, env, remote_head=poll.git_remote_head,
                           deploy=poll.run_deploy, fetch=github.http_fetch, now=time.time,
                           dry_run=dry_run, self_probe=selfupdate.Probe(), compose_probe=compose.Probe(),
                           upgrader=poll.run_upgrade, fresh=fresh)
    for e in events:
        print(f"{e.kind} {e.project or '-'} {json.dumps(e.fields, sort_keys=True)}")
    if before is not None:
        notify.publish(env, events, projects=projects, heartbeat=True,
                       republish=notify.changed_since(before, projects),
                       self_state=selfupdate.state() != self_before)
    return 0


def cmd_manifest_check(path: str | None, project_id: str | None) -> int:
    """Validate a manifest file, and with a project id also check it against that project's pins.
    Needs no registry unless --project is given, so a repo's own CI can run it. Without a path it is the
    file that the project's registry line names, in the project's checkout."""
    p = None
    if project_id is not None:
        try:
            projects = registry.load(REGISTRY)
        except (OSError, registry.RegistryError) as e:
            print(f"cannot use the registry {REGISTRY}: {e}", file=sys.stderr)
            return 1
        if project_id not in projects:
            print(f"unknown project {project_id!r}; known: {', '.join(projects)}", file=sys.stderr)
            return 1
        p = projects[project_id]
    if path is None:
        if p is None:
            print("manifest-check needs a PATH, a --project, or both", file=sys.stderr)
            return 2
        if p.mode != "release":
            print(f"{p.id} is not a release-mode project, so it has no manifest", file=sys.stderr)
            return 1
        path = os.path.join(p.src, p.manifest)
    try:
        with open(path, "rb") as f:
            raw = f.read(manifest.MAX_BYTES + 1)
        m = manifest.parse(raw.decode("utf-8"))
    except OSError as e:
        print(f"cannot read {path}: {e.strerror or e}", file=sys.stderr)
        return 1
    except UnicodeDecodeError:
        print(f"{path}: not valid UTF-8", file=sys.stderr)
        return 1
    except manifest.ManifestError as e:
        print(f"{path}: {e}", file=sys.stderr)
        return 1
    if p is None:
        print(f"{path}: manifest OK")
        return 0
    problems = manifest.check_pins(m, p)
    for problem in problems:
        print(f"{path}: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"{path}: manifest OK, inside the pins of {project_id}")
    return 0


# ---------------------------------------------------------------- doctor

CRONTAB = f"/etc/crontabs/{DEPLOY_USER}"
PROC = "/proc"
TIOCSTI = "/proc/sys/dev/tty/legacy_tiocsti"
HEARTBEAT_MAX_AGE = 30 * 60       # seconds; Workbench flags the deployer at the same age
OUTBOX_FAIL_AGE = 6 * 3600        # events undelivered this long: several poll runs could not reach the broker
CHECK_TIMEOUT = 60                # seconds for the one probe that runs other code (`check`)
LOGROTATE_PATH = "/usr/local/sbin:/usr/sbin:/sbin:/usr/local/bin:/usr/bin:/bin"


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)}m"
    if seconds < 48 * 3600:
        return f"{round(seconds / 3600)}h"
    return f"{round(seconds / 86400)}d"


def _read_json(path: str):
    """(data, None), or (None, why) when the file is missing, unreadable, or not JSON."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f), None
    except FileNotFoundError:
        return None, "missing"
    except PermissionError:
        return None, "not readable by this user"
    except (OSError, ValueError) as e:
        return None, f"unreadable ({e.__class__.__name__})"


def _deadline(seconds: int):
    import contextlib
    import signal

    @contextlib.contextmanager
    def guard():
        def alarm(_signum, _frame):
            raise TimeoutError(f"no result within {seconds}s")
        old = signal.signal(signal.SIGALRM, alarm)
        signal.setitimer(signal.ITIMER_REAL, seconds)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)
    return guard()


def _doctor_config(projects, env) -> tuple[str, str]:
    """`check`, as it is, with its output captured: FAIL when it exits 1, WARN when it printed a warning."""
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with _deadline(CHECK_TIMEOUT), contextlib.redirect_stdout(buf):
            rc = cmd_check(projects, env)
    except Exception as e:  # noqa: BLE001 - a probe that cannot run is a warning, with the reason
        return "WARN", f"ha-deploy check could not run: {e.__class__.__name__}: {e}"
    lines = [ln.strip() for ln in buf.getvalue().splitlines() if ln.strip()]
    first = f"{len(projects)} projects, env file read"
    if rc:
        return "FAIL", "ha-deploy check fails:\n" + "\n".join(lines)
    if any("WARNING" in ln for ln in lines):
        return "WARN", first + "; ha-deploy check warns:\n" + "\n".join(ln for ln in lines if "WARNING" in ln)
    return "OK", first


def _doctor_crond() -> tuple[str, str]:
    try:
        entries = os.listdir(PROC)
    except OSError as e:
        return "WARN", f"cannot look for crond, {PROC} is not readable: {e.strerror or e}"
    for name in entries:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(PROC, name, "comm"), encoding="utf-8") as f:
                comm = f.read().strip()
        except OSError:
            continue                    # the process ended, or belongs to someone hidepid hides
        if comm == "crond":
            return "OK", f"running (pid {name})"
    return "FAIL", "crond is not running, so nothing polls (rc-update add crond default && rc-service crond start)"


def _doctor_crontab() -> tuple[str, str]:
    try:
        with open(CRONTAB, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return "FAIL", f"{CRONTAB} does not exist, so nothing polls (install.sh creates it)"
    except PermissionError:
        return "WARN", f"{CRONTAB} cannot be read as {DEPLOY_USER} (crontabs are usually root-only); check it as root"
    except OSError as e:
        return "WARN", f"{CRONTAB} cannot be read: {e.strerror or e}"
    active = [ln for ln in lines if "ha-deploy poll" in ln and not ln.lstrip().startswith("#")]
    if active:
        return "OK", f"poll line present in {CRONTAB}"
    if any("ha-deploy poll" in ln for ln in lines):
        return "FAIL", f"the poll line in {CRONTAB} is commented out: automatic deploys are paused"
    return "FAIL", f"{CRONTAB} has no ha-deploy poll line"


def _doctor_heartbeat(now: float) -> tuple[str, str]:
    from . import notify, status
    path = os.path.join(status.STATUS_DIR, "heartbeat.json")
    hb, why = _read_json(path)
    if why == "missing":
        return "FAIL", f"{path} does not exist: no poll run has finished on this host"
    if why:
        return "WARN", f"{path} is {why}"
    at = notify._epoch(hb.get("at")) if isinstance(hb, dict) else None
    if at is None:
        return "FAIL", f"{path} has no valid time"
    age = now - at
    problems = hb.get("problems") if isinstance(hb.get("problems"), list) else []
    named = ", ".join(str(s) for s in problems)
    if age > HEARTBEAT_MAX_AGE:
        return "FAIL", f"last run finished {_age(age)} ago (more than {HEARTBEAT_MAX_AGE // 60} minutes)" + \
            (f"; its problems: {named}" if named else "")
    if age < -300:
        return "WARN", f"the heartbeat is dated {_age(-age)} in the future; check the clock"
    if problems or hb.get("ok") is False:
        return "WARN", f"last run {_age(age)} ago, problems: {named or 'ok is false'}"
    return "OK", f"last run {_age(age)} ago, no problems"


def _doctor_outbox(now: float) -> tuple[str, str]:
    from . import notify
    path = os.path.join(jobs.STATE_DIR, "outbox.json")
    data, why = _read_json(path)
    if why == "missing":
        return "OK", "empty"
    if why:
        return "WARN", f"{path} is {why}"
    entries = data if isinstance(data, list) else []
    times = [t for t in (notify._epoch(e["payload"].get("at")) for e in entries
                         if isinstance(e, dict) and isinstance(e.get("payload"), dict)) if t is not None]
    if not entries:
        return "OK", "empty"
    if not times:
        return "WARN", f"{len(entries)} entries waiting, none with a readable time"
    age = now - min(times)
    text = f"{len(entries)} events waiting, the oldest {_age(age)} old (the broker was unreachable)"
    return ("FAIL" if age > OUTBOX_FAIL_AGE else "WARN"), text


def _doctor_build_lock() -> tuple[str, str]:
    import fcntl
    from . import poll
    path = poll._lock_path()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except FileNotFoundError:
        return "OK", "free"
    except OSError as e:
        return "WARN", f"{path} cannot be opened: {e.strerror or e}"
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        except OSError as e:
            return "WARN", f"cannot test {path}: {e.strerror or e}"
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return "OK", "free"
    finally:
        os.close(fd)
    rec = poll._load_json(path)
    started, pid = rec.get("started"), rec.get("pid")
    if type(started) in (int, float) and poll._pid_alive(pid):
        held = time.time() - started
        if held >= poll.LOCK_STALE_AFTER:
            return "FAIL", f"held by poll run pid {pid} for {_age(held)} (a run should take minutes)"
        return "OK", f"held by poll run pid {pid} for {_age(held)}"
    return "WARN", "held by a job that left no record (a button deploy or `ha-deploy run`); cannot tell for how long"


def _doctor_logrotate() -> tuple[str, str]:
    import shutil
    path = os.pathsep.join(filter(None, [os.environ.get("PATH"), LOGROTATE_PATH]))
    found = shutil.which("logrotate", path=path)
    if found:
        return "OK", found
    return "WARN", "logrotate is not installed, so listener.log and poll.log grow without bound (apk add logrotate)"


def _doctor_terminal() -> tuple[str, str]:
    """`su deploy -c ...` in root's shell shares root's terminal with whatever runs as deploy."""
    risk = "a program run with `su deploy -c` can type commands into root's shell"
    try:
        with open(TIOCSTI, encoding="utf-8") as f:
            allowed = f.read().strip() != "0"
    except FileNotFoundError:             # the setting came with Linux 6.2; before that, always allowed
        kernel = re.match(r"(\d+)\.(\d+)", os.uname().release)
        if kernel and (int(kernel[1]), int(kernel[2])) < (6, 2):
            return "WARN", f"this kernel is older than 6.2, so {risk}"
        return "OK", "the kernel has no setting that lets a program type into its terminal"
    if allowed:
        return "WARN", (f"{risk}; set dev.tty.legacy_tiocsti=0 in /etc/sysctl.conf (in a container, on the machine "
                        "that runs it)")
    return "OK", "a program cannot type into its terminal"


def _doctor_token(projects, env) -> tuple[str, str]:
    """Whether GitHub accepts the token, and how much of the request limit is left. The question itself
    does not count against the limit."""
    from . import github
    release = [p for p in projects.values() if p.mode == "release"]
    token = (env.get("GITHUB_TOKEN") or "").strip() or None
    if token is None and len(release) < 2:
        return "OK", "not needed (at most one release-mode project)"
    http, body = github.http_fetch(f"{github.API}/rate_limit", token)
    if token and http == 401:
        return "FAIL", ("GitHub rejects GITHUB_TOKEN (HTTP 401), so no release-mode project deploys; replace it "
                        "in the env file, or remove it for public repositories")
    try:
        core = body["resources"]["core"] if http == 200 else {}
        limit, remaining = int(core["limit"]), int(core["remaining"])
        reset = time.strftime("%H:%M UTC", time.gmtime(int(core["reset"])))
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        left, used_up = "", False
    else:
        left, used_up = f"{remaining} of {limit} requests left until {reset}", remaining <= 0
    wait = "; deploys wait until then" if used_up else ""
    if token is None:
        return "WARN", (f"{len(release)} release-mode projects poll GitHub without GITHUB_TOKEN, so they share "
                        "the unauthenticated limit of 60 requests an hour; set it in the env file"
                        + (f" ({left}{wait})" if left else ""))
    if not left:
        return "WARN", "GITHUB_TOKEN is set but not checked: GitHub gave no usable answer"
    return ("WARN" if used_up else "OK"), f"GitHub accepts GITHUB_TOKEN; {left}{wait}"


def _doctor_project(p: registry.Project) -> tuple[str, str]:
    from . import status
    st = status.read(p)
    if st["result"] is None:
        return "WARN", f"not adopted, so the poll skips it (ha-deploy adopt {p.id})"
    held = " (held)" if holds.get(p) else ""
    running = st["running"]
    if not running:
        return "FAIL", f"adopted, but the state file has no running release{held}"
    try:
        link = os.readlink(os.path.join(p.dest, "current"))
    except OSError as e:
        return "FAIL", f"adopted, but {p.dest}/current cannot be read: {e.strerror or e}{held}"
    if link not in (f"releases/{running}", f"{p.dest}/releases/{running}"):
        return "FAIL", (f"{p.dest}/current points at {link}, but the state file says {running[:7]} is running; "
                        f"check the app by hand{held}")
    return "OK", f"adopted, {p.dest}/current matches running {running[:7]}{held}"


def _doctor_compose(p: registry.Project, now: float) -> tuple[str, str]:
    """What the last poll run found. A newer image, or one that cannot be compared, is news about the
    project and not a fault of the deployer, so it is only mentioned."""
    from . import notify, status
    if p.refused:
        return "FAIL", f"refused: {p.refused}"
    c = status.read(p)["compose"]
    if c is None:
        return "WARN", "not looked at yet (the next poll run does it)"
    age = now - (notify._epoch(c["checked_at"]) or 0)
    if c["error"]:
        return "FAIL", f"could not be inspected {_age(age)} ago: {c['error']}"
    held = " (held)" if holds.get(p) else ""
    text = f"containers {c['status']}, images {c['image_state']}, looked at {_age(age)} ago{held}"
    if status.read(p)["result"] == "rollback_failed":
        return "FAIL", f"{text}; the last rollback failed, see docs/runbook.md"
    if c["unfinished"]:
        return "WARN", f"{text}; the last {c['unfinished']} was not finished"
    if c["blocked"]:
        return "WARN", f"{text}; an upgrade would be refused: {c['blocked']}"
    if c["healthy"] is False:
        return "WARN", f"{text}; {p.health} -> {c['health']}"
    return ("OK" if c["status"] == "running" and age <= HEARTBEAT_MAX_AGE else "WARN"), text


def doctor_results(projects, env, now: float, load_error: str | None = None) -> list[tuple[str, str, str]]:
    """Every doctor check as (level, name, detail), in the order they are printed. `projects` and
    `env` are None when they could not be loaded (that is the `config` line's FAIL)."""
    out: list[tuple[str, str, str]] = []

    def run(name, fn, *args):
        try:
            level, detail = fn(*args)
        except Exception as e:  # noqa: BLE001 - a probe that cannot run is a warning, with the reason
            level, detail = "WARN", f"could not run: {e.__class__.__name__}: {e}"
        out.append((level, name, detail))

    if load_error:
        out.append(("FAIL", "config", load_error))
    else:
        run("config", _doctor_config, projects, env)
    run("crond", _doctor_crond)
    run("crontab", _doctor_crontab)
    run("heartbeat", _doctor_heartbeat, now)
    run("outbox", _doctor_outbox, now)
    run("build lock", _doctor_build_lock)
    run("logrotate", _doctor_logrotate)
    run("terminal", _doctor_terminal)
    if projects is not None:
        run("github token", _doctor_token, projects, env or {})
        for p in projects.values():
            if p.mode == "release":
                run(f"project {p.id}", _doctor_project, p)
            elif p.mode == "compose":
                run(f"project {p.id}", _doctor_compose, p, now)
    return out


def cmd_doctor() -> int:
    """Read-only health report of the deployer itself; exit 1 when any line is a FAIL."""
    from .listener import load_env
    projects, env, load_error = None, None, None
    try:
        projects = registry.load(REGISTRY)
    except (OSError, registry.RegistryError) as e:
        load_error = f"cannot use the registry {REGISTRY}: {e}"
    if projects is not None:
        try:
            env = load_env(ENV_FILE)
        except OSError as e:
            load_error = f"cannot read {ENV_FILE}: {e.strerror or e}"
    results = doctor_results(projects, env, time.time(), load_error)
    for level, name, detail in results:
        head, *rest = detail.split("\n")
        print(f"{level:4}  {name}: {head}")
        for line in rest:
            print(f"        {line}")
    failed = sum(1 for level, _, _ in results if level == "FAIL")
    warned = sum(1 for level, _, _ in results if level == "WARN")
    print(f"{len(results)} checks: {failed} failed, {warned} warnings")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ha-deploy", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("check")
    sub.add_parser("doctor")
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    r = sub.add_parser("run")
    r.add_argument("project")
    r.add_argument("action", choices=list(dict.fromkeys(ACTIONS + COMPOSE_ACTIONS)))
    st = sub.add_parser("status")
    st.add_argument("project")
    b = sub.add_parser("baseline")
    b.add_argument("project")
    b.add_argument("--sha")
    ad = sub.add_parser("adopt")
    ad.add_argument("project")
    ad.add_argument("--sha")
    ho = sub.add_parser("hold")
    ho.add_argument("project")
    ho.add_argument("--reason", default="held from the command line")
    rl = sub.add_parser("release")
    rl.add_argument("project")
    rs = sub.add_parser("reset")
    rs.add_argument("project")
    rs.add_argument("--yes", action="store_true")
    po = sub.add_parser("poll")
    how = po.add_mutually_exclusive_group()      # a dry run keeps no record of what it asked, nor of a 429
    how.add_argument("--dry-run", action="store_true")
    how.add_argument("--fresh", action="store_true")
    mc = sub.add_parser("manifest-check")
    mc.add_argument("path", nargs="?")
    mc.add_argument("--project")
    pb = sub.add_parser("pub")
    pb.add_argument("project")
    pb.add_argument("action")
    pb.add_argument("--age", type=float, default=0)
    pb.add_argument("--retain", action="store_true")
    pb.add_argument("--raw")
    a = ap.parse_args(argv)

    if a.cmd == "manifest-check":      # read-only and runs in a repo's CI, so before the deploy-user check
        return cmd_manifest_check(a.path, a.project)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if os.geteuid() == 0:
        print("run ha-deploy as the deploy user: su -s /bin/sh deploy -c 'ha-deploy …'", file=sys.stderr)
        return 2
    if a.cmd == "doctor":              # loads the registry itself: an unreadable one is a FAIL line
        return cmd_doctor()
    projects = registry.load(REGISTRY)

    if a.cmd == "poll":
        return cmd_poll(projects, a.dry_run, a.fresh)
    if a.cmd == "serve":
        from .listener import Listener, load_env
        Listener(load_env(ENV_FILE)).serve()
        return 0
    if a.cmd == "check":
        from .listener import load_env
        return cmd_check(projects, load_env(ENV_FILE))
    if a.cmd == "list":
        return cmd_list(projects, a.json)
    if a.cmd == "pub":   # unknown projects allowed on purpose: that's one of the rejection tests
        from .listener import load_env
        return cmd_pub(load_env(ENV_FILE), a.project, a.action, a.age, a.retain, a.raw)
    if a.project not in projects:
        print(f"unknown project {a.project!r}; known: {', '.join(projects)}", file=sys.stderr)
        return 2
    p = projects[a.project]
    if a.cmd in ("run", "status"):
        action = a.action if a.cmd == "run" else "status"
        allowed = COMPOSE_ACTIONS if p.mode == "compose" else ACTIONS
        if action not in allowed:
            print(f"{p.id} is a {p.mode} project; its actions are {', '.join(allowed)}", file=sys.stderr)
            return 2
        if p.mode == "compose":
            return cmd_compose_status(p) if action == "status" else cmd_compose_run(p, action, projects)
        try:
            final = jobs.Job(p, action, f"cli-{uuid.uuid4().hex[:8]}",
                             lambda _p, _s: None).execute()
        except jobs.Busy as e:
            print(f"busy: {e}", file=sys.stderr)
            return 3
        print(json.dumps({k: v for k, v in final.items() if k != "log"}, indent=2))
        print("\n".join(final["log"]))
        return 0 if final["status"] == "succeeded" else 1
    if a.cmd == "baseline":
        return cmd_baseline(p, a.sha)
    if a.cmd == "adopt":
        return cmd_adopt(p, a.sha)
    if a.cmd == "hold":
        return cmd_hold(p, a.reason)
    if a.cmd == "release":
        return cmd_release(p)
    if a.cmd == "reset":
        return cmd_reset(p, a.yes)
    return 2


if __name__ == "__main__":
    sys.exit(main())
