"""One-shot MQTT from the poll and the CLI: events, and the retained state they leave behind.

`ha-deploy poll` runs from cron, so it has no long-lived connection. After a run it calls
`publish`, which connects once, sends what there is to send, and disconnects:

    event topic        <base>/<id>/event         (or <base>/deployer/event when no project is meant)
                       QoS 1, never retained: an event is a moment, not a state
    retained state     <base>/<id>/state         the same topic the listener publishes, rebuilt from
                       the state file so the Home Assistant sensors never lag behind a poll deploy
    discovery          the listener's payload, again whenever the state of a compose project is: the
                       Install button in it names the update that waits (compose.offer)
    retained hold      <base>/<id>/hold/state    ON or OFF, for release-mode and compose projects: what the Home
                       Assistant hold switch shows. Republished with the state, and by
                       `ha-deploy hold` and `release` through publish_state

Kinds that reach a phone are `rolled_back`, `rollback_failed`, `failed_before_switch`, `stale_hold`,
`stuck`, and `image_available` (a compose project's tag points at a newer image). The first three are also
what an upgrade of a compose project ends in, whoever started it. A successful deploy
stays silent, and `held` is told once through the hold switch.

De-duplication belongs to the poll, not here: `poll.run_once` only returns a `stuck` or
`stale_hold` event once per 24 hours per project and reason (STATE_DIR/poll.json), and an
`image_available` event once per image and digest (the project's state.json). This module
publishes every event it is given, so there is exactly one record that can say "already sent".

The broker being away must never fail a poll or a deploy, and must not lose an event either. Every
failure here is caught and logged. An event that could not be delivered (no connection, or the
publish was not acknowledged) is appended, as its finished topic and payload, to
STATE_DIR/outbox.json. Every `publish` call, including the one at the end of an idle poll run, sends
the outbox first, oldest first, and removes an entry only once it was acknowledged. An entry keeps
its original `at`, so a late notification says when it happened. The outbox holds at most 50
entries (the oldest are dropped) and nothing older than 7 days; each drop is logged. While it is not
empty, and with `heartbeat=True`, the heartbeat carries `mqtt` in its problems so Workbench shows it.
An idle run with an empty outbox never connects. Retained state is not queued: it is rebuilt from the
state file the next time anything republishes it.

A payload carries only the keys in PAYLOAD_KEYS (and IMAGE_KEYS for `image_available`), each checked:
no config value, no token, and no health response body can reach the broker through an event, because the
free-text `detail` the poll keeps for its own log is not one of them.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import threading
import time

from . import REGISTRY, discovery, holds, imageref, jobs, mqttclient, selfupdate, status
from .poll import Event
from .registry import HOLD_MODES, Project

log = logging.getLogger("hadeploy.notify")

KINDS = ("rolled_back", "rollback_failed", "failed_before_switch", "stale_hold", "stuck", "image_available")
HIGH_PRIORITY = ("rollback_failed",)
PAYLOAD_KEYS = ("kind", "project", "name", "sha7", "previous7", "step", "reason", "log", "priority", "at")
IMAGE_KEYS = ("image", "installed", "available")        # only in an image_available payload
CONNECT_WAIT = 5.0          # seconds to wait for the broker to accept the connection
SEND_BUDGET = 15.0          # seconds for all the publishes of one call
OUTBOX_MAX = 50             # undelivered events kept; the oldest are dropped past this
OUTBOX_MAX_AGE = 7 * 86400  # seconds an undelivered event is kept
TIME_FMT = "%Y-%m-%dT%H:%M:%SZ"
LOCK_WAIT = 30.0            # seconds to wait for another publisher using the outbox


def base_topic(env: dict) -> str:
    return (env.get("BASE_TOPIC") or "homelab/deploy").rstrip("/")


# ---------------------------------------------------------------- what an event says

def _sha7(v) -> str | None:
    return v[:7] if isinstance(v, str) and status.SHA_RE.match(v) else None


def _text(v, limit: int = 200) -> str | None:
    if v is None:
        return None
    return " ".join(str(v).split())[:limit] or None


def _keys(kind: str) -> tuple[str, ...]:
    return PAYLOAD_KEYS + IMAGE_KEYS if kind == "image_available" else PAYLOAD_KEYS


def payload(e: Event, name: str | None = None, at: str | None = None) -> dict:
    """The MQTT payload of a published event. Raises ValueError for a kind that is not published.

    `name` is the project's display name (the id when not given). `reason` is the stuck reason for
    `stuck`, the hold's own one-line reason for `stale_hold`, and what failed for an upgrade of a compose
    project; it is None for the rest.
    `image_available` also has the image reference and the two short digests."""
    if e.kind not in KINDS:
        raise ValueError(f"event kind {e.kind!r} is not published")
    f = e.fields
    step = f.get("step")
    log_path = f.get("log")
    out = {
        "kind": e.kind,
        "project": e.project,
        "name": _text(name or e.project or "ha-deploy", 100),
        "sha7": _sha7(f.get("sha")),
        "previous7": _sha7(f.get("previous")),
        "step": step if isinstance(step, str) and status.STEP_RE.match(step) else None,
        "reason": _text(f.get("reason")),
        "log": log_path if status._line(log_path, 4096) and log_path.startswith("/") else None,
        "priority": "high" if e.kind in HIGH_PRIORITY else "normal",
        "at": at or status.utcnow(),
    }
    if e.kind == "image_available":
        out.update({k: _text(f.get(k), imageref.MAX_REF) for k in IMAGE_KEYS})
    return out


def topic(base: str, e: Event) -> str:
    return f"{base}/{e.project or 'deployer'}/event"


# ---------------------------------------------------------------- retained state

def merge_state(p: Project, state: dict) -> dict:
    """`state` (what the listener's jobs publish) plus, for a release-mode project, every field of
    its state file, so one retained topic feeds both the old sensors and the `result` sensor.
    The state file's `log` (a path) is published as `deploy_log`: the job's `log` is a list of lines."""
    if p.mode != "release":
        return state
    out = dict(state)
    for k, v in status.read(p).items():
        out["deploy_log" if k == "log" else k] = v
    return out


def published_state(env: dict, p: Project, state: dict) -> dict:
    """`state` as it goes to the broker. Every login of the broker can read it, and it stays there until
    the next one, so the last lines a job printed are left out unless PUBLISH_LOG=1 in the env file:
    a build, a test, or a migration may print anything. They are in the job log on the host."""
    out = merge_state(p, state)
    return out if env.get("PUBLISH_LOG") == "1" or "log" not in out else {**out, "log": []}


def state_payload(env: dict, p: Project) -> str:
    return json.dumps(published_state(env, p, jobs.snapshot(p)), separators=(",", ":"))


def hold_payload(p: Project) -> str:
    """ON when the project is held (a hold file that cannot be read counts: it still holds)."""
    return "ON" if holds.get(p) is not None else "OFF"


def retained_messages(env: dict, p: Project) -> list[tuple[str, str, bool]]:
    """What the retained topics of `p` should say now: its state and, unless in recipe mode, its hold."""
    base = base_topic(env)
    out = [(discovery.state_topic(base, p.id), state_payload(env, p), True)]
    if p.mode in HOLD_MODES:
        out.append((discovery.hold_state_topic(base, p.id), hold_payload(p), True))
    return out


def discovery_message(env: dict, projects: dict[str, Project]) -> tuple[str, str, bool]:
    """The listener's discovery payload as it should be now. What the listener remembers of its own (the
    components to remove, STATE_DIR/discovery.json) is only read."""
    device_id, device_name = discovery.identity(env)
    try:
        with open(os.path.join(jobs.STATE_DIR, "discovery.json"), encoding="utf-8") as f:
            previous = json.load(f)
    except (OSError, ValueError):
        previous = {}
    body = discovery.device_payload(projects, base_topic(env), previous, device_id=device_id, device_name=device_name)
    return (discovery.config_topic(env.get("DISCOVERY_PREFIX", "homeassistant"), device_id),
            json.dumps(body, separators=(",", ":")), True)


def self_state_message(base: str) -> tuple[str, str, bool]:
    """The retained state of the update entity for ha-deploy itself (hadeploy/selfupdate.py)."""
    return discovery.self_state_topic(base), json.dumps(selfupdate.state(), separators=(",", ":")), True


def _facts(p: Project) -> dict:
    """The state file of `p` without the time of the last look at a compose project, which is not published:
    a run that found nothing new must not count as a change."""
    st = status.read(p)
    if st.get("compose"):
        st["compose"].pop("checked_at")
    return st


def states(projects) -> dict[str, dict]:
    """The state file of every release-mode and compose project, to compare with `changed_since` after a run."""
    return {p.id: _facts(p) for p in projects.values() if p.mode in HOLD_MODES}


def changed_since(before: dict[str, dict], projects) -> list[str]:
    """Ids of the projects whose state file is not what `before` recorded."""
    return [pid for pid, old in before.items() if pid in projects and _facts(projects[pid]) != old]


# ---------------------------------------------------------------- the broker

def _paho_client(env: dict):
    """A connected paho client (loop running). Raises when the broker cannot be used."""
    host, user = env.get("MQTT_HOST"), env.get("MQTT_USER")
    if not host or not user:
        raise RuntimeError("MQTT_HOST and MQTT_USER are not set in the env file")
    c = mqttclient.build_client(env, f"ha-deploy-notify-{os.getpid()}")
    done, result = threading.Event(), {}

    def on_connect(_c, _u, _f, reason, _p):
        result["reason"] = reason
        done.set()

    c.on_connect = on_connect
    c.connect(host, int(env.get("MQTT_PORT", "1883")), keepalive=30)
    c.loop_start()
    if not done.wait(CONNECT_WAIT) or result["reason"].is_failure:
        c.loop_stop()
        raise ConnectionError(f"the broker did not accept the connection ({result.get('reason', 'no answer')})")
    return c


def _send_each(env: dict, messages: list[tuple[str, str, bool]], client_factory=None) -> list[bool]:
    """Connect once, publish every message at QoS 1, disconnect. One flag per message: True when the
    broker acknowledged it. Every failure is logged, and a failure to connect fails them all."""
    if not messages:
        return []
    done = [False] * len(messages)
    client = None
    try:
        client = (client_factory or _paho_client)(env)
        deadline = time.monotonic() + SEND_BUDGET
        pending = [client.publish(t, body, qos=1, retain=retain) for t, body, retain in messages]
        for i, info in enumerate(pending):
            info.wait_for_publish(max(0.1, deadline - time.monotonic()))
            done[i] = bool(info.is_published())
        if not all(done):
            log.error("could not publish to the broker: %d of %d messages were not acknowledged in time",
                      done.count(False), len(done))
    except Exception as e:  # noqa: BLE001 - nothing about the broker may fail a poll or a deploy
        log.error("could not publish to the broker: %s: %s", type(e).__name__, e)
    finally:
        if client is not None:
            try:
                client.disconnect()
                client.loop_stop()
            except Exception:  # noqa: BLE001
                pass
    return done


def _send(env: dict, messages: list[tuple[str, str, bool]], client_factory=None) -> bool:
    return all(_send_each(env, messages, client_factory)) if messages else True


# ---------------------------------------------------------------- the outbox

def _outbox_path() -> str:
    return os.path.join(jobs.STATE_DIR, "outbox.json")


def _epoch(stamp) -> float | None:
    try:
        return dt.datetime.strptime(stamp, TIME_FMT).replace(tzinfo=dt.timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _entry_ok(entry) -> bool:
    """An outbox entry is exactly a topic and a payload with exactly the listed keys: anything else
    found in the file (it is only ever written here, but a file can be edited) is never sent."""
    if not isinstance(entry, dict) or set(entry) != {"topic", "payload"}:
        return False
    pl = entry["payload"]
    return (isinstance(entry["topic"], str) and entry["topic"].endswith("/event")
            and "\n" not in entry["topic"] and len(entry["topic"]) <= 300
            and isinstance(pl, dict) and pl.get("kind") in KINDS and set(pl) == set(_keys(pl["kind"]))
            and _epoch(pl["at"]) is not None)


def _label(entry: dict) -> str:
    pl = entry["payload"]
    return f"{pl['kind']} for {pl['project'] or 'the deployer'} at {pl['at']}"


def _load_outbox(t: float) -> list[dict]:
    """The queued entries, oldest first, without the damaged ones and the ones older than 7 days."""
    try:
        with open(_outbox_path(), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        log.error("the event outbox cannot be read, so it is discarded: %r", e)
        return []
    out = []
    for entry in data if isinstance(data, list) else []:
        if not _entry_ok(entry):
            log.warning("dropped a damaged entry from the event outbox")
        elif t - _epoch(entry["payload"]["at"]) > OUTBOX_MAX_AGE:
            log.warning("dropped an undelivered event older than 7 days: %s", _label(entry))
        else:
            out.append(entry)
    return out


def _save_outbox(entries: list[dict]) -> None:
    """Keep the newest OUTBOX_MAX entries and replace the file atomically (or remove it when empty)."""
    for dropped in entries[:-OUTBOX_MAX] if len(entries) > OUTBOX_MAX else []:
        log.warning("dropped the oldest undelivered event, the outbox holds at most %d: %s",
                    OUTBOX_MAX, _label(dropped))
    entries = entries[-OUTBOX_MAX:]
    path = _outbox_path()
    try:
        if not entries:
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
            return
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o640)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o640)
                json.dump(entries, f, indent=1)
                f.write("\n")
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise
    except OSError as e:
        log.error("could not write the event outbox, so undelivered events may be lost: %r", e)


def _record_problem() -> None:
    """Add `mqtt` to the heartbeat's problems (and make `ok` false)."""
    path = os.path.join(status.STATUS_DIR, "heartbeat.json")
    try:
        with open(path, encoding="utf-8") as f:
            old = json.load(f).get("problems", [])
    except (OSError, ValueError, AttributeError):
        old = []
    problems = {s for s in old if status._line(s, 100)}
    problems.add("mqtt")
    try:
        status.heartbeat(False, sorted(problems))
    except (OSError, ValueError) as e:
        log.error("could not record the mqtt problem in the heartbeat: %r", e)


