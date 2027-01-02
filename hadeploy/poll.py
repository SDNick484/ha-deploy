"""One poll run: deploy the newest green commit of every adopted release-mode project.

`ha-deploy poll` runs from cron every 5 minutes as the deploy user. For each release-mode
project that has been adopted, it asks the remote for the head of the branch, and then:

    head is what is running                     nothing at all (no fetch, no API call, no event)
    head is on the project's bad list           nothing (a failed SHA is never retried by itself)
    the manifest at the head is not usable      report it; nothing is built
    every changed file is in ignore_paths       keep what runs; result "current"; no API call

What is left has a candidate, the one commit this run judges and may deploy:

    candidate is on the project's bad list      nothing, and no older commit in its place
    project is held                             record the target, report; never deploy
    CI is not green (pending, failed, missing)  record why in the state file's `waiting`
    GitHub did not answer usefully              wait; never deploy on an unknown answer; from the
                                                second run in a row, record that in `waiting`
    the PR carries the hold-deploy label        set a hold naming the PR; never deploy
    otherwise                                   release.deploy(candidate), and report what came back

The candidate is the newest commit on the branch's first-parent line that changes something outside
the manifest's ignore_paths, so commits that only change ignored paths (which often have no CI at
all) cannot block the code below them. Without ignore_paths it is the head. It is also the head
whenever the history does not give a clear answer (see _Run.candidate): the head is then judged by
its own CI, and nothing is guessed. Finding it takes a fetch, so it is done once per head and
remembered in the project's private state.json (`candidate`, beside `ignored_head`).

A candidate whose own CI is not green is green all the same when a commit after it passed what it
lacks: only ignored paths changed in between, so the same code was tested (github.ci_state). Without
that, a second merge that cancels the CI run of the first would keep it from being deployed.

Only the newest candidate is ever considered, so two merges during one deploy cost one deploy. The
whole run holds the global build lock without waiting: a second run, or a run while a button
deploy is going, exits quietly. The lock file records the pid and start time of the run, so a
run that finds the lock held for more than 30 minutes can say so.

Problems a person has to look at become `stuck` events, repeated at most every 24 hours per
reason, and a hold that has gone stale becomes a `stale_hold` event on the same footing: this
module is the only place that decides an event has already been sent.

Compose projects (mode=compose) come last in a run, after the heartbeat: what their containers run and
whether the image's tag points at a newer one (hadeploy/compose.py). That is reported in the state file and as
one `image_available` event per new digest. A failure in it is logged and shown in the project's own state, and
does not touch the other projects. With auto=yes on its registry line, a newer image is also installed
(hadeploy/upgrade.py) once it was there for AUTO_AFTER, unless the project is held, does not run well as it is, or
that image failed here before. An upgrade that something cut off is finished whatever auto= says.

`ha-deploy poll --fresh` asks the registries about those images now, instead of using an answer of the last
hour. It changes nothing else: a registry that is in a wait is not asked, and a sighting of a new image counts
like any other, so auto=yes is not sped up.

Once per run, after the projects, the poll also looks at ha-deploy itself (hadeploy/selfupdate.py):
whether `main` has a green commit that is not installed. That is only reported (status/self.json and
the update entity), never acted on, and a failure in it is logged and changes nothing else. `ha-deploy poll` hands the
events to notify.publish after the run (the lock is already released by then). `run_once` only
decides and returns Events; everything outside the decision (git, the
GitHub API, the clock, the deploy itself) is passed in, so no test reaches the network.
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import math
import os
import subprocess
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from . import compose, github, holds, jobs, release, selfupdate, status, upgrade
from . import manifest as mf
from .registry import Project

log = logging.getLogger("hadeploy.poll")

PENDING_REPORT_AFTER = 2 * 3600      # CI still pending: report after 2 hours
UNREACHABLE_AFTER = 3600             # GitHub (or the remote) unusable: alarm after 1 hour
LOCK_STALE_AFTER = 30 * 60           # another run holding the lock this long: say so
WALK_LIMIT = 1000                    # commits looked at to find the candidate; past it, use the head
SAME_CODE_LIMIT = 5                  # commits after the candidate asked about when its own CI is not green
STUCK_EVERY = 24 * 3600              # a stuck reason repeats at most this often
AUTO_AFTER = 3600                    # auto=yes: a new image has to be there this long, in two runs
HOLD_REMIND_AFTER = 3 * 24 * 3600    # a hold while behind: remind after 3 days
SHA_RE = release.SHA_RE
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"

DECISIONS = ("skip_current", "skip_bad", "skip_held", "consider")


@dataclass(frozen=True)
class Event:
    kind: str                # deployed | rolled_back | rollback_failed | failed_before_switch |
                             # held | stale_hold | stuck | image_available (and, in --dry-run only,
                             # candidate | would_deploy | would_upgrade)
    project: str | None
    fields: dict


def decide(p: Project, sha: str, st: dict, hold: dict | None) -> str:
    """What to do about `sha` (the head, then the candidate) for project `p`, given its state file
    and hold."""
    if sha == st["running"]:
        return "skip_current"
    if sha in st["bad"]:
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


def _ignores(p: Project, m: mf.Manifest | None, f: str) -> bool:
    """True when `f` is one of the manifest's ignore_paths or under one, and is not something the
    deployer itself reads, runs, or installs for `p`."""
    if m is None or f in (p.manifest, *m.build, *(m.migrate or ()), *m.init_scripts.values(),
                          *(job.script for job in m.cron)):
        return False
    return any(f == ip or f.startswith(ip + "/") for ip in m.ignore_paths)


def _ignored(p: Project, ms: tuple[mf.Manifest | None, ...], files: list[str]) -> bool:
    """True when every manifest ignores every one of `files`. The poll passes the head's manifest
    and the running release's: a commit cannot widen what is ignored about the commits before it."""
    return all(_ignores(p, m, f) for f in files for m in ms)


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


