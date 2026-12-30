"""Actions: status / pull / build / restart / deploy / rollback, and upgrade / rollback of a compose project.

Runs as the unprivileged `deploy` user. The privileged steps go through doas
(see rootctl.doas_rules). Recipe mode permits build (which runs npm, pip, and tests
as the project's build user) and promote for the project, plus restart and status for
each of its services:
    doas -n /opt/ha-deploy/bin/ha-deploy-root build <id>
    doas -n /opt/ha-deploy/bin/ha-deploy-root promote <id>
    doas -n /sbin/rc-service <service> restart
Release mode permits six root verbs per project instead: build, apply-system,
snapshot, restore, activate and migrate, each run as `ha-deploy-root <verb> <id>`.
Compose mode permits compose-inspect, compose-upgrade, compose-rollback, and compose-confirm.
"""
from __future__ import annotations

import codecs
import collections
import datetime as dt
import errno
import fcntl
import io
import json
import logging
import os
import re
import selectors
import shutil
import signal
import subprocess
import tarfile
import threading
import time

from . import LOG_DIR, RC_SERVICE, ROOT_HELPER, STATE_DIR, guard, status, verify
from .registry import Project

LOG_TAIL = 20
KEEP_LOGS = 200             # job logs kept per project; install.sh also drops those older than 90 days
KEEP_STATUS_LOGS = 20       # `status` jobs apart, so that they cannot push out the log of a deploy
PUBLISH_INTERVAL = 2.0
BUILD_LOCK_WAIT = 900      # seconds a job waits for another project's build
HEALTH_WAIT = 45           # seconds to wait for the health URL after a restart
CMD_TIMEOUT = 900
RECIPE_BUILD_TIMEOUT = 2100  # the build verb stops by itself before this (recipebuild.TOTAL_TIMEOUT)
EXIT_GRACE = 2.0           # seconds to keep reading after a command exits (its last output)
KILL_WAIT = 5.0            # seconds to wait for a killed command to go away
POLL_EVERY = 0.5           # how often Job.run checks whether a silent command has exited
DOAS = "/usr/bin/doas"
GITHUB_KNOWN_HOSTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "github_known_hosts")
HOST_KEYS = "ssh-ed25519,ecdsa-sha2-nistp256,rsa-sha2-512,rsa-sha2-256"

log = logging.getLogger("ha-deploy")


class StepFailed(Exception):  # noqa: N818 - public name, used across modules and tests
    pass


class Busy(Exception):  # noqa: N818 - public name, used across modules and tests
    pass


_CONTROL = re.compile("[\x00-\x08\x0a-\x1f\x7f-\x9f]")        # all but the tab


def printable(text: str) -> str:
    """`text` with its control characters spelled out. Commands print what a repository chose, and an
    escape sequence in it could rewrite the terminal of whoever reads the log."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m[0]):02x}", text)


def utcnow() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def project_dir(p: Project) -> str:
    return os.path.join(STATE_DIR, p.id)


def artifact_dir(p: Project) -> str:
    return os.path.join(STATE_DIR, "artifacts", p.id)


# ---------------------------------------------------------------- persistent state

class StateStore:
    """Per-project facts that must survive restarts (deploy-owned JSON)."""

    def __init__(self, p: Project):
        self.path = os.path.join(project_dir(p), "state.json")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)

    def load(self) -> dict:
        """The saved state; {} when there is none or the file is damaged. A damaged file (empty,
        cut short by a crash, or not a JSON object) is kept as state.json.damaged so the deployed
        SHA can be recovered by hand, and a recipe-mode deploy then stops at "no deployed
        baseline recorded", which is the safe outcome."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except ValueError as e:             # JSONDecodeError and UnicodeDecodeError
            return self._damaged(f"not valid JSON ({e})")
        if not isinstance(data, dict):
            return self._damaged(f"a JSON {type(data).__name__}, not an object")
        return data

    def _damaged(self, why: str) -> dict:
        kept = self.path + ".damaged"
        try:
            os.replace(self.path, kept)
            log.warning("state file %s is damaged: %s; kept as %s and starting empty",
                        self.path, why, kept)
        except OSError as e:
            log.warning("state file %s is damaged: %s; could not keep a copy (%r); treating it as empty",
                        self.path, why, e)
        return {}

    def save(self, data: dict) -> None:
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    def locked(self):
        return status.locked(os.path.join(os.path.dirname(self.path), "state.lock"))

    def update(self, **kw) -> dict:
        with self.locked():
            data = self.load()
            data.update(kw)
            self.save(data)
        return data


