"""One poll run: deploy the newest green commit of every adopted release-mode project.

`ha-deploy poll` runs from cron every 5 minutes as the deploy user. For each release-mode
project that has been adopted, it asks the remote for the head of the branch, and then:

    head is what is running                     nothing at all (no API call, no event)
    head is on the project's bad list           nothing (a failed SHA is never retried by itself)
    project is held                             record the target, report; never deploy
    CI is not green (pending, failed, missing)  record why in the state file's `waiting`
    GitHub did not answer usefully              wait; never deploy on an unknown answer
    the PR carries the hold-deploy label        set a hold naming the PR; never deploy
    every changed file is in ignore_paths       keep what runs; result "current"
    otherwise                                   release.deploy(head), and report what came back

Only the newest head is ever considered, so two merges during one deploy cost one deploy. The
whole run holds the global build lock without waiting: a second run, or a run while a button
deploy is going, exits quietly. The lock file records the pid and start time of the run, so a
run that finds the lock held for more than 30 minutes can say so.

Problems a person has to look at become `stuck` events, repeated at most every 24 hours per
reason, and a hold that has gone stale becomes a `stale_hold` event on the same footing: this
module is the only place that decides an event has already been sent.

Once per run, after the projects, the poll also looks at ha-deploy itself (hadeploy/selfupdate.py):
whether `main` has a green commit that is not installed. That is only reported (status/self.json and
the update entity), never acted on, and a failure in it is logged and changes nothing else. `ha-deploy poll` hands the
events to notify.publish after the run (the lock is already released by then). `run_once` only
decides and returns Events; everything outside the decision (git, the
GitHub API, the clock, the deploy itself) is passed in, so no test reaches the network.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import subprocess
import uuid
from dataclasses import dataclass
from typing import Callable

from . import github, holds, jobs, release, selfupdate, status
from . import manifest as mf
from .registry import Project

log = logging.getLogger("hadeploy.poll")

PENDING_REPORT_AFTER = 2 * 3600      # CI still pending: report after 2 hours
UNREACHABLE_AFTER = 3600             # GitHub (or the remote) unusable: alarm after 1 hour
LOCK_STALE_AFTER = 30 * 60           # another run holding the lock this long: say so
STUCK_EVERY = 24 * 3600              # a stuck reason repeats at most this often
HOLD_REMIND_AFTER = 3 * 24 * 3600    # a hold while behind: remind after 3 days
SHA_RE = release.SHA_RE
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"

DECISIONS = ("skip_current", "skip_bad", "skip_held", "consider")


@dataclass(frozen=True)
class Event:
    kind: str                # deployed | rolled_back | rollback_failed | failed_before_switch |
                             # held | stale_hold | stuck (and would_deploy, in --dry-run only)
    project: str | None
    fields: dict


def decide(p: Project, head: str, st: dict, hold: dict | None) -> str:
    """What to do about `head` for project `p`, given its state file and hold."""
    if head == st["running"]:
        return "skip_current"
    if head in st["bad"]:
        return "skip_bad"
    if hold is not None:
        return "skip_held"
    return "consider"


# ---------------------------------------------------------------- time and small files

def _iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime(TIME_FMT)


def _epoch(s) -> float | None:
    try:
        return dt.datetime.strptime(s, TIME_FMT).replace(tzinfo=dt.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _age(since, t: float) -> float:
    e = _epoch(since)
    return 0.0 if e is None else t - e


def _one_line(s: str, limit: int = 200) -> str:
    return " ".join(str(s).split())[:limit] or "no detail"


def _load_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_json(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _poll_json() -> str:
    return os.path.join(jobs.STATE_DIR, "poll.json")


def _lock_path() -> str:
    return os.path.join(jobs.STATE_DIR, "build.lock")


# ---------------------------------------------------------------- the run lock

def _pid_alive(pid) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


class _RunLock:
    """The global build lock, held for a whole run. While held it contains {"pid", "started"}."""

    def __init__(self):
        self.lock = jobs.FileLock(_lock_path())

    def acquire(self, t: float) -> bool:
        if not self.lock.acquire(wait=0):
            return False
        try:
            os.ftruncate(self.lock.fd, 0)
            os.pwrite(self.lock.fd, json.dumps({"pid": os.getpid(), "started": t}).encode(), 0)
        except OSError:
            pass                      # the record is for the stale-lock message only
        return True

    def release(self) -> None:
        if self.lock.fd is not None:
            try:
                os.ftruncate(self.lock.fd, 0)
            except OSError:
                pass
        self.lock.release()

    @staticmethod
    def holder_started() -> float | None:
        """When the run holding the lock began, when its record says so and its pid is alive."""
        rec = _load_json(_lock_path())
        started = rec.get("started")
        if type(started) not in (int, float) or not _pid_alive(rec.get("pid")):
            return None
        return float(started)


# ---------------------------------------------------------------- real collaborators

class Checkout:
    """Reads of a project's git checkout. Tests pass a fake with the same four methods."""

    def dirty(self, p: Project) -> bool:
        return bool(jobs.git(p, "status", "--porcelain", "--untracked-files=no"))

    def fetch(self, p: Project) -> None:
        jobs.git(p, "fetch", "--prune", "origin", f"+refs/heads/{p.branch}:refs/remotes/origin/{p.branch}")

    def manifest(self, p: Project, sha: str) -> str | None:
        """deploy/app.toml as committed at `sha`, or None when the commit has none."""
        proc = subprocess.Popen(["git", "-C", p.src, "show", f"{sha}:{mf.MANIFEST_PATH}"],
                                env=jobs.git_env(p), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        assert proc.stdout is not None
        data = proc.stdout.read(mf.MAX_BYTES + 1)
        proc.stdout.close()
        if len(data) > mf.MAX_BYTES:
            # Too large: hand back what was read so the parser rejects it as too large. Closing the
            # pipe early may have killed git with SIGPIPE already, so its exit status means nothing.
            proc.kill()
            proc.wait()
            return data.decode("utf-8", "replace")
        if proc.wait() != 0:
            return None
        return data.decode("utf-8", "replace")

    def changed(self, p: Project, old: str, new: str) -> list[str]:
        """Paths that differ between two commits (no rename detection, so a move shows both)."""
        out = jobs.git(p, "diff", "--name-only", "--no-renames", "-z", f"{old}..{new}")
        return [name for name in out.split("\0") if name]


def git_remote_head(p: Project) -> str:
    """The head SHA of the project's branch on origin (`git ls-remote`). Raises when unknown."""
    r = subprocess.run(["git", "-C", p.src, "ls-remote", "origin", f"refs/heads/{p.branch}"],
                       env=jobs.git_env(p), capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise jobs.StepFailed(f"git ls-remote exited {r.returncode}")
    for line in r.stdout.splitlines():
        sha, _, ref = line.partition("\t")
        if ref == f"refs/heads/{p.branch}" and SHA_RE.match(sha):
            return sha
    raise jobs.StepFailed(f"origin has no branch {p.branch}")


def run_deploy(p: Project, sha: str) -> release.Outcome:
    """release.deploy as a poll-started job. The caller already holds the global build lock, so
    this takes only the project's own lock, without waiting (jobs.Busy when a button job has it)."""
    plock = jobs.FileLock(os.path.join(jobs.project_dir(p), "lock"))
    if not plock.acquire():
        raise jobs.Busy(f"{p.id} already has a job running")
    job = None
    try:
        job = jobs.Job(p, "deploy", f"poll-{uuid.uuid4().hex[:8]}", lambda _p, _s: None)
        return release.deploy(job, sha)
    finally:
        if job is not None:
            job._log.close()
        plock.release()


# ---------------------------------------------------------------- one run

def run_once(projects, env: dict, *, remote_head: Callable[[Project], str],
             deploy: Callable[[Project, str], release.Outcome], fetch: github.Fetch,
             now: Callable[[], float], checkout: Checkout | None = None,
             dry_run: bool = False, self_probe: selfupdate.Probe | None = None) -> list[Event]:
    """One poll run over `projects` (a registry dict or an iterable of Projects).

    `remote_head(p)` is the branch head on the remote, `deploy(p, sha)` runs the deploy and
    returns its Outcome (or raises jobs.Busy or jobs.StepFailed), `fetch` is the GitHub fetch,
    `now()` is the epoch time, `checkout` the git reads. With dry_run nothing is written or
    deployed: the events say what would happen. `self_probe` reads what ha-deploy itself has
    installed and what its remote head is; without one the self update check is skipped."""
    run = _Run(env, remote_head, deploy, fetch, now, checkout or Checkout(), dry_run)
    lock = _RunLock()
    if not dry_run and not lock.acquire(now()):
        started = lock.holder_started()
        if started is not None and now() - started >= LOCK_STALE_AFTER:
            mins = int((now() - started) // 60)
            run.stuck(None, "lock_held", f"another poll run has held the lock for {mins} minutes")
        else:
            log.info("another run holds the lock; exiting")
        return run.events
    projects = list(projects.values() if hasattr(projects, "values") else projects)
    try:
        for p in projects:
            try:
                run.project(p)
            except Exception as e:  # noqa: BLE001 - one project's failure never stops the others
                log.error("%s: %r", p.id, e)
                run.stuck(p, "internal_error", f"unexpected {type(e).__name__}; see the poll log")
        if not dry_run:
            if self_probe is not None:
                run.self_update(self_probe)
            try:
                status.heartbeat(not run.problems, sorted(run.problems))
            except OSError as e:
                log.error("could not write the heartbeat: %r", e)
            try:
                status.registry_summary(projects)
            except (OSError, ValueError) as e:
                log.error("could not write the registry summary: %r", e)
    finally:
        if not dry_run:
            lock.release()
    return run.events


class _Run:
    def __init__(self, env, remote_head, deploy, fetch, now, checkout, dry):
        self.token = (env.get("GITHUB_TOKEN") or "").strip() or None
        self.remote_head, self.deploy, self.fetch = remote_head, deploy, fetch
        self.now, self.checkout, self.dry = now, checkout, dry
        self.events: list[Event] = []
        self.problems: set[str] = set()

    # -- bookkeeping
    def keep(self, p: Project, **kw) -> None:
        """Merge into the project's private state.json (a None removes the key)."""
        if self.dry:
            return
        store = jobs.StateStore(p)
        data = store.load()
        before = dict(data)
        for k, v in kw.items():
            if v is None:
                data.pop(k, None)
            else:
                data[k] = v
        if data != before:
            store.save(data)

    def due(self, key: str) -> bool:
        """True at most once per STUCK_EVERY for `key`, and records that it was."""
        t = self.now()
        data = _load_json(_poll_json())
        sent = data.get("sent") if isinstance(data.get("sent"), dict) else {}
        last = sent.get(key)
        if type(last) in (int, float) and 0 <= t - last < STUCK_EVERY:
            return False
        if not self.dry:
            sent[key] = t
            data["sent"] = sent
            _save_json(_poll_json(), data)
        return True

    def stuck(self, p: Project | None, reason: str, detail: str, **fields) -> None:
        key = f"{p.id}:{reason}" if p else reason
        self.problems.add(key)
        log.warning("stuck %s: %s", key, detail)
        if self.due(key):
            self.events.append(Event("stuck", p.id if p else None,
                                     {"reason": reason, "detail": _one_line(detail), **fields}))

    def down(self, p: Project, detail: str) -> None:
        """GitHub or the remote gave no usable answer: wait, and alarm after an hour of it."""
        ps = jobs.StateStore(p).load()
        since = ps.get("down_since")
        if _epoch(since) is None:
            since = _iso(self.now())
            self.keep(p, down_since=since)
        log.info("%s: waiting, no usable answer (%s)", p.id, detail)
        if _age(since, self.now()) >= UNREACHABLE_AFTER:
            self.stuck(p, "github_unreachable", f"no usable answer from GitHub since {since}: {detail}")

    def up(self, p: Project) -> None:
        if "down_since" in jobs.StateStore(p).load():
            self.keep(p, down_since=None)

    def wait(self, p: Project, st: dict, reason: str | None, since: str) -> None:
        new = None if reason is None else {"reason": reason, "since": since}
        if st["waiting"] != new:
            if not self.dry:
                status.write(p, waiting=new)
            st["waiting"] = new

    # -- one project
    def project(self, p: Project) -> None:
        if p.mode != "release":
            return
        st = status.read(p)
        if st["running"] is None:
            log.info("%s: not adopted yet; skipping", p.id)
            return
        try:
            head = self.remote_head(p)
            if not isinstance(head, str) or not SHA_RE.match(head):
                raise ValueError("not a commit")
        except Exception as e:  # noqa: BLE001 - whatever failed, the remote gave no answer
            self.down(p, f"the remote did not give a head commit ({type(e).__name__})")
            return
        ps = jobs.StateStore(p).load()
        hold = holds.get(p)
        d = decide(p, head, st, hold)
        if d in ("skip_held", "consider") and head == ps.get("ignored_head"):
            d = "skip_current"               # decided earlier: this head changes nothing that runs
        if d == "skip_current":
            self.up(p)
            self.idle(p, st)
            return
        if d == "skip_bad":
            self.up(p)
            log.info("%s: head %s is marked bad; not retried", p.id, head[:7])
            return
        self.consider(p, st, hold, head, d)

    def idle(self, p: Project, st: dict) -> None:
        """Nothing to deploy: forget a target and a waiting reason left from an earlier head."""
        if st["target"] is not None or st["waiting"] is not None:
            if not self.dry:
                status.write(p, target=None, waiting=None)
        self.keep(p, target_seen=None, held_notified=None)

    def consider(self, p: Project, st: dict, hold: dict | None, head: str, d: str) -> None:
        t = self.now()
        seen = jobs.StateStore(p).load().get("target_seen")
        if not isinstance(seen, dict) or seen.get("sha") != head or _epoch(seen.get("at")) is None:
            seen = {"sha": head, "at": _iso(t)}
            self.keep(p, target_seen=seen, held_notified=None)
        since = seen["at"]
        if st["target"] != head and not self.dry:
            status.write(p, target=head)
        if d == "skip_held":
            self.remind(p, hold, head, t)

        ci, detail = github.ci_state(p.repo, head, p.checks, self.token, self.fetch)
        if ci == "unknown":
            if detail == github.TOKEN_REJECTED:
                self.stuck(None, "token_rejected", "GitHub rejected GITHUB_TOKEN (HTTP 401); "
                           "replace it in the env file, or remove it for public repositories")
            else:
                self.down(p, detail)
            return
        self.up(p)
        if ci == "failed":
            log.info("%s: CI failed on %s (%s)", p.id, head[:7], detail)
            self.wait(p, st, "ci_failed", since)
            return
        if ci in ("pending", "missing"):
            old = _age(since, t) >= PENDING_REPORT_AFTER
            log.info("%s: CI %s on %s (%s)", p.id, ci, head[:7], detail)
            if ci == "missing":
                self.wait(p, st, "ci_missing", since)
            else:
                self.wait(p, st, "ci_pending" if old else None, since)
            if old:
                self.stuck(p, f"ci_{ci}", f"CI has been {ci} on {head[:7]} since {since}: {detail}")
            return

        # green
        known, pr = github.hold_label_pr(p.repo, head, self.token, self.fetch)
        if not known:
            self.down(p, "GitHub did not say whether the pull request is labelled")
            return
        if pr is not None and hold is None:
            reason = f"pull request {pr} carries the {github.HOLD_LABEL} label"
            hold = ({"reason": reason, "by": "label", "at": _iso(t), "pr": pr} if self.dry else
                    holds.set(p, reason, "label", pr=pr, now=lambda: _iso(self.now())))
        if hold is not None:
            self.wait(p, st, None, since)
            self.held(p, hold, head)
            return
        self.wait(p, st, None, since)

        if self.checkout.dirty(p):
            self.stuck(p, "dirty_checkout", f"{p.src} has local changes, so nothing was fetched")
            return
        try:
            self.checkout.fetch(p)
        except Exception as e:  # noqa: BLE001
            self.down(p, f"git fetch failed ({type(e).__name__})")
            return
        m = self.manifest_ok(p, st, head, since)
        if m is None:
            return
        if self.ignorable(p, st, m, head):
            return
        self.start(p, st, head)

    def self_update(self, probe: selfupdate.Probe) -> None:
        """Look at ha-deploy itself once per run and record the answer. Whatever goes wrong is logged
        and nothing else is touched: the apps and the heartbeat do not depend on it."""
        try:
            data = _load_json(_poll_json())
            cache = data.get("self_update") if isinstance(data.get("self_update"), dict) else {}
            before = dict(cache)
            result = selfupdate.check(probe, self.token, self.fetch, self.now, cache)
            if cache != before:
                data["self_update"] = cache
                _save_json(_poll_json(), data)
            status.write_self(installed=result.installed, latest_green=result.latest_green,
                              checked_at=_iso(self.now()))
            log.info("self update: %s", result.state)
        except Exception as e:  # noqa: BLE001 - never stops the run
            log.error("self update check failed: %r", e)

    def remind(self, p: Project, hold: dict, head: str, t: float) -> None:
        if _age(hold["at"], t) >= HOLD_REMIND_AFTER and self.due(f"{p.id}:stale_hold"):
            self.events.append(Event("stale_hold", p.id, {
                "since": hold["at"], "reason": hold["reason"], "by": hold["by"], "sha": head}))

    def held(self, p: Project, hold: dict, head: str) -> None:
        log.info("%s: %s is green but the project is held (%s)", p.id, head[:7], hold["reason"])
        if jobs.StateStore(p).load().get("held_notified") != head:
            self.keep(p, held_notified=head)
            self.events.append(Event("held", p.id, {
                "sha": head, "reason": hold["reason"], "by": hold["by"], "pr": hold["pr"]}))

    def manifest_ok(self, p: Project, st: dict, head: str, since: str) -> mf.Manifest | None:
        """The manifest at `head`, parsed and inside the pins; None (and a report) when not."""
        problem = None
        text = self.checkout.manifest(p, head)
        if text is None:
            problem = f"{mf.MANIFEST_PATH} does not exist at {head[:7]}"
        else:
            try:
                m = mf.parse(text)
            except mf.ManifestError as e:
                problem = f"{mf.MANIFEST_PATH} at {head[:7]} is not valid: {e}"
            else:
                if issues := mf.check_pins(m, p):
                    problem = f"{mf.MANIFEST_PATH} at {head[:7]} is outside the registry pins: {issues[0]}"
                else:
                    return m
        self.wait(p, st, "needs_registry_edit", since)
        self.stuck(p, "needs_registry_edit", problem)
        return None

    def ignorable(self, p: Project, st: dict, m: mf.Manifest, head: str) -> bool:
        """True (and the state file updated) when every file changed since the running release is
        under one of the manifest's ignore_paths."""
        if not m.ignore_paths:
            return False
        try:
            files = self.checkout.changed(p, st["running"], head)
        except Exception as e:  # noqa: BLE001 - when in doubt, deploy
            log.info("%s: cannot list the changed files (%s); deploying", p.id, type(e).__name__)
            return False
        if not all(any(f == ip or f.startswith(ip + "/") for ip in m.ignore_paths) for f in files):
            return False
        log.info("%s: %s changes only ignored paths; nothing to deploy", p.id, head[:7])
        if not self.dry:
            status.write(p, result="current", target=None, waiting=None)
            st["target"], st["waiting"] = None, None
        self.keep(p, ignored_head=head, target_seen=None, held_notified=None)
        return True

    def start(self, p: Project, st: dict, head: str) -> None:
        old = st["running"]
        if self.dry:
            self.events.append(Event("would_deploy", p.id, {"sha": head, "previous": old}))
            return
        try:
            outcome = self.deploy(p, head)
        except jobs.Busy:
            log.info("%s: a job is already running; will try again", p.id)
            return
        except jobs.StepFailed as e:
            self.stuck(p, "deploy_refused", str(e))
            return
        self.keep(p, target_seen=None, held_notified=None, ignored_head=None)
        after = status.read(p)
        info = {"sha": head, "previous": old, "log": after["log"]}
        log.info("%s: deploy of %s ended %s", p.id, head[:7], outcome.value)
        if outcome is release.Outcome.DEPLOYED:
            self.events.append(Event("deployed", p.id, {**info, "commits": after["commits"]}))
            return
        info["step"] = after["failed_step"]
        if outcome is release.Outcome.ROLLBACK_FAILED:
            holds.set(p, _one_line(f"rollback failed on {head[:7]} at {info['step']}; fix it by hand, "
                                   "then run ha-deploy release"), "cli", now=lambda: _iso(self.now()))
            self.problems.add(f"{p.id}:rollback_failed")
        self.events.append(Event(outcome.value, p.id, info))
