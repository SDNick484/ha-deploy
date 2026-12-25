"""Release mode: deploy, rollback, and adopt, run as the deploy user.

Nothing here runs repo code or needs root. Each privileged step is one root verb (see
hadeploy/rootrel.py), reached as `doas -n ha-deploy-root <verb> <id>`; the commit and the
snapshot a verb works on travel in artifacts/<id>/request.json, which is written fresh before
every verb that reads it.

A deploy of <new> over the running <old>:

    fetch         git fetch, to know what is new
    build         root verb: get <new> from the pinned repo (never from here), and build it as
                  deploy-build-<id> into /opt/<name>/releases/<new>
    apply_system  root verb: user, packages, init scripts, cron, and directories from <new>
    snapshot      root verb: copy the data directories, while <old> is still serving
    activate      root verb: point /opt/<name>/current at <new>
    migrate       root verb: the manifest's migrate command, as the service user
    restart       rc-service <service> restart, for each service in <new>'s manifest
    verify        the health URL must report <new> within the manifest's health_timeout_s

A failure up to and including `snapshot` leaves <old> running: the result is
failed_before_switch, and if apply_system had started, <old>'s manifest is applied again. A
failure from `activate` on rolls back: `current` goes back to <old>, <old>'s manifest is applied
again, the snapshot is restored, the services restart, and health must report <old>. Either way
<new> is marked bad. A rollback that does not end with <old> healthy is rollback_failed, the one
case left broken; the caller (the poll) then sets a hold.
"""
from __future__ import annotations

import enum
import json
import os
import re

from . import RC_SERVICE, ROOT_HELPER, jobs, status, verify
from . import manifest as mf
from .jobs import DOAS, Job, StepFailed

STEPS = ("fetch", "build", "apply_system", "snapshot", "activate", "migrate", "restart", "verify")
SHA_RE = re.compile(r"^[0-9a-f]{40}\Z")
SNAP_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{7}\Z")
# The helper stops the fetch after 5 minutes a try and the build after 15, and says which it was.
BUILD_VERB_TIMEOUT = 2100
KEEP_SNAPSHOTS = 5          # the root helper keeps this many; the names are remembered here
ROOT = "/"                  # tests move it; the release tree is world-readable, so deploy reads it


class Outcome(enum.Enum):
    DEPLOYED = "deployed"
    ROLLED_BACK = "rolled_back"
    ROLLBACK_FAILED = "rollback_failed"
    FAILED_BEFORE_SWITCH = "failed_before_switch"


class _StepError(Exception):
    def __init__(self, step: str, msg: str):
        super().__init__(msg)
        self.step = step


# ---------------------------------------------------------------- helpers

def _host(path: str) -> str:
    return path if ROOT == "/" else ROOT.rstrip("/") + path


def _require(job: Job) -> None:
    if job.p.mode != "release":
        raise StepFailed(f"{job.p.id} is not a release-mode project (mode=release)")


def _check_sha(sha: str) -> None:
    if not isinstance(sha, str) or not SHA_RE.match(sha):
        raise StepFailed("a release is named by its full 40 character SHA")


def _step(job: Job, name: str, fn):
    """Run one step; any failure, expected or not, becomes a _StepError naming it."""
    job.log(f"-- {name}")
    try:
        return fn()
    except StepFailed as e:
        msg = str(e)
    except Exception as e:  # noqa: BLE001 - a crash after the switch must still roll back
        msg = f"internal error: {e!r}"
    job.log(f"-- {name} FAILED: {msg}")
    raise _StepError(name, msg)