# ---------------------------------------------------------------- locks

class FileLock:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path, self.fd = path, None

    def acquire(self, wait: float = 0) -> bool:
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o640)
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES):
                    raise
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    self.fd = None
                    return False
                time.sleep(1)

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


# ---------------------------------------------------------------- git

def git_env(p: Project) -> dict:
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": STATE_DIR,
           "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8"}
    if p.ssh_key:
        # GitHub's keys are pinned, and a server may offer only the kinds of key that are: another kind
        # would count as new, which accept-new takes. Other git hosts are trusted on first use.
        env["GIT_SSH_COMMAND"] = (f"ssh -i {p.ssh_key} -o IdentitiesOnly=yes -o BatchMode=yes "
                                  f"-o GlobalKnownHostsFile={GITHUB_KNOWN_HOSTS} -o HostKeyAlgorithms={HOST_KEYS} "
                                  f"-o StrictHostKeyChecking=accept-new "
                                  f"-o UserKnownHostsFile={STATE_DIR}/known_hosts")
    return env


def git(p: Project, *args: str, check: bool = True) -> str:
    r = subprocess.run(["git", "-C", p.src, *args], env=git_env(p), capture_output=True,
                       text=True, errors="replace", timeout=120)
    if check and r.returncode != 0:
        raise StepFailed(f"git {' '.join(args)}: {(r.stderr or r.stdout).strip()}")
    return r.stdout.strip()


def git_info(p: Project) -> dict:
    """Cheap, local-only view of the checkout (no network)."""
    info = {"branch": None, "sha": None, "remote_sha": None, "behind": None, "dirty": None}
    if not os.path.isdir(os.path.join(p.src, ".git")):
        info["error"] = f"no checkout at {p.src}"
        return info
    try:
        info["branch"] = git(p, "rev-parse", "--abbrev-ref", "HEAD")
        info["sha"] = git(p, "rev-parse", "HEAD")
        info["remote_sha"] = git(p, "rev-parse", f"origin/{p.branch}", check=False) or None
        if info["remote_sha"]:
            info["behind"] = int(git(p, "rev-list", "--count", f"HEAD..origin/{p.branch}"))
        info["dirty"] = bool(git(p, "status", "--porcelain", "--untracked-files=no"))
    except StepFailed as e:
        info["error"] = str(e)
    except subprocess.TimeoutExpired as e:
        info["error"] = f"git timed out after {e.timeout:g}s"
    except OSError as e:
        info["error"] = f"cannot run git ({e.strerror})"
    return info


# ---------------------------------------------------------------- the job

def _prune_logs(logdir: str) -> None:
    names = sorted(n for n in os.listdir(logdir) if n.endswith(".log"))       # by time: the name starts with it
    looks = [n for n in names if n.endswith("-status.log")]
    others = [n for n in names if not n.endswith("-status.log")]
    for name in looks[:-KEEP_STATUS_LOGS] + others[:-KEEP_LOGS]:
        try:
            os.unlink(os.path.join(logdir, name))
        except OSError as e:
            log.warning("could not delete the old log %s: %r", name, e)