def _registry() -> dict:
    from . import registry
    try:
        return registry.load(REGISTRY)
    except (OSError, registry.RegistryError):
        return {}


# ---------------------------------------------------------------- entry points

def publish_state(env: dict, projects, client_factory=None) -> bool:
    """Republish the retained state (and hold state) of `projects` now: what `ha-deploy hold` and
    `release` do so the Home Assistant switch follows. False (logged) when the broker was not
    reachable; never raises."""
    return _send(env, [m for p in projects for m in retained_messages(env, p)], client_factory)


def publish(env: dict, events, client_factory=None, *, projects=None, republish=(),
            heartbeat: bool = False, now=time.time, self_state: bool = False) -> int:
    """Send the outbox (oldest first), then publish the publishable `events`, then republish the
    retained state of each project they name and of each id in `republish`. An event that is not
    acknowledged is queued in the outbox for the next call. Returns how many events were delivered,
    queued ones included (0 when the broker could not be used; never raises). `projects` is the
    registry (loaded when not given). `self_state` also republishes the retained state of the update
    entity for ha-deploy itself. With nothing to send and an empty outbox it does not connect."""
    out = [e for e in events if e.kind in KINDS]
    ids = list(dict.fromkeys([e.project for e in out if e.project] + list(republish)))
    lock, held = None, False
    try:
        lock = jobs.FileLock(os.path.join(jobs.STATE_DIR, "outbox.lock"))
        held = lock.acquire(wait=LOCK_WAIT)
    except OSError as e:
        log.error("cannot lock the event outbox: %r", e)
    if not held:
        log.warning("another publisher holds the event outbox; going on without waiting")
    try:
        return _publish(env, out, ids, client_factory, projects, heartbeat, now, self_state)
    finally:
        if held and lock is not None:
            lock.release()


