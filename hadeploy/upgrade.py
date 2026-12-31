"""The upgrade and the rollback of a compose project, as jobs (`upgrade` and `rollback`).

An upgrade asks the root helper to pull the images of the project's services and to recreate those whose
image changed (`compose-upgrade`, hadeploy/rootcompose.py), waits until they are healthy, and closes it
(`compose-confirm`). When one of them does not get healthy, the images that ran before are put back by digest
(`compose-rollback`), and the same check decides whether that worked. Nobody has to reach the host for it.

Healthy means, of every recreated service:
    its container is `healthy`, when the image or the compose file has a health check
    otherwise it runs, and did not restart for SETTLE seconds
and then, when the registry line has health=, that URL answers as it does for any other project.

Results, in the state file's `result`:
    deployed              the new images run and are healthy
    current               nothing to do: no image changed
    failed_before_switch  the pull failed, or the root helper refused; nothing was recreated
    rolled_back           a new image was not healthy, and the previous ones run and are
    rollback_failed       neither; the project is then held until somebody looks (docs/runbook.md)
`failed_step` is pull, recreate, or verify.

A digest that failed is remembered in the project's private state.json, `image_bad` {image: [digests]}, and
`auto=yes` leaves it alone until the tag points at another one. It is written down before the upgrade
starts and taken back when it went well, so an upgrade that was cut off is not repeated in a loop either.

An upgrade that was cut off after it began to recreate containers (a reboot, a killed job) stays `open` in the
root helper's record. The next poll run finishes it: healthy as it is, or rolled back.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass

from . import ROOT_HELPER, compose, holds, imageref, jobs, status
from .jobs import DOAS, Job, StepFailed
from .registry import Project

log = logging.getLogger("hadeploy.upgrade")

VERB_TIMEOUT = 2400             # seconds; the root helper stops by itself before this (its own limits add up to less)
LOOK_EVERY = 5.0                # seconds between two looks at the containers
SETTLE = 30.0                   # seconds a container without a health check has to stay up
HEALTH_LIMIT = 300.0            # seconds for all the containers to get healthy
URL_LIMIT = 60.0                # and then for the health URL
MAX_RESTARTS = 3                # restarts of a new container that settle it: it does not work
ROLLBACK_TRIES = 3
RETRY_AFTER = 10.0
SAID = "ha-deploy-root: "

_clock, _sleep = time.monotonic, time.sleep         # tests replace them


@dataclass(frozen=True)
class Result:
    outcome: str                   # one of status.RESULTS
    step: str | None = None        # of a failure: pull, recreate, or verify
    reason: str | None = None      # of a failure: one line that may be published


# ---------------------------------------------------------------- the root helper

def _verb(job: Job, verb: str) -> list[dict]:
    """Run one root verb; the JSON lines it printed. A StepFailed says what the helper said."""
    said: list[str] = []
    try:
        lines = job.run([DOAS, "-n", ROOT_HELPER, verb, job.p.id], timeout=VERB_TIMEOUT, lines=said)
    except StepFailed as e:
        why = [ln for ln in said if ln.startswith(SAID)]
        raise StepFailed(compose._line(why[-1].removeprefix(SAID)) if why else str(e)) from None
    out = []
    for ln in lines:
        if ln.startswith("{"):
            try:
                out.append(json.loads(ln))
            except ValueError:
                continue
    return out


def _open(p: Project) -> str | None:
    """Whether the root helper has an upgrade or a rollback that is not finished. Raises ComposeError."""
    return (compose.inspect(p)["upgrade"] or {}).get("open")


# ---------------------------------------------------------------- health

class _Watch:
    """Judges one container over several looks."""

    def __init__(self, fresh: bool):
        self.first: int | None = 0 if fresh else None       # restarts before it was watched
        self.restarts, self.since, self.down = 0, None, 0
        self.progress: str | None = None        # what to say while it waits, when not `why`

    def look(self, c: dict | None, t: float) -> tuple[str, str]:
        """("ok" | "wait" | "failed", why). `why` of a "wait" is the reason for the failure it becomes when the
        time for it runs out."""
        self.progress = None
        state, health = (c["state"], c["health"]) if c else ("missing", None)
        restarts = c.get("restarts", 0) if c else 0
        if self.first is None:
            self.first = restarts
        if state != "running" or restarts != self.restarts:
            self.since = None
        self.restarts = restarts
        if restarts - self.first >= MAX_RESTARTS:
            return "failed", f"its container keeps restarting ({restarts} times)"
        if state == "restarting":
            return "wait", "its container is restarting"
        if state != "running":
            self.down += 1
            why = "it has no container" if state == "missing" else f"its container is {state}"
            return ("failed" if self.down >= 2 else "wait"), why
        self.down = 0
        if health == "unhealthy":
            return "failed", "its health check says unhealthy"
        if health == "healthy":
            return "ok", ""
        if health is not None:
            return "wait", f"its health check still says {health}"
        self.since = t if self.since is None else self.since
        if t - self.since >= SETTLE:
            return "ok", ""
        self.progress = f"up for {int(t - self.since)} s of {SETTLE:.0f} s"
        return "wait", f"it did not stay up for {SETTLE:.0f} s"


def _unhealthy(job: Job, names, fresh: bool = True) -> tuple[str | None, str] | None:
    """Wait for the services `names` and the health URL. None when all is well, else (the service, or None
    when it is not known which, and why)."""
    start, watches, said = _clock(), {n: _Watch(fresh) for n in names}, None
    while True:
        left: tuple[str | None, str] | None = None
        shown = ""
        try:
            found = {s.get("name"): s.get("container") for s in compose.inspect(job.p)["services"]}
        except compose.ComposeError as e:
            left, shown = (None, str(e)), str(e)
        else:
            for n, w in watches.items():
                verdict, why = w.look(found.get(n), _clock())
                if verdict == "failed":
                    return n, why
                if verdict == "wait" and left is None:
                    left, shown = (n, why), w.progress or why
        if left is None:
            break
        if _clock() - start >= HEALTH_LIMIT:
            return left[0], f"{left[1]} after {HEALTH_LIMIT:.0f} s"
        if left != said:
            job.log(f"waiting: {left[0] or job.p.id}: {shown}")
            said = left
        _sleep(LOOK_EVERY)
    if not (url := job.p.health):
        return None
    start = _clock()
    while True:
        code = jobs.probe(url)
        if code is not None and jobs.healthy(url, code):
            job.log(f"health {url} -> {code}")
            return None
        if _clock() - start >= URL_LIMIT:
            return None, f"the health URL answers {code if code is not None else 'nothing'}"
        _sleep(2)


# ---------------------------------------------------------------- bad digests

def bad_digests(p: Project) -> dict[str, list[str]]:
    bad = jobs.StateStore(p).load().get("image_bad")
    return {k: v for k, v in bad.items() if isinstance(v, list)} if isinstance(bad, dict) else {}


def _mark(p: Project, add: dict[str, set[str]], drop=()) -> None:
    store = jobs.StateStore(p)
    with store.locked():
        data = store.load()
        bad = data.get("image_bad") if isinstance(data.get("image_bad"), dict) else {}
        bad = {k: v for k, v in bad.items() if k not in drop}
        for image, digests in add.items():
            if digests:
                bad[image] = sorted(digests)
        data["image_bad"] = bad
        store.save(data)


def _behind(p: Project) -> dict[str, str]:
    """The digest that waits for each image, as the last look at the project found it."""
    section = status.read(p)["compose"] or {"services": []}
    return {s["image"]: s["available"] for s in section["services"] if s["state"] == "behind"}


# ---------------------------------------------------------------- the jobs

def upgrade(job: Job) -> Result:
    """Raises StepFailed when nothing could be found out, so that nothing can be said about the result."""
    p = job.p
    if status.read(p)["result"] == "rollback_failed":
        status.write(p, result=None)            # from here on, an upgrade that is cut off is the poll's to finish
    status.deploying(p, True)
    try:
        return _finish(job, _upgrade(job))
    finally:
        status.deploying(p, False)


def _upgrade(job: Job) -> Result:
    p = job.p
    try:
        doc = compose.inspect(p)
    except compose.ComposeError as e:
        return Result("failed_before_switch", "pull", str(e))
    if (doc["upgrade"] or {}).get("open"):
        return _resume(job, doc["upgrade"])
    waiting = _behind(p)
    _mark(p, {i: {d} for i, d in waiting.items()})
    try:
        said = _verb(job, "compose-upgrade")
        failure = None
    except StepFailed as e:
        said, failure = [], str(e)
    changed = {str(e["service"]) for e in said if e.get("result") == "recreated"}
    if failure is None and not changed:
        _mark(p, {}, drop=waiting)
        return Result("current")
    try:
        last = compose.inspect(p)["upgrade"] or {}
    except compose.ComposeError as e:
        raise StepFailed(f"cannot tell what the upgrade changed ({e}); the next poll run finishes it") from None
    if failure is not None and not last.get("open"):
        return Result("failed_before_switch", "pull", failure)
    if failure is not None:
        return _back(job, last, None, "recreate", failure)
    return _verify(job, last)


def _resume(job: Job, last: dict) -> Result:
    job.log(f"the last {last['open']} was not finished; looking at what runs")
    return _verify(job, last, fresh=False)


def _verify(job: Job, last: dict, fresh: bool = True) -> Result:
    if problem := _unhealthy(job, last["services"], fresh):
        if last.get("open") == "rollback" and status.read(job.p)["failed_step"]:
            job.log("the rollback is tried again")
        return _back(job, last, problem[0], "verify", problem[1])
    runs = _confirm(job)
    images = {e["image"] for e in last["services"].values()}
    if runs == "previous":                      # it was cut off after the rollback, or put right by hand
        _mark(job.p, {e["image"]: {e["new"]} for e in last["services"].values()})
        return Result("rolled_back", "verify", "the previous images run; the upgrade was not finished")
    _mark(job.p, {}, drop=images)
    return Result("deployed")


def _confirm(job: Job) -> str | None:
    """A project that is healthy but whose upgrade could not be closed stays open, and the next poll run
    tries again."""
    try:
        said = _verb(job, "compose-confirm")
    except StepFailed as e:
        job.log(f"the upgrade could not be closed ({e}); the next poll run tries again")
        return None
    return said[-1].get("runs") if said else None


def rollback(job: Job) -> Result:
    """The rollback action: back to the images before the last upgrade, whose digests are then marked bad."""
    p = job.p
    try:
        last = compose.inspect(p)["upgrade"]
    except compose.ComposeError as e:
        raise StepFailed(str(e)) from None
    if not last:
        raise StepFailed(f"no upgrade of {p.id} is recorded, so there is nothing to go back to")
    status.deploying(p, True)
    try:
        return _finish(job, _back(job, last, None, "manual", "rolled back by hand"))
    finally:
        status.deploying(p, False)


def _back(job: Job, last: dict, service: str | None, step: str, why: str) -> Result:
    p, services = job.p, last["services"]
    reason = compose._line(f"{service}: {why}" if service else why)
    job.log(f"== rolling back {p.id} ({reason})")
    waiting, bad = _behind(p), {}
    for n in ([service] if service in services else services):
        e = services[n]
        bad[e["image"]] = {d for d in (e["new"], waiting.get(e["image"]) if step != "manual" else None) if d}
    _mark(p, bad, drop={e["image"] for e in services.values()} | set(waiting))
    problem: tuple[str | None, str] | None = None
    for attempt in range(ROLLBACK_TRIES):
        if attempt:
            _sleep(RETRY_AFTER)
            try:
                if not _open(p):                # it went through after all, and a second one would go further back
                    problem = None
                    break
            except compose.ComposeError as e:
                problem = (None, str(e))
                continue
        try:
            _verb(job, "compose-rollback")
            problem = None
            break
        except StepFailed as e:
            problem = (None, str(e))
    if problem is None:
        problem = _unhealthy(job, services)
    if problem is None:
        job.log(f"== rolled back {p.id}; the image that failed is not installed again by itself")
        return Result("rolled_back", step, reason)
    then = compose._line(f"{problem[0]}: {problem[1]}" if problem[0] else problem[1])
    job.log(f"== ROLLBACK FAILED: {then}. Fix it by hand (docs/runbook.md, \"A compose rollback that failed\")")
    return Result("rollback_failed", step, compose._line(f"{reason}; and then: {then}"))


def _finish(job: Job, r: Result) -> Result:
    p, ok = job.p, r.outcome in ("deployed", "current")
    if r.outcome == "rollback_failed":
        holds.set(p, compose._line(f"a rollback failed ({r.reason}); fix it by hand, then run ha-deploy release"), "cli")
    status.write(p, result=r.outcome, failed_step=None if ok else r.step, log=job.logfile)
    job.log(f"== {p.id}: {r.outcome}" + (f" ({r.reason})" if r.reason else ""))
    _refresh(p)
    return r


def _refresh(p: Project) -> None:
    """The project as it is now, for the state file. The caller has the global lock, as the poll does."""
    from . import poll
    try:
        cache, before = poll.compose_cache()
        probe = compose.Probe()
        up = compose.Upstream(cache, time.time, probe.fetch)
        up.expire(images(status.read(p)["compose"]))
        section = compose.look(p, up, probe)
        status.write(p, compose={**section, "checked_at": status.utcnow()})
        poll.keep_compose_cache(cache, before)
    except Exception as e:  # noqa: BLE001 - the upgrade is over, and the next poll run looks again
        log.error("%s: cannot refresh the state: %r", p.id, e)


def images(section: dict | None) -> set[str]:
    """The keys under which the registries' answers about a project's images are kept."""
    return {r.key for s in (section or {}).get("services", []) if (r := imageref.parse(s["image"]))}