def _request(job: Job, sha: str, snapshot: str | None = None) -> None:
    """Write artifacts/<id>/request.json for the next root verb (replaced, never edited)."""
    d = jobs.artifact_dir(job.p)
    os.makedirs(d, mode=0o750, exist_ok=True)
    req = {"id": job.p.id, "sha": sha}
    if snapshot:
        req["snapshot"] = snapshot
    tmp = os.path.join(d, "request.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(req, f)
    os.replace(tmp, os.path.join(d, "request.json"))


def _verb(job: Job, verb: str, sha: str, snapshot: str | None = None) -> list[str]:
    _request(job, sha, snapshot)
    kw = {"timeout": BUILD_VERB_TIMEOUT} if verb == "build" else {}
    return job.run([DOAS, "-n", ROOT_HELPER, verb, job.p.id], **kw)


def _manifest(job: Job, sha: str) -> mf.Manifest:
    """The manifest a release was built with, from its world-readable release directory."""
    path = _host(f"{job.p.dest}/releases/{sha}/.ha-deploy/app.toml")
    try:
        with open(path, "rb") as f:
            text = f.read(mf.MAX_BYTES + 1)
        return mf.parse(text.decode("utf-8"))
    except (OSError, UnicodeDecodeError, mf.ManifestError) as e:
        raise StepFailed(f"cannot read the manifest of release {sha[:7]}: {e}") from None


def _apply_system(job: Job, sha: str) -> list[str]:
    changed: list[str] = []
    for line in reversed(_verb(job, "apply-system", sha)):
        if line.startswith("{"):
            try:
                reported = json.loads(line).get("changed", [])
            except (ValueError, AttributeError):
                continue
            if isinstance(reported, list):
                changed = sorted({c for c in reported if c in status.SYSTEM_PARTS})
            break
    return changed


def _snapshot(job: Job, sha: str, keep: str | None = None) -> str:
    """Snapshot the running release's data. Old snapshots are pruned, but never `keep`."""
    lines = _verb(job, "snapshot", sha, keep)
    names = [ln.strip() for ln in lines if SNAP_RE.match(ln.strip())]
    if not names:
        raise StepFailed("snapshot printed no snapshot name")
    name = names[-1]
    known = [n for n in job.store.load().get("snapshots", []) if SNAP_RE.match(str(n))]
    job.store.update(snapshots=(known + [name])[-KEEP_SNAPSHOTS:])
    return name


def _restart(job: Job, m: mf.Manifest | None) -> None:
    for s in (m.services if m else job.p.services):
        job.run([DOAS, "-n", RC_SERVICE, s, "restart"])


def _verify(job: Job, sha: str, m: mf.Manifest | None) -> None:
    timeout = m.health_timeout_s if m else mf.HEALTH_TIMEOUT_DEFAULT
    v = verify.wait(job.p.health, sha, timeout)
    job.log(f"health {v.name}: {v.detail}")
    if v.name != "CURRENT":
        raise StepFailed(f"health is {v.name} after {timeout} s, expected {sha[:7]}")


def _reapply(job: Job, sha: str | None) -> None:
    """After a failed apply_system or snapshot: put the running release's system side back."""
    if not sha:
        return
    job.log(f"-- applying the system side of {sha[:7]} again")
    try:
        _verb(job, "apply-system", sha)
    except Exception as e:  # noqa: BLE001 - best effort; the failure is already reported
        job.log(f"-- could not apply the system side of {sha[:7]} again: {e}")


def _check_current(job: Job, running: str) -> None:
    """Refuse when <dest>/current does not point at the release the state file says is running
    (a deploy killed between activate and its rollback): `activate` keeps only two releases, so
    deploying on top of that could remove the one to go back to."""
    link = _host(f"{job.p.dest}/current")
    try:
        target = os.readlink(link)
    except OSError:
        target = None
    if target != f"releases/{running}":
        raise StepFailed(f"{job.p.dest}/current points at {target or 'nothing'}, but the state file "
                         f"says {running[:7]} is running; check the app by hand, then run "
                         f"`ha-deploy reset {job.p.id}` and `ha-deploy adopt {job.p.id}`")


def _commits(job: Job, old: str, new: str) -> int:
    try:
        return int(jobs.git(job.p, "rev-list", "--count", f"{old}..{new}"))
    except Exception:  # noqa: BLE001 - a count for the timeline, never worth failing for
        return 0


def _mark_bad(st: dict, sha: str) -> list[str]:
    return [s for s in st["bad"] if s != sha] + [sha]


# ---------------------------------------------------------------- deploy

def deploy(job: Job, sha: str) -> Outcome:
    """Deploy `sha` over the running release; see the module docstring for the steps."""
    _require(job)
    _check_sha(sha)
    p = job.p
    st = status.read(p)
    old = st["running"]
    if old is None:
        raise StepFailed(f"{p.id} has no known running release; run `ha-deploy adopt {p.id}` first")
    if sha == old:
        job.log(f"{p.id} is already running {sha[:7]}; nothing to deploy")
        return Outcome.DEPLOYED
    _check_current(job, old)
    job.log(f"== deploy {p.id} {sha[:7]} over {old[:7]}")
    status.deploying(p, True)
    try:
        status.write(p, target=sha)
        return _deploy(job, sha, old, st)
    finally:
        status.deploying(p, False)


def _deploy(job: Job, sha: str, old: str, st: dict) -> Outcome:
    p = job.p
    try:
        _step(job, "fetch", job.fetch)
        m = _step(job, "build", lambda: (_verb(job, "build", sha), _manifest(job, sha))[1])
        changed = _step(job, "apply_system", lambda: _apply_system(job, sha))
        snap = _step(job, "snapshot", lambda: _snapshot(job, sha))
    except _StepError as e:
        if e.step in ("apply_system", "snapshot"):
            _reapply(job, old)
        status.write(p, running=old, result="failed_before_switch", failed_sha=sha,
                     failed_step=e.step, bad=_mark_bad(st, sha), target=None, system_changed=[],
                     commits=0, log=job.logfile)
        job.log(f"== {sha[:7]} failed at {e.step} before the switch; {old[:7]} is still running")
        return Outcome.FAILED_BEFORE_SWITCH

    try:
        _step(job, "activate", lambda: _verb(job, "activate", sha))
        _step(job, "migrate", lambda: _verb(job, "migrate", sha))
        _step(job, "restart", lambda: _restart(job, m))
        _step(job, "verify", lambda: _verify(job, sha, m))
    except _StepError as e:
        return _rollback(job, old, snap, sha, e.step, st)

    status.write(p, running=sha, previous=old, result="deployed", failed_sha=None, failed_step=None,
                 target=None, system_changed=changed, commits=_commits(job, old, sha),
                 log=job.logfile)
    job.store.update(deployed_sha=sha, deployed_at=jobs.utcnow(), prev_sha=old, rolled_back_from=None)
    job.log(f"== deployed {p.id} {sha[:7]}" + (f" (system: {', '.join(changed)})" if changed else ""))
    return Outcome.DEPLOYED


# ---------------------------------------------------------------- rollback

def rollback(job: Job, to_sha: str, snapshot: str | None, failed_sha: str, failed_step: str) -> Outcome:
    """Put release `to_sha` back with the data in `snapshot`, after `failed_sha` failed at
    `failed_step`. `to_sha` must still have its release directory."""
    _require(job)
    _check_sha(to_sha)
    _check_sha(failed_sha)
    status.deploying(job.p, True)
    try:
        return _rollback(job, to_sha, snapshot, failed_sha, failed_step, status.read(job.p))
    finally:
        status.deploying(job.p, False)


def _rollback(job: Job, to: str, snap: str | None, failed_sha: str, failed_step: str,
              st: dict) -> Outcome:
    p = job.p
    job.log(f"== rolling back {p.id} to {to[:7]} ({failed_sha[:7]} failed at {failed_step})"
            + (f" with snapshot {snap}" if snap else " without restoring data"))
    m = None
    try:
        m = _manifest(job, to)
    except StepFailed as e:
        job.log(f"-- {e}; restarting the registered services instead")
    try:
        _step(job, "activate", lambda: _verb(job, "activate", to, snap))
        _step(job, "apply_system", lambda: _verb(job, "apply-system", to, snap))
        if snap:
            _step(job, "restore", lambda: _verb(job, "restore", to, snap))
        _step(job, "restart", lambda: _restart(job, m))
        _step(job, "verify", lambda: _verify(job, to, m))
    except _StepError as e:
        status.write(p, running=None, previous=to, result="rollback_failed", failed_sha=failed_sha,
                     failed_step=failed_step, bad=_mark_bad(st, failed_sha), target=None,
                     system_changed=[], commits=0, log=job.logfile)
        job.store.update(rolled_back_from=failed_sha)
        job.log(f"== ROLLBACK FAILED at {e.step}: {p.id} is not running {to[:7]}. Fix it by hand: "
                f"{p.dest}/current, the snapshot {snap or '(none)'} in "
                f"/var/backups/ha-deploy/{p.id}/, then `ha-deploy adopt {p.id}` "
                f"(docs/runbook.md)")
        return Outcome.ROLLBACK_FAILED

    previous = st["previous"] if st["previous"] != to else None
    status.write(p, running=to, previous=previous, result="rolled_back", failed_sha=failed_sha,
                 failed_step=failed_step, bad=_mark_bad(st, failed_sha), target=None,
                 system_changed=[], commits=0, log=job.logfile)
    job.store.update(deployed_sha=to, deployed_at=jobs.utcnow(), prev_sha=previous,
                     rolled_back_from=failed_sha)
    job.log(f"== rolled back {p.id} to {to[:7]}; {failed_sha[:7]} is marked bad")
    return Outcome.ROLLED_BACK


def manual_rollback(job: Job) -> Outcome:
    """The rollback action (CLI or Home Assistant): back to `previous`, with the newest snapshot
    taken while `previous` was running, and mark the running release bad. The data that snapshot
    replaces is snapshotted first."""
    _require(job)
    p = job.p
    st = status.read(p)
    running, to = st["running"], st["previous"]
    if running is None:
        raise StepFailed(f"{p.id} has no known running release; fix it by hand, then "
                         f"`ha-deploy adopt {p.id}` (see docs/runbook.md)")
    if to is None:
        raise StepFailed(f"{p.id} has no previous release recorded to roll back to")
    _check_current(job, running)
    snaps = [n for n in job.store.load().get("snapshots", [])
             if isinstance(n, str) and SNAP_RE.match(n) and n.endswith(f"-{to[:7]}")]
    if not snaps:
        raise StepFailed(f"no snapshot of {p.id} was taken while {to[:7]} was running, so its data "
                         "cannot be put back; deploy a fix instead")
    status.deploying(p, True)
    try:
        try:
            _step(job, "fetch", job.fetch)
            _step(job, "build", lambda: _verb(job, "build", to))   # prints `exists` when still kept
        except _StepError as e:
            raise StepFailed(f"cannot rebuild {to[:7]} to roll back to: {e}") from None
        try:
            kept = _step(job, "snapshot", lambda: _snapshot(job, running, keep=snaps[-1]))
            job.log(f"the data written since that snapshot is kept in /var/backups/ha-deploy/{p.id}/{kept}")
        except _StepError as e:       # damaged data fails its snapshot, and is a reason to roll back
            job.log(f"-- the current data could not be saved ({e}); rolling back without it")
        return _rollback(job, to, snaps[-1], running, "manual", st)
    finally:
        status.deploying(p, False)


# ---------------------------------------------------------------- adopt

INITD = "/etc/init.d"


def _save_init_scripts(job: Job, m: mf.Manifest) -> list[str]:
    """Copy the init scripts apply-system is about to replace, so a failed adoption can put the
    old ones back by hand. Returns the saved paths."""
    saved = []
    d = os.path.join(jobs.project_dir(job.p), "adopt")
    for s in m.services:
        src = _host(os.path.join(INITD, s))
        if not os.path.isfile(src):
            continue
        os.makedirs(d, exist_ok=True)
        dst = os.path.join(d, f"{s}.initd")
        with open(src, "rb") as fin:
            data = fin.read(1024 * 1024)
        if not os.path.exists(dst):             # the first attempt holds the original
            with open(dst, "wb") as fout:
                fout.write(data)
        saved.append(dst)
    return saved


def adopt(job: Job, sha: str | None) -> Outcome:
    """Bring an app installed the old way into release mode. Attended: it builds release zero
    from the commit the app reports (or `sha`), applies the system side, snapshots, switches,
    restarts, and verifies, and on a failure stops and says how to recover instead of rolling
    back. The old install under /opt/<name> is left where it is."""
    _require(job)
    p = job.p
    st = status.read(p)
    if st["running"] is not None:
        raise StepFailed(f"{p.id} is already adopted (running {st['running'][:7]}); "
                         f"deploy with `ha-deploy run {p.id} deploy`")
    if sha is None:
        v = verify.read(p.health, "")
        if v.commit is None:
            raise StepFailed(f"{p.id} does not report a commit on {p.health} ({v.name}); pass "
                             f"--sha with the commit that is installed")
        job.log(f"{p.id} reports commit {v.commit}")
        sha = v.commit
    if not re.fullmatch(r"[0-9a-f]{7,40}", sha):
        raise StepFailed("--sha takes a commit as 7 to 40 lowercase hex characters")
    job.log(f"== adopt {p.id}: each step below is printed; on a failure nothing is undone")
    status.deploying(p, True)
    try:
        return _adopt(job, sha)
    finally:
        status.deploying(p, False)


def _adopt(job: Job, ref: str) -> Outcome:
    p = job.p
    sha, snap, saved, switched = ref, None, [], False

    def fetch():
        nonlocal sha
        job.fetch()
        sha = jobs.git(p, "rev-parse", "--verify", f"{ref}^{{commit}}")
        _check_sha(sha)
        job.log(f"release zero is {sha}")

    try:
        _step(job, "fetch", fetch)
        m = _step(job, "build", lambda: (_verb(job, "build", sha), _manifest(job, sha))[1])
        saved = _save_init_scripts(job, m)
        changed = _step(job, "apply_system", lambda: _apply_system(job, sha))
        snap = _step(job, "snapshot", lambda: _snapshot(job, sha))
        switched = True
        _step(job, "activate", lambda: _verb(job, "activate", sha))
        _step(job, "migrate", lambda: _verb(job, "migrate", sha))
        _step(job, "restart", lambda: _restart(job, m))
        _step(job, "verify", lambda: _verify(job, sha, m))
    except _StepError as e:
        how = [f"adoption of {p.id} stopped at {e.step}: {e}"]
        if saved and e.step != "build":
            how.append("the init scripts it replaced are saved as " + ", ".join(saved)
                       + "; as root, check them and copy each back to /etc/init.d/<service>")
        if switched:
            how.append(f"{p.dest}/current now points at releases/{sha}; the previous install is "
                       f"untouched in {p.dest} (everything outside releases/ and current)")
        if snap:
            how.append(f"the data as it was before is snapshot {snap} in /var/backups/ha-deploy/{p.id}/")
        if switched:
            how.append(f"restart {', '.join(p.services)} once the old init scripts are back")
        how.append(f"then fix the cause and run `ha-deploy adopt {p.id}` again")
        for line in how:
            job.log(f"   {line}")
        raise StepFailed("; ".join(how)) from None

    status.write(p, running=sha, previous=None, result="adopted", failed_sha=None, failed_step=None,
                 target=None, system_changed=changed, commits=0, log=job.logfile)
    job.store.update(deployed_sha=sha, deployed_at=jobs.utcnow(), prev_sha=None, rolled_back_from=None)
    job.log(f"== adopted {p.id} at {sha[:7]}; automatic deploys can start")
    return Outcome.DEPLOYED


def build_only(job: Job, sha: str) -> None:
    """The build action for a release-mode project: build `sha` into its release directory,
    without switching to it."""
    _require(job)
    _check_sha(sha)
    job.fetch()
    _verb(job, "build", sha)