class Job:
    def __init__(self, p: Project, action: str, request_id: str, publish, judge=None):
        """`judge(p)` says which commit a deploy may take, or why none (poll.judge). The listener
        passes it, because every login of the broker can send a command; `ha-deploy run` does not."""
        self.p, self.action, self.request_id = p, action, request_id
        self.publish, self.judge = publish, judge
        self.store = StateStore(p)
        self.tail: collections.deque[str] = collections.deque(maxlen=LOG_TAIL)
        self.started = utcnow()
        self.t0 = time.monotonic()
        self.status = "running"
        self.error: str | None = None
        self.extra: dict = {}
        self.echo = False              # also print each log line (attended commands such as adopt)
        self.adopt_sha: str | None = None
        self.result = None             # of a compose project's job: an upgrade.Result
        self._last_pub = 0.0
        self._pub_lock = threading.Lock()
        logdir = os.path.join(LOG_DIR, p.id)
        os.makedirs(logdir, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.logfile = os.path.join(logdir, f"{stamp}-{action}.log")
        self._log = open(self.logfile, "a", encoding="utf-8", buffering=1)
        _prune_logs(logdir)

    # -- logging / publishing
    def log(self, line: str) -> None:
        line = printable(line.rstrip())
        self._log.write(f"{dt.datetime.now().strftime('%H:%M:%S')} {line}\n")
        if self.echo:
            print(line, flush=True)
        self.tail.append(line[:300])
        if time.monotonic() - self._last_pub >= PUBLISH_INTERVAL:
            self.push()

    def push(self) -> None:
        with self._pub_lock:
            self._last_pub = time.monotonic()
            self.publish(self.p, self.state())

    def record(self) -> dict:
        """What is known about the job itself, whatever the project is."""
        return {
            "status": self.status, "action": self.action, "request_id": self.request_id,
            "started": self.started, "finished": None if self.status == "running" else utcnow(),
            "duration_s": round(time.monotonic() - self.t0, 1), "error": self.error,
            "log": list(self.tail), "logfile": self.logfile,
        }

    def state(self, record: dict | None = None) -> dict:
        record = record or self.record()
        if self.p.mode == "compose":
            from . import compose
            return {**compose.snapshot(self.p), "in_progress": self.status == "running", "job": compose.job_facts(record)}
        persisted = self.store.load()
        info = git_info(self.p)
        return {
            **record, "sha": info.get("sha"), "branch": info.get("branch"),
            "remote_sha": info.get("remote_sha"), "behind": info.get("behind"),
            "dirty": info.get("dirty"),
            "deployed_sha": persisted.get("deployed_sha"), "prev_sha": persisted.get("prev_sha"),
            "deployed_at": persisted.get("deployed_at"),
            "rejected": None, **self.extra,
        }

    # -- commands
    def run(self, argv: list[str], cwd: str | None = None, env: dict | None = None,
            timeout: int = CMD_TIMEOUT, lines: list[str] | None = None) -> list[str]:
        """Run argv, logging its output (stderr included); the output lines when it exits 0.

        The limit is kept by the clock, whether or not output arrives. The command runs in its
        own session, so on a timeout its whole process group is killed. A doas command runs as
        root and cannot be signalled from here: the step still fails on time, and the job goes on
        without waiting for it. Once the command exits, its output is read for EXIT_GRACE more
        seconds at most: anything it left running that still holds the pipe is killed where it
        can be, and never waited for.

        The lines go into `lines` when the caller passes a list, so that it has them after a failure."""
        self.log("$ " + " ".join(argv))
        proc = subprocess.Popen(argv, cwd=cwd, env=env or git_env(self.p), stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True)
        assert proc.stdout is not None
        deadline = time.monotonic() + timeout
        decoder = io.IncrementalNewlineDecoder(_utf8_decoder(), translate=True)
        lines = [] if lines is None else lines
        pending = ""

        def take(text: str, final: bool = False) -> None:
            nonlocal pending
            pending += text
            *done, pending = pending.split("\n")
            if final and pending:
                done.append(pending)
                pending = ""
            for line in done:
                self.log("  " + line)
                lines.append(line)

        sel = selectors.DefaultSelector()
        fd = proc.stdout.fileno()
        sel.register(fd, selectors.EVENT_READ)
        exited_at = None
        try:
            while True:
                now = time.monotonic()
                if now >= deadline:
                    take(decoder.decode(b"", final=True), final=True)
                    self._stop(proc, argv)
                    raise StepFailed(f"{argv[0]} timed out after {timeout}s")
                if exited_at is None and proc.poll() is not None:
                    exited_at = now
                if exited_at is not None and now - exited_at >= EXIT_GRACE:
                    take(decoder.decode(b"", final=True), final=True)
                    self.log(f"  {os.path.basename(argv[0])} exited, but something it started "
                             "still holds its output")
                    self._stop(proc, argv)
                    break
                limit = deadline if exited_at is None else min(deadline, exited_at + EXIT_GRACE)
                if not sel.select(min(limit - now, POLL_EVERY)):
                    continue
                chunk = os.read(fd, 65536)
                if not chunk:
                    take(decoder.decode(b"", final=True), final=True)
                    break
                take(decoder.decode(chunk))
            try:
                rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._stop(proc, argv)
                raise StepFailed(f"{argv[0]} timed out after {timeout}s") from None
        finally:
            sel.close()
            proc.stdout.close()
        if rc != 0:
            raise StepFailed(f"{os.path.basename(argv[0])} exited {rc}")
        return lines

    def _stop(self, proc: subprocess.Popen, argv: list[str]) -> None:
        """Kill proc's process group, waiting at most KILL_WAIT; never block on what is left."""
        name = os.path.basename(argv[0])
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass                                # the group is already gone
        except PermissionError:
            self.log(f"  could not stop {name} (pid {proc.pid}): not ours to signal; "
                     "leaving it running")
            return
        try:
            proc.wait(timeout=KILL_WAIT)
        except subprocess.TimeoutExpired:
            self.log(f"  could not stop {name} (pid {proc.pid}) within {KILL_WAIT:g}s; "
                     "leaving it running")

    def git(self, *args: str) -> None:
        self.run(["git", "-C", self.p.src, *args])

    # -- entry point
    def execute(self) -> dict:
        plock = FileLock(os.path.join(project_dir(self.p), "lock"))
        if not plock.acquire():
            self._log.close()
            raise Busy(f"{self.p.id} already has a job running")
        blk = None
        try:
            self.log(f"== {self.action} {self.p.id} (request {self.request_id})")
            self.push()
            if self.action != "status":
                blk = FileLock(os.path.join(STATE_DIR, "build.lock"))
                if not blk.acquire(wait=0):
                    self.log("waiting for another project's job to finish…")
                    self.push()
                    if not blk.acquire(wait=BUILD_LOCK_WAIT):
                        raise StepFailed("timed out waiting for the global job lock")
            getattr(self, f"do_{self.action}")()
            self.status = "succeeded"
            self.log(f"== {self.action} succeeded")
        except StepFailed as e:
            self.status, self.error = "failed", printable(str(e))
            self.log(f"== {self.action} FAILED: {e}")
        except Exception as e:  # noqa: BLE001 - never leave a job "running"
            self.status, self.error = "failed", f"internal error: {e!r}"
            self.log(f"== {self.action} FAILED (internal): {e!r}")
        finally:
            try:
                if blk:
                    blk.release()
                record = self.record()
                self.store.update(last=record)
                final = self.state(record)
                self.publish(self.p, final)
            finally:                    # the listener lives on, and would hold the lock for ever
                plock.release()
                self._log.close()
        return final

    # ------------------------------------------------------------ steps
    def fetch(self) -> None:
        self.git("fetch", "--prune", "origin", f"+refs/heads/{self.p.branch}:refs/remotes/origin/{self.p.branch}")

    def require_clean(self) -> None:
        if git(self.p, "status", "--porcelain", "--untracked-files=no"):
            raise StepFailed(f"{self.p.src} has local changes; refusing to touch it")

    def require_branch(self) -> None:
        cur = git(self.p, "rev-parse", "--abbrev-ref", "HEAD")
        if cur != self.p.branch:
            raise StepFailed(f"checkout is on {cur!r}, expected {self.p.branch!r}")

    def check_guard(self, old: str | None, new: str) -> None:
        if not old:
            raise StepFailed("no deployed baseline recorded; run `ha-deploy baseline "
                             f"{self.p.id}` once (see README)")
        if old == new:
            return
        changed = git(self.p, "diff", "--name-only", old, new).splitlines()

        def reader(rev):
            def read(path):
                r = subprocess.run(["git", "-C", self.p.src, "show", f"{rev}:{path}"],
                                   env=git_env(self.p), capture_output=True, text=True)
                return r.stdout if r.returncode == 0 else None
            return read
        reasons = guard.check(self.p.recipe, changed, reader(old), reader(new), self.p.guard)
        gaps: list[str] = []
        if self.p.recipe in ("copy", "node"):
            # Only files= is archived, so a shippable top-level entry the registry doesn't
            # list is left behind: new ones deploy a broken app, changed ones deploy silently
            # without the change. noship= opts an entry out. An entry that no longer exists
            # at `new` is skipped: it can't be listed (git archive fails on a missing path).
            tops = lambda rev: set(git(self.p, "ls-tree", "--name-only", rev).splitlines())  # noqa: E731
            old_tops, new_tops = tops(old), tops(new)
            added = new_tops - old_tops
            touched = {guard.top_level(c) for c in changed} & new_tops
            gaps += [f"{name}: new top-level entry not in files= for {self.p.id}"
                     for name in guard.unshipped(added, self.p.files, self.p.noship)]
            gaps += [f"{name}: changed but not in files= for {self.p.id}; add it to the registry"
                     for name in guard.unshipped(touched - added, self.p.files, self.p.noship)]
        if reasons or gaps:
            for r in reasons + gaps:
                self.log(f"  guard: {r}")
            if reasons:
                raise StepFailed(f"{old[:7]}..{new[:7]} changes installer/dependency files; "
                                 "run the repo's installer by hand once, from a clone that belongs to root "
                                 f"(not from {self.p.src}, which deploy can change), then `ha-deploy baseline "
                                 f"{self.p.id}` (first: {reasons[0]})")
            raise StepFailed(f"{old[:7]}..{new[:7]} touches files the registry doesn't ship "
                             f"(first: {gaps[0]}); fix files= in projects.conf, run "
                             "`rc-service ha-deploy reload`, then retry")

    def health(self) -> None:
        url = self.p.health
        if not url:
            self.log("no health URL registered; skipping check")
            return
        deadline, last = time.monotonic() + HEALTH_WAIT, "no answer"
        while time.monotonic() < deadline:
            code = probe(url)
            if code is not None and healthy(url, code):
                self.log(f"health {url} -> {code}")
                self.extra["health"] = code
                return
            last = str(code) if code is not None else "no answer"
            time.sleep(2)
        self.extra["health"] = last
        raise StepFailed(f"health check {url} failed ({last})")

    def services_status(self) -> dict:
        out = {}
        for s in self.p.services:
            # via doas: several apps' /etc/conf.d files are root:<app> 0640, so a plain
            # `rc-service <svc> status` as deploy fails with "Permission denied"
            r = subprocess.run([DOAS, "-n", RC_SERVICE, s, "status"], capture_output=True, text=True)
            out[s] = (r.stdout or r.stderr).strip().split(":")[-1].strip() or f"rc {r.returncode}"
        return out

    # ------------------------------------------------------------ actions
    def do_status(self) -> None:
        try:
            self.fetch()
        except StepFailed as e:
            self.log(f"fetch failed: {e}")   # status still reports local facts
        self.extra["services"] = self.services_status()
        for s, st in self.extra["services"].items():
            self.log(f"service {s}: {st}")
        if self.p.health:
            code = probe(self.p.health)
            self.extra["health"] = code if code is not None else "no answer"
            self.log(f"health {self.p.health} -> {self.extra['health']}")
        info = git_info(self.p)
        self.log(f"HEAD {str(info.get('sha'))[:7]} on {info.get('branch')}, "
                 f"{info.get('behind')} behind origin/{self.p.branch}, dirty={info.get('dirty')}")

    def do_pull(self) -> None:
        self.require_branch()
        self.require_clean()
        self.fetch()
        self.git("merge", "--ff-only", f"origin/{self.p.branch}")

    def do_build(self) -> None:
        if self.p.mode == "release":
            from . import release
            self.fetch()
            release.build_only(self, git(self.p, "rev-parse", f"origin/{self.p.branch}"))
            return
        self.require_clean()
        head = git(self.p, "rev-parse", "HEAD")
        self.check_guard(self.store.load().get("deployed_sha"), head)
        self.build_artifact(head)

    def do_restart(self) -> None:
        for s in self.p.services:
            self.run([DOAS, "-n", RC_SERVICE, s, "restart"])
        self.health()

    def do_deploy(self) -> None:
        if self.p.mode == "release":
            self._release_outcome(self._release_deploy(), "DEPLOYED")
            return
        self.do_pull()
        head = git(self.p, "rev-parse", "HEAD")
        persisted = self.store.load()
        self.check_guard(persisted.get("deployed_sha"), head)
        self.build_artifact(head)
        self.promote()
        self.do_restart()
        old = persisted.get("deployed_sha")
        self.store.update(deployed_sha=head, deployed_at=utcnow(),
                          prev_sha=old if old != head else persisted.get("prev_sha"),
                          rolled_back_from=None)

    def do_upgrade(self) -> None:
        """Compose mode only: `ha-deploy run`, or the Install button of the update entity."""
        from . import holds, upgrade
        if self.judge and (hold := holds.get(self.p)):
            self._refuse(f"the project is held ({hold['reason']})")
        self.result = upgrade.upgrade(self)
        self._compose_outcome("deployed", "current")

    def _compose_outcome(self, *wanted: str) -> None:
        if self.result.outcome not in wanted:
            raise StepFailed(f"{self.action} ended {self.result.outcome.replace('_', ' ')}: {self.result.reason}")

    def do_rollback(self) -> None:
        if self.p.mode == "compose":
            from . import upgrade
            self.result = upgrade.rollback(self)
            self._compose_outcome("rolled_back")
            return
        if self.p.mode == "release":
            from . import release
            if self.judge:
                st = status.read(self.p)
                if st["previous"] in st["bad"]:
                    self._refuse(f"the previous release {st['previous'][:7]} is marked bad")
            self._release_outcome(release.manual_rollback(self), "ROLLED_BACK")
            return
        persisted = self.store.load()
        target, current = persisted.get("prev_sha"), persisted.get("deployed_sha")
        if not target:
            raise StepFailed("no previous deploy recorded to roll back to")
        self.require_branch()
        self.require_clean()
        self.check_guard(current, target)
        self.log(f"rolling back {str(current)[:7]} -> {target[:7]}")
        self.git("reset", "--hard", target)
        self.build_artifact(target)
        self.promote()
        self.do_restart()
        self.store.update(deployed_sha=target, deployed_at=utcnow(), prev_sha=None,
                          rolled_back_from=current)

    def do_adopt(self) -> None:
        """Release mode only; reached from `ha-deploy adopt`, never from Home Assistant."""
        from . import release
        release.adopt(self, self.adopt_sha)

    # ------------------------------------------------------------ release mode
    def _release_deploy(self):
        """Deploy the head of origin/<branch> (`run <id> deploy`), or what `judge` allows (the button)."""
        from . import release
        if self.judge:
            sha, why = self.judge(self.p)
            if sha is None:
                self._refuse(why)
            return release.deploy(self, sha)
        self.fetch()
        head = git(self.p, "rev-parse", f"origin/{self.p.branch}")
        return release.deploy(self, head)

    def _refuse(self, why: str) -> None:
        raise StepFailed(f"refused: {why}; only `ha-deploy run {self.p.id} {self.action}` on the host overrides this")

    def _release_outcome(self, outcome, wanted: str) -> None:
        self.extra["outcome"] = outcome.value
        if outcome.name != wanted:
            raise StepFailed(f"{self.action} ended {outcome.value.replace('_', ' ')}; "
                             f"see {self.logfile}")

    # ------------------------------------------------------------ build + promote
    def build_artifact(self, sha: str) -> None:
        """Everything the repository brings (npm's install scripts, a build backend, its tests) runs as
        the project's build user, through the root verb `build`. What is left for deploy is git."""
        out = artifact_dir(self.p)
        shutil.rmtree(out, ignore_errors=True)
        os.makedirs(out, mode=0o750)
        recipe = self.p.recipe
        if self.p.runs_code:
            source = os.path.join(out, "source.tar")
            self.run(["git", "-C", self.p.src, "archive", "--format=tar", "-o", source, sha])
            try:
                self.run([DOAS, "-n", ROOT_HELPER, "build", self.p.id], timeout=RECIPE_BUILD_TIMEOUT)
            finally:
                os.unlink(source)
        built = os.path.join(out, "built.tar")
        if recipe in ("copy", "node"):
            tar = os.path.join(out, "artifact.tar")
            self.run(["git", "-C", self.p.src, "archive", "--format=tar", "-o", tar, sha,
                      "--", *self.p.files])
            if recipe == "node" and "node_modules" not in self.p.files:
                with tarfile.open(built, "r:") as b, tarfile.open(tar, "a") as t:
                    for m in b:
                        if m.name != "node_modules" and not m.name.startswith("node_modules/"):
                            raise StepFailed("the build gave back something other than node_modules")
                        t.addfile(_reset_owner(m), b.extractfile(m) if m.isreg() else None)
                os.unlink(built)
                self.log("added node_modules to the artifact")
        elif recipe == "wheel":
            with tarfile.open(built, "r:") as b:
                wheels = [m for m in b if m.isreg() and m.name.endswith(".whl") and "/" not in m.name]
                if len(wheels) != 1:
                    raise StepFailed(f"expected one wheel, got {[m.name for m in wheels]}")
                with open(os.path.join(out, wheels[0].name), "xb") as f:
                    shutil.copyfileobj(b.extractfile(wheels[0]), f)
            os.unlink(built)
        manifest = {"id": self.p.id, "recipe": recipe, "sha": sha, "built": utcnow()}
        with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as f:
            json.dump(manifest, f)
        self.log(f"built {recipe} artifact for {sha[:7]}")

    def promote(self) -> None:
        self.run([DOAS, "-n", ROOT_HELPER, "promote", self.p.id])


def _utf8_decoder():
    return codecs.getincrementaldecoder("utf-8")(errors="replace")


def _reset_owner(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    return ti


def probe(url: str, timeout: float = 5) -> int | None:
    try:
        return verify.get(url, timeout)[0]
    except Exception:  # noqa: BLE001 - a misbehaving app must not stop the job
        return None


def healthy(url: str, code: int) -> bool:
    """Health rule for the post-deploy health check: /healthz must return 200;
    any other URL counts as up on 200/401/403 (a login wall still means running)."""
    if url.rstrip("/").endswith("/healthz"):
        return code == 200
    return code in (200, 401, 403)


def snapshot(p: Project) -> dict:
    """State to publish at listener start-up, before any job has run."""
    if p.mode == "compose":
        from . import compose
        return compose.snapshot(p)
    persisted = StateStore(p).load()
    last = persisted.get("last") or {}
    info = git_info(p)
    return {
        "status": last.get("status", "idle") if last.get("status") != "running" else "failed",
        "action": last.get("action"), "request_id": last.get("request_id"),
        "sha": info.get("sha"), "branch": info.get("branch"),
        "remote_sha": info.get("remote_sha"), "behind": info.get("behind"), "dirty": info.get("dirty"),
        "deployed_sha": persisted.get("deployed_sha"), "prev_sha": persisted.get("prev_sha"),
        "deployed_at": persisted.get("deployed_at"),
        "started": last.get("started"), "finished": last.get("finished") or persisted.get("deployed_at"),
        "duration_s": last.get("duration_s"), "error": last.get("error") or info.get("error"),
        "rejected": None, "log": last.get("log", []), "logfile": last.get("logfile"),
    }