def _publish(env, out, ids, client_factory, projects, heartbeat, now, self_state=False) -> int:
    queued = _load_outbox(now())
    if not out and not ids and not queued and not self_state:
        _save_outbox([])                  # nothing to send; clears an outbox emptied by the age limit
        return 0
    projects = projects if projects is not None else _registry()
    base = base_topic(env)
    fresh: list[dict] = []
    for e in out:
        proj = projects.get(e.project) if e.project else None
        fresh.append({"topic": topic(base, e), "payload": payload(e, name=proj.name if proj else None)})
    messages: list[tuple[str, str, bool]] = [(en["topic"], json.dumps(en["payload"]), False)
                                             for en in queued + fresh]
    for pid in ids:
        if pid in projects:
            messages.extend(retained_messages(env, projects[pid]))
    if any(pid in projects and projects[pid].mode == "compose" for pid in ids):
        messages.append(discovery_message(env, projects))
    if self_state:
        messages.append(self_state_message(base))
    done = _send_each(env, messages, client_factory)
    n_events = len(queued) + len(fresh)
    delivered = done[:n_events]
    left = [en for en, ok in zip(queued + fresh, delivered) if not ok]
    _save_outbox(left)
    if (left or not all(done)) and heartbeat:
        _record_problem()
    return sum(delivered)
