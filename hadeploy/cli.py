"""ha-deploy command line (runs as the deploy user).

  ha-deploy serve                         run the MQTT listener (OpenRC does this)
  ha-deploy check                         validate the registry and env file; warn about shippable
                                          top-level files in a checkout that files= doesn't list
                                          (silence deliberate ones with noship=)
  ha-deploy list                          projects with checkout / deployed / remote SHAs
  ha-deploy run <id> <action>             run an action locally (same locks as the listener)
  ha-deploy baseline <id> [--sha SHA]     record what is installed in /opt today
                                          (default: work it out from /opt and the git history)
  ha-deploy adopt <id> [--sha SHA]        bring an installed release-mode app under the deployer:
                                          build release zero from the commit it reports (or SHA),
                                          snapshot, switch, restart, verify; attended, prints each step
  ha-deploy manifest-check PATH [--project ID]
                                          validate a repo's deploy/app.toml; with --project also check it
                                          against that release-mode project's registry pins (exit 0 only
                                          when valid and inside the pins; problems on stderr)
  ha-deploy hold <id> [--reason TEXT]     stop automatic deploys of a release-mode app until released
  ha-deploy release <id>                  clear that hold
  ha-deploy reset <id> [--yes]            release mode: forget the running release in the state file
                                          (running, target, and waiting become null; previous, bad, result,
                                          and the hold stay) so `adopt` is accepted again; nothing under
                                          the destination, the backups, or /etc is touched
  ha-deploy poll [--dry-run]              one poll run (cron does this every 5 minutes): deploy the
                                          newest green commit of every adopted release-mode project,
                                          skipping held and known-bad ones, then publish failures and
                                          problems over MQTT; --dry-run only reports
  ha-deploy pub <id> <action> [--age S] [--retain] [--raw JSON]
                                          publish a test command (to see what the listener rejects)
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import os
import subprocess
import sys
import time
import uuid

from . import ACTIONS, ENV_FILE, REGISTRY, discovery, guard, holds, jobs, manifest, mqttclient, registry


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
              f"pass --sha, or run the repo's installer from {p.src} and use --sha HEAD", file=sys.stderr)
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
    for p in projects.values():
        if not os.path.isdir(os.path.join(p.src, ".git")):
            print(f"  WARNING {p.id}: no checkout at {p.src}")
        if not os.path.isdir(p.dest):
            print(f"  WARNING {p.id}: {p.dest} does not exist yet")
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
    r = subprocess.run(["doas", "-n", "true"], capture_output=True)
    print("doas: deploy has no blanket root (good)" if r.returncode else "doas: WARNING deploy can run anything as root!")
    return 1 if missing or bad_id or tls_errors else 0


def cmd_list(projects) -> int:
    print(f"{'project':18} {'recipe':6} {'checkout':8} {'deployed':8} {'origin':8} behind dirty")
    for p in projects.values():
        info, st = jobs.git_info(p), jobs.StateStore(p).load()
        print(f"{p.id:18} {p.recipe:6} {str(info.get('sha'))[:7]:8} "
              f"{str(st.get('deployed_sha'))[:7]:8} {str(info.get('remote_sha'))[:7]:8} "
              f"{str(info.get('behind')):6} {info.get('dirty')}" + (f"  !! {info['error']}" if info.get("error") else ""))
    return 0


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
    if p.mode != "release":
        print(f"{p.id} is not a release-mode project; holds only apply to those", file=sys.stderr)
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
    if p.mode != "release":
        print(f"{p.id} is not a release-mode project; holds only apply to those", file=sys.stderr)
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


def cmd_poll(projects, dry_run: bool) -> int:
    """One poll run with the real git, GitHub, clock, and deploy. Exit 0 whenever the run
    completed or quietly yielded to another; what needs a person is in the events and heartbeat.
    The events and any changed state go to the broker afterwards, after the outbox of events an
    earlier run could not deliver (even when this run has nothing new to say). The broker being away
    changes nothing about the run: undelivered events are queued and the heartbeat gets `mqtt`."""
    from . import github, notify, poll
    from .listener import load_env
    try:
        env = load_env(ENV_FILE)
    except OSError:
        env = {}                    # the token is optional; without MQTT settings nothing is published
    before = None if dry_run else notify.states(projects)
    events = poll.run_once(projects, env, remote_head=poll.git_remote_head,
                           deploy=poll.run_deploy, fetch=github.http_fetch, now=time.time,
                           dry_run=dry_run)
    for e in events:
        print(f"{e.kind} {e.project or '-'} {json.dumps(e.fields, sort_keys=True)}")
    if before is not None:
        notify.publish(env, events, projects=projects, heartbeat=True,
                       republish=notify.changed_since(before, projects))
    return 0


def cmd_manifest_check(path: str, project_id: str | None) -> int:
    """Validate a manifest file, and with a project id also check it against that project's pins.
    Needs no registry unless --project is given, so a repo's own CI can run it."""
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
    if project_id is None:
        print(f"{path}: manifest OK")
        return 0
    try:
        projects = registry.load(REGISTRY)
    except (OSError, registry.RegistryError) as e:
        print(f"cannot use the registry {REGISTRY}: {e}", file=sys.stderr)
        return 1
    if project_id not in projects:
        print(f"unknown project {project_id!r}; known: {', '.join(projects)}", file=sys.stderr)
        return 1
    problems = manifest.check_pins(m, projects[project_id])
    for problem in problems:
        print(f"{path}: {problem}", file=sys.stderr)
    if problems:
        return 1
    print(f"{path}: manifest OK, inside the pins of {project_id}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ha-deploy", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("check")
    sub.add_parser("list")
    r = sub.add_parser("run")
    r.add_argument("project")
    r.add_argument("action", choices=ACTIONS)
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
    po.add_argument("--dry-run", action="store_true")
    mc = sub.add_parser("manifest-check")
    mc.add_argument("path")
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
    projects = registry.load(REGISTRY)

    if a.cmd == "poll":
        return cmd_poll(projects, a.dry_run)
    if a.cmd == "serve":
        from .listener import Listener, load_env
        Listener(load_env(ENV_FILE)).serve()
        return 0
    if a.cmd == "check":
        from .listener import load_env
        return cmd_check(projects, load_env(ENV_FILE))
    if a.cmd == "list":
        return cmd_list(projects)
    if a.cmd == "pub":   # unknown projects allowed on purpose: that's one of the rejection tests
        from .listener import load_env
        return cmd_pub(load_env(ENV_FILE), a.project, a.action, a.age, a.retain, a.raw)
    if a.project not in projects:
        print(f"unknown project {a.project!r}; known: {', '.join(projects)}", file=sys.stderr)
        return 2
    p = projects[a.project]
    if a.cmd == "run":
        try:
            final = jobs.Job(p, a.action, f"cli-{uuid.uuid4().hex[:8]}",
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