def compose_cache() -> tuple[dict, dict]:
    """(what the image registries answered in earlier runs, a copy to tell whether it changed)."""
    data = _load_json(_poll_json()).get("compose")
    data = data if isinstance(data, dict) else {}
    return data, copy.deepcopy(data)


def keep_compose_cache(cache: dict, before: dict) -> None:
    if cache != before:
        data = _load_json(_poll_json())
        data["compose"] = cache
        _save_json(_poll_json(), data)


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
    """Reads of a project's git checkout. Tests pass a fake with the same methods."""

    def dirty(self, p: Project) -> bool:
        return bool(jobs.git(p, "status", "--porcelain", "--untracked-files=no"))

    def fetch(self, p: Project) -> None:
        jobs.git(p, "fetch", "--prune", "origin", f"+refs/heads/{p.branch}:refs/remotes/origin/{p.branch}")

    def manifest(self, p: Project, sha: str) -> str | None:
        """The project's manifest as committed at `sha`, or None when the commit has none."""
        proc = subprocess.Popen(["git", "-C", p.src, "show", f"{sha}:{p.manifest}"],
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

    def commits(self, p: Project, old: str, new: str, limit: int) -> list[str]:
        """The commits of `new` that `old` does not contain, newest first and at most `limit`,
        following only the first parent of a merge (the branch itself, not what was merged in)."""
        return jobs.git(p, "rev-list", "--first-parent", f"--max-count={limit}", f"{old}..{new}").split()

    def contains(self, p: Project, new: str, old: str) -> bool:
        """True when `old` is `new` or an ancestor of it. Raises when git cannot tell."""
        base = jobs.git(p, "rev-list", "--max-count=1", old, f"^{new}")
        return base == ""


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


def run_upgrade(p: Project) -> upgrade.Result:
    """upgrade.upgrade as a poll-started job, on the same terms as run_deploy. The state file's `last` job is
    recorded as it is for any other."""
    plock = jobs.FileLock(os.path.join(jobs.project_dir(p), "lock"))
    if not plock.acquire():
        raise jobs.Busy(f"{p.id} already has a job running")
    job = None
    try:
        job = jobs.Job(p, "upgrade", f"poll-{uuid.uuid4().hex[:8]}", lambda _p, _s: None)
        try:
            result = upgrade.upgrade(job)
            ok = result.outcome in ("deployed", "current")
            job.status, job.error = "succeeded" if ok else "failed", None if ok else result.reason
            return result
        except Exception as e:
            job.status, job.error = "failed", jobs.printable(str(e))
            raise
        finally:
            job.store.update(last=job.record())
    finally:
        if job is not None:
            job._log.close()
        plock.release()


def upgrade_event(p: Project, r: upgrade.Result) -> Event:
    """What a finished upgrade or rollback has to say, whoever started it."""
    return Event(r.outcome, p.id, {"step": r.step, "reason": r.reason, "log": status.read(p)["log"]})


def tell(env: dict, p: Project, job: jobs.Job, projects: dict[str, Project]) -> None:
    """Publish what a compose project's job ended in, for a job that no poll run started. A rollback that somebody
    asked for and that worked is not news."""
    from . import notify
    r = job.result
    news = r is not None and r.outcome != "current" and (r.outcome, r.step) != ("rolled_back", "manual")
    notify.publish(env, [upgrade_event(p, r)] if news else [], projects=projects, republish=[p.id])


# ---------------------------------------------------------------- one run

def run_once(projects, env: dict, *, remote_head: Callable[[Project], str],
             deploy: Callable[[Project, str], release.Outcome], fetch: github.Fetch,
             now: Callable[[], float], checkout: Checkout | None = None,
             dry_run: bool = False, self_probe: selfupdate.Probe | None = None,
             compose_probe: compose.Probe | None = None,
             upgrader: Callable[[Project], upgrade.Result] | None = None, fresh: bool = False) -> list[Event]:
    """One poll run over `projects` (a registry dict or an iterable of Projects).

    `remote_head(p)` is the branch head on the remote, `deploy(p, sha)` runs the deploy and
    returns its Outcome (or raises jobs.Busy or jobs.StepFailed), `fetch` is the GitHub fetch,
    `now()` is the epoch time, `checkout` the git reads. With dry_run nothing is written or
    deployed: the events say what would happen. `self_probe` reads what ha-deploy itself has
    installed and what its remote head is; without one the self update check is skipped. `compose_probe`
    reads what the compose projects run and what the registries have; without one they are skipped. `upgrader(p)`
    upgrades one, or finishes what was cut off; without one they are only looked at. With `fresh` the image
    registries are asked again, unless they are in a wait."""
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
    if fresh:
        log.info("fresh look: the image registries are asked again, unless they are in a wait")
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
        if compose_probe is not None:
            known = set(run.problems)
            run.compose_projects([p for p in projects if p.mode == "compose"], compose_probe, upgrader, fresh)
            if run.problems != known and not dry_run:
                try:
                    status.heartbeat(False, sorted(run.problems))
                except OSError as e:
                    log.error("could not write the heartbeat: %r", e)
    finally:
        if not dry_run:
            lock.release()
    return run.events


def judge(p: Project, env: dict, *, remote_head: Callable[[Project], str] = git_remote_head,
          fetch: github.Fetch = github.http_fetch, now: Callable[[], float] = time.time,
          checkout: Checkout | None = None) -> tuple[str | None, str]:
    """(the commit a deploy of release-mode project `p` may take now, ""), or (None, why there is none).

    For a deploy that somebody asks for over MQTT, where every login of the broker can: it gets what
    the poll would deploy and nothing else, so a hold, the bad list, and CI count for it as well. The
    running release is the answer when there is nothing newer. This writes nothing and sends no
    event: what needs a person is the next poll run's to report."""
    if hold := holds.get(p):
        return None, f"the project is held ({hold['reason']})"

    def deploy(_p, _sha):
        raise AssertionError("a dry run deploys nothing")
    run = _Run(env, remote_head, deploy, fetch, now, checkout or Checkout(), True)
    run.project(p)
    for e in run.events:
        if e.kind == "would_deploy":
            return e.fields["sha"], ""
    if run.nothing:
        return status.read(p)["running"], ""
    return None, run.why or "the poll would not deploy it"


class _Run:
    def __init__(self, env, remote_head, deploy, fetch, now, checkout, dry):
        self.token = (env.get("GITHUB_TOKEN") or "").strip() or None
        self.remote_head, self.deploy, self.fetch = remote_head, deploy, fetch
        self.now, self.checkout, self.dry = now, checkout, dry
        self.events: list[Event] = []
        self.problems: set[str] = set()
        self.why = ""                        # what last spoke against a deploy, and
        self.nothing = False                 # whether there was simply nothing to deploy (for judge)

    # -- bookkeeping
    def keep(self, p: Project, **kw) -> None:
        """Merge into the project's private state.json (a None removes the key)."""
        if self.dry:
            return
        store = jobs.StateStore(p)
        with store.locked():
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
            try:
                _save_json(_poll_json(), data)
            except OSError as e:        # a full disk: better an event too often than none at all
                log.error("cannot record that %s was sent: %r", key, e)
        return True

    def stuck(self, p: Project | None, reason: str, detail: str, **fields) -> None:
        key = f"{p.id}:{reason}" if p else reason
        self.why = detail
        self.problems.add(key)
        log.warning("stuck %s: %s", key, detail)
        if self.due(key):
            self.events.append(Event("stuck", p.id if p else None,
                                     {"reason": reason, "detail": _one_line(detail), **fields}))

    def down(self, p: Project, detail: str, st: dict | None = None) -> None:
        """GitHub or the remote gave no usable answer: wait, and alarm after an hour of it. With `st`
        (a commit is waiting for the answer) the state file says so from the second run in a row on,
        so one missed answer changes nothing that is published."""
        ps = jobs.StateStore(p).load()
        since = ps.get("down_since")
        if _epoch(since) is None:
            since = _iso(self.now())
            self.keep(p, down_since=since)
        elif st is not None:
            self.wait(p, st, "github_unreachable", since)
        self.no(p, f"waiting, no usable answer ({detail})")
        if _age(since, self.now()) >= UNREACHABLE_AFTER:
            self.stuck(p, "github_unreachable", f"no usable answer from GitHub since {since}: {detail}")

    def no(self, p: Project, why: str) -> None:
        """Log and remember why this run does not deploy `p`."""
        self.why = why
        log.info("%s: %s", p.id, why)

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
            self.no(p, "not adopted yet; skipping")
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
            self.nothing = True
            self.up(p)
            self.idle(p, st)
            return
        if d == "skip_bad":
            self.up(p)
            self.no(p, f"head {head[:7]} is marked bad; not retried")
            return
        sha = self.candidate(p, st, hold, head)
        if sha is None:
            return                           # nothing to deploy, or a problem that is now reported
        if sha != head:
            log.info("%s: %s is the candidate; the commits after it, up to the head %s, change only "
                     "ignored paths", p.id, sha[:7], head[:7])
            if self.dry:
                self.events.append(Event("candidate", p.id, {
                    "sha": sha, "head": head,
                    "detail": "not the head: the commits after it change only ignore_paths"}))
            d = decide(p, sha, st, hold)
            if d == "skip_bad":
                self.up(p)
                self.idle(p, st)
                self.no(p, f"candidate {sha[:7]} is marked bad; not retried")
                return
        self.consider(p, st, hold, sha, d, head)

    # -- the candidate
    def candidate(self, p: Project, st: dict, hold: dict | None, head: str) -> str | None:
        """The commit to judge and deploy for `head`, or None when there is nothing more to do in
        this run: only ignored paths changed (recorded as `current`), or a problem was reported.

        A project that is held deploys nothing, so for it a problem is not reported here: its head
        is judged, and the problem comes up when the hold is lifted."""
        running = st["running"]
        memo = jobs.StateStore(p).load().get("candidate")
        if (isinstance(memo, dict) and memo.get("head") == head and memo.get("running") == running
                and isinstance(memo.get("sha"), str) and SHA_RE.match(memo["sha"])):
            return memo["sha"]
        if self.checkout.dirty(p):
            if hold is not None:
                return head
            self.dirty(p)
            return None
        try:
            self.checkout.fetch(p)
        except Exception as e:  # noqa: BLE001
            self.down(p, f"git fetch failed ({type(e).__name__})")
            return None
        m, problem = self.manifest(p, head)
        if m is not None and not m.ignore_paths:
            return self.chosen(p, running, head, head)       # its pins are checked once CI is green
        if m is None or problem is not None:
            if hold is not None:
                return head
            self.up(p)
            self.bad_manifest(p, st, problem, self.seen(p, st, head))
            return None

        try:
            ms = (m, self.manifest(p, running)[0])
            nothing = _ignored(p, ms, self.checkout.changed(p, running, head))
            older = not nothing and self.checkout.contains(p, running, head)
            sha = head if nothing or older else self.walk(p, st, ms, head)
        except Exception as e:  # noqa: BLE001 - not remembered, so the next run looks again
            log.info("%s: cannot read the history up to %s (%s); judging the head", p.id, head[:7],
                     type(e).__name__)
            return head
        if nothing:
            self.nothing = True
            log.info("%s: %s changes only ignored paths; nothing to deploy", p.id, head[:7])
            self.up(p)
            if not self.dry:
                status.write(p, result="current", target=None, waiting=None)
                st["target"], st["waiting"] = None, None
            self.keep(p, ignored_head=head, candidate=None, target_seen=None, held_notified=None)
            return None
        if older:
            if hold is not None:
                return head
            self.up(p)
            self.idle(p, st)
            self.stuck(p, "deploy_refused", f"the head {head[:7]} is older than {running[:7]}, which is "
                       "running; deploy it by hand if that is wanted")
            return None
        return self.chosen(p, running, head, sha)

    def chosen(self, p: Project, running: str, head: str, sha: str) -> str:
        """Remember the candidate, so the same head over the same release costs no fetch again."""
        self.keep(p, candidate={"head": head, "running": running, "sha": sha})
        return sha

    def walk(self, p: Project, st: dict, ms: tuple[mf.Manifest | None, ...], head: str) -> str:
        """The newest first-parent commit after the running one that changes something outside
        ignore_paths; the head when there is no such commit to be sure about."""
        running = st["running"]
        commits = self.checkout.commits(p, running, head, WALK_LIMIT + 1)
        for sha in commits[:WALK_LIMIT]:
            # Up to here only ignored paths changed, so a bad commit carries the candidate's code:
            # deploying the candidate would retry what failed, or undo a rollback made by hand.
            if sha in st["bad"] or not _ignored(p, ms, self.checkout.changed(p, f"{sha}^1", sha)):
                break
        else:
            log.warning("%s: no candidate in the newest %d commits up to %s; judging the head", p.id,
                        min(len(commits), WALK_LIMIT), head[:7])
            return head
        if sha != head and not self.checkout.contains(p, sha, running):
            log.warning("%s: %s does not contain the running %s; judging the head %s", p.id, sha[:7],
                        running[:7], head[:7])
            return head
        return sha

    def idle(self, p: Project, st: dict) -> None:
        """Nothing to deploy: forget a target and a waiting reason left from an earlier head."""
        if st["target"] is not None or st["waiting"] is not None:
            if not self.dry:
                status.write(p, target=None, waiting=None)
        self.keep(p, target_seen=None, held_notified=None)

    def seen(self, p: Project, st: dict, sha: str) -> str:
        """Record `sha` as the target; returns when it was first seen as the target."""
        seen = jobs.StateStore(p).load().get("target_seen")
        if not isinstance(seen, dict) or seen.get("sha") != sha or _epoch(seen.get("at")) is None:
            seen = {"sha": sha, "at": _iso(self.now())}
            self.keep(p, target_seen=seen, held_notified=None)
        if st["target"] != sha and not self.dry:
            status.write(p, target=sha)
        return seen["at"]

    def same_code(self, p: Project, sha: str, head: str) -> list[str]:
        """The newest commits after the candidate `sha`, up to the head. Only ignored paths changed in
        them (see walk), so their CI tested the candidate's code."""
        if sha == head:
            return []
        try:
            return self.checkout.commits(p, sha, head, SAME_CODE_LIMIT)
        except Exception as e:  # noqa: BLE001 - then the candidate's own CI decides
            log.info("%s: cannot list the commits after %s (%s)", p.id, sha[:7], type(e).__name__)
            return []

    def consider(self, p: Project, st: dict, hold: dict | None, sha: str, d: str, head: str) -> None:
        """Judge the candidate `sha`, and deploy it when nothing speaks against it."""
        t = self.now()
        since = self.seen(p, st, sha)
        if d == "skip_held":
            self.remind(p, hold, sha, t)

        ci, detail = github.ci_state(p.repo, sha, p.checks, self.token, self.fetch,
                                     same_code=self.same_code(p, sha, head))
        if ci == "unknown":
            if detail == github.TOKEN_REJECTED:
                self.stuck(None, "token_rejected", "GitHub rejected GITHUB_TOKEN (HTTP 401); "
                           "replace it in the env file, or remove it for public repositories")
                self.wait(p, st, "token_rejected", since)
            else:
                self.down(p, detail, st)
            return
        if ci != "green":                    # when it is, GitHub has one more question to answer
            self.up(p)
        if ci == "failed":
            self.no(p, f"CI failed on {sha[:7]} ({detail})")
            self.wait(p, st, "ci_failed", since)
            return
        if ci in ("pending", "missing"):
            old = _age(since, t) >= PENDING_REPORT_AFTER
            self.no(p, f"CI {ci} on {sha[:7]} ({detail})")
            if ci == "missing":
                self.wait(p, st, "ci_missing", since)
            else:
                self.wait(p, st, "ci_pending" if old else None, since)
            if old:
                self.stuck(p, f"ci_{ci}", f"CI has been {ci} on {sha[:7]} since {since}: {detail}")
            return

        # green
        log.info("%s: CI is green on %s (%s)", p.id, sha[:7], detail)
        known, pr = github.hold_label_pr(p.repo, sha, self.token, self.fetch)
        if not known:
            self.down(p, "GitHub did not say whether the pull request is labelled", st)
            return
        self.up(p)
        if pr is not None and hold is None:
            reason = f"pull request {pr} carries the {github.HOLD_LABEL} label"
            hold = ({"reason": reason, "by": "label", "at": _iso(t), "pr": pr} if self.dry else
                    holds.set(p, reason, "label", pr=pr, now=lambda: _iso(self.now())))
        if hold is not None:
            self.wait(p, st, None, since)
            self.held(p, hold, sha)
            return
        self.wait(p, st, None, since)

        if self.checkout.dirty(p):
            self.dirty(p)
            return
        _m, problem = self.manifest(p, sha)
        if problem is not None:
            self.bad_manifest(p, st, problem, since)
            return
        self.start(p, st, sha)

    def dirty(self, p: Project) -> None:
        self.stuck(p, "dirty_checkout", f"{p.src} has local changes, so nothing was fetched or deployed")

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

    def compose_projects(self, projects: list[Project], probe: compose.Probe, upgrader, fresh: bool) -> None:
        """Look at every compose project once per run, and upgrade the ones that are due. Whatever goes wrong is
        logged and stays with the project."""
        if not projects:
            return
        cache, before = compose_cache()
        up = compose.Upstream(cache, self.now, probe.fetch, fresh)
        if fresh:
            for until, why in up.waits().values():
                log.info("fresh look: %s; not asked before %s", why, _iso(math.ceil(until)))
        used: set[str] | None = set()
        for p in projects:
            try:
                section = compose.look(p, up, probe)
                if section["error"]:
                    log.warning("%s: cannot inspect the compose project: %s", p.id, section["error"])
                    used = None                  # its images are not known, so nothing is forgotten
                else:
                    log.info("%s: containers %s, images %s", p.id, section["status"], section["image_state"])
                if used is not None:
                    used |= upgrade.images(section)
                if not self.dry:
                    status.write(p, compose={**section, "checked_at": _iso(self.now())})
                self.new_images(p, section)
                if self.upgrade_due(p, section, lambda p=p: compose.look(p, up, probe), up) and upgrader:
                    self.start_upgrade(p, upgrader)
            except Exception as e:  # noqa: BLE001 - one project's failure never stops the others
                log.error("%s: compose check failed: %r", p.id, e)
                used = None
        if used is not None:
            up.forget_others(used)
        if not self.dry:
            try:
                keep_compose_cache(cache, before)
            except OSError as e:
                log.error("cannot keep what the image registries answered: %r", e)

    def new_images(self, p: Project, section: dict) -> None:
        """One image_available event for each image and digest, remembered in the project's state.json."""
        told = jobs.StateStore(p).load().get("image_told")
        told = dict(told) if isinstance(told, dict) else {}
        before = dict(told)
        for s in section["services"]:
            if s["state"] == "behind" and told.get(s["image"]) != s["available"]:
                told[s["image"]] = s["available"]
                self.events.append(Event("image_available", p.id, {
                    "service": s["name"], "image": s["image"], "installed": compose.short(s["installed"]),
                    "available": compose.short(s["available"])}))
        if not section["error"]:
            told = {k: v for k, v in told.items() if k in {s["image"] for s in section["services"]}}
        if told != before:
            self.keep(p, image_told=told)

    def upgrade_due(self, p: Project, section: dict, look: Callable[[], dict], up: compose.Upstream) -> bool:
        """Whether this run upgrades `p` now. Also remembers when each waiting image was first seen, and
        forgets a failed digest once the tag points at another one."""
        t = self.now()
        behind = {s["image"]: s["available"] for s in section["services"] if s["state"] == "behind"}
        ps = jobs.StateStore(p).load()
        if not section["error"]:
            old = ps.get("image_seen") if isinstance(ps.get("image_seen"), dict) else {}
            seen = {}
            for image, digest in behind.items():
                e = old.get(image)
                same = isinstance(e, dict) and e.get("digest") == digest and _epoch(e.get("at")) is not None
                seen[image] = e if same else {"digest": digest, "at": _iso(t)}
            tags = {s["image"]: s["available"] for s in section["services"] if s["available"]}
            bad = {i: d for i, d in upgrade.bad_digests(p).items() if i not in tags or tags[i] in d}
            self.keep(p, image_seen=seen or None, image_bad=bad or None)
        if section["unfinished"]:
            if status.read(p)["result"] == "rollback_failed":
                self.no(p, "its last rollback failed; waiting for somebody to look")
                self.problems.add(f"{p.id}:rollback_failed")
                return False
            log.warning("%s: the last %s was cut off; finishing it", p.id, section["unfinished"])
            return True
        if section["error"] or not behind:
            return False
        if hold := holds.get(p):
            self.remind(p, hold, None, t)
            self.no(p, f"a newer image is available, but the project is held ({hold['reason']})")
            return False
        if not p.auto:
            return False
        if failed := [i for i, d in behind.items() if d in bad.get(i, [])]:
            self.no(p, f"the newer image of {failed[0]} failed here before; not retried")
            return False
        if section["blocked"]:
            self.stuck(p, "upgrade_refused", section["blocked"])
            return False
        for s in section["services"]:
            if s["state"] == "behind" and s["edited"]:
                self.stuck(p, "compose_edited", f"the compose file changed for {s['name']} since its container was created, "
                           "and an upgrade would apply that; apply it by hand, or press Install")
                return False
            if s["state"] == "behind" and (s["container"] != "running" or s["health"] in ("unhealthy", "starting")):
                self.no(p, f"{s['name']} does not run well as it is, so an upgrade could not be judged")
                return False
        if section["healthy"] is False:
            self.no(p, "its health URL does not answer as it should, so an upgrade could not be judged")
            return False
        if any(_age(e["at"], t) < AUTO_AFTER for e in seen.values()):
            self.no(p, f"a newer image is available; it is installed once it was there for {AUTO_AFTER // 60} minutes")
            return False
        up.expire(upgrade.images(section))              # what the registry said may be an hour old
        again = {s["image"]: s["available"] for s in look()["services"] if s["state"] == "behind"}
        if again != behind:
            self.no(p, "the tag has just moved again, or the registry gave no answer; waiting")
            return False
        return True

    def start_upgrade(self, p: Project, upgrader: Callable[[Project], upgrade.Result]) -> None:
        if self.dry:
            self.events.append(Event("would_upgrade", p.id, {}))
            return
        try:
            result = upgrader(p)
        except jobs.Busy:
            log.info("%s: a job is already running; will try again", p.id)
            return
        except jobs.StepFailed as e:
            self.stuck(p, "upgrade_refused", str(e))
            return
        log.info("%s: upgrade ended %s", p.id, result.outcome)
        if result.outcome == "rollback_failed":
            self.problems.add(f"{p.id}:rollback_failed")
        if result.outcome != "current":
            self.events.append(upgrade_event(p, result))

    def remind(self, p: Project, hold: dict, sha: str | None, t: float) -> None:
        if _age(hold["at"], t) >= HOLD_REMIND_AFTER and self.due(f"{p.id}:stale_hold"):
            self.events.append(Event("stale_hold", p.id, {
                "since": hold["at"], "reason": hold["reason"], "by": hold["by"], "sha": sha}))

    def held(self, p: Project, hold: dict, sha: str) -> None:
        self.no(p, f"{sha[:7]} is green but the project is held ({hold['reason']})")
        if jobs.StateStore(p).load().get("held_notified") != sha:
            self.keep(p, held_notified=sha)
            self.events.append(Event("held", p.id, {
                "sha": sha, "reason": hold["reason"], "by": hold["by"], "pr": hold["pr"]}))

    def manifest(self, p: Project, sha: str) -> tuple[mf.Manifest | None, str | None]:
        """(the manifest at `sha`, None when it cannot be parsed; what is wrong with it, None when
        it is valid and inside the registry pins)."""
        text = self.checkout.manifest(p, sha)
        if text is None:
            return None, f"{p.manifest} does not exist at {sha[:7]}"
        try:
            m = mf.parse(text)
        except mf.ManifestError as e:
            return None, f"{p.manifest} at {sha[:7]} is not valid: {e}"
        if issues := mf.check_pins(m, p):
            return m, f"{p.manifest} at {sha[:7]} is outside the registry pins: {issues[0]}"
        return m, None

    def bad_manifest(self, p: Project, st: dict, problem: str, since: str) -> None:
        self.wait(p, st, "needs_registry_edit", since)
        self.stuck(p, "needs_registry_edit", problem)

    def start(self, p: Project, st: dict, sha: str) -> None:
        old = st["running"]
        if self.dry:
            self.events.append(Event("would_deploy", p.id, {"sha": sha, "previous": old}))
            return
        try:
            outcome = self.deploy(p, sha)
        except jobs.Busy:
            log.info("%s: a job is already running; will try again", p.id)
            return
        except jobs.StepFailed as e:
            self.stuck(p, "deploy_refused", str(e))
            return
        self.keep(p, target_seen=None, held_notified=None, ignored_head=None)
        after = status.read(p)
        info = {"sha": sha, "previous": old, "log": after["log"]}
        log.info("%s: deploy of %s ended %s", p.id, sha[:7], outcome.value)
        if outcome is release.Outcome.DEPLOYED:
            self.events.append(Event("deployed", p.id, {**info, "commits": after["commits"]}))
            return
        info["step"] = after["failed_step"]
        if outcome is release.Outcome.ROLLBACK_FAILED:
            holds.set(p, _one_line(f"rollback failed on {sha[:7]} at {info['step']}; fix it by hand, "
                                   "then run ha-deploy release"), "cli", now=lambda: _iso(self.now()))
            self.problems.add(f"{p.id}:rollback_failed")
        self.events.append(Event(outcome.value, p.id, info))
