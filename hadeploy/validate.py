"""Validation of incoming command messages on homelab/deploy/<project>/set."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from . import ACTIONS

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}\Z")
MAX_PAYLOAD = 1024
FUTURE_SKEW = 5.0


@dataclass(frozen=True)
class Command:
    project: str
    action: str
    request_id: str
    ts: float


@dataclass(frozen=True)
class HoldCommand:
    project: str
    on: bool                     # True = hold the project, False = release it


@dataclass(frozen=True)
class Rejection:
    reason: str
    project: str | None = None   # set when the project is known, so state can show it
    request_id: str | None = None


def parse_topic(topic: str, base: str) -> str | None:
    prefix = base.rstrip("/") + "/"
    if not topic.startswith(prefix) or not topic.endswith("/set"):
        return None
    middle = topic[len(prefix):-len("/set")]
    return middle if middle and "/" not in middle else None


def validate(topic: str, payload: bytes, retain: bool, projects, now: float,
             base: str = "homelab/deploy", max_age: float = 30.0) -> Command | Rejection:
    pid = parse_topic(topic, base)
    if pid is None:
        return Rejection(f"unexpected topic {topic!r}")
    known = pid if pid in projects else None
    if retain:
        return Rejection("retained message (commands must never be retained)", known)
    if known is None:
        return Rejection(f"unknown project {pid!r}")
    if projects[pid].mode == "compose":
        return Rejection(f"{pid!r} is a compose project, which is only reported on and takes no commands", known)
    if len(payload) > MAX_PAYLOAD:
        return Rejection(f"payload too large ({len(payload)} bytes)", known)
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return Rejection("malformed payload (not JSON)", known)
    if not isinstance(data, dict):
        return Rejection("malformed payload (not a JSON object)", known)
    rid = data.get("request_id")
    rid = rid if isinstance(rid, str) and REQUEST_ID_RE.match(rid) else None
    action = data.get("action")
    if action not in ACTIONS:
        return Rejection(f"unknown action {action!r}", known, rid)
    if rid is None:
        return Rejection("missing or invalid request_id", known)
    ts = data.get("ts")
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return Rejection("missing or invalid ts", known, rid)
    age = now - float(ts)
    if age > max_age:
        return Rejection(f"stale command ({age:.0f}s old, limit {max_age:.0f}s)", known, rid)
    if age < -FUTURE_SKEW:
        return Rejection(f"ts is {-age:.0f}s in the future (clock skew?)", known, rid)
    return Command(pid, action, rid, float(ts))


def parse_hold_topic(topic: str, base: str) -> str | None:
    prefix = base.rstrip("/") + "/"
    if not topic.startswith(prefix) or not topic.endswith("/hold/set"):
        return None
    middle = topic[len(prefix):-len("/hold/set")]
    return middle if middle and "/" not in middle else None


def is_hold_topic(topic: str, base: str) -> bool:
    """True for <base>/<id>/hold/set, the Home Assistant hold switch's command topic."""
    return parse_hold_topic(topic, base) is not None


def validate_hold(topic: str, payload: bytes, retain: bool, projects,
                  base: str = "homelab/deploy") -> HoldCommand | Rejection:
    """A hold switch command: exactly ON or OFF, for a known release-mode project, never retained.

    The topic carries no `ts`, so a replayed command cannot be told from a fresh one by age.
    The protection is what the command does: a retained message is refused (so a broker restart
    or a late subscribe cannot replay one), and ON and OFF are idempotent, so repeating a
    command changes nothing."""
    pid = parse_hold_topic(topic, base)
    if pid is None:
        return Rejection(f"unexpected topic {topic!r}")
    known = pid if pid in projects else None
    if retain:
        return Rejection("retained message (commands must never be retained)", known)
    if known is None:
        return Rejection(f"unknown project {pid!r}")
    if projects[pid].mode != "release":
        return Rejection(f"{pid!r} is not a release-mode project, so it has no hold", known)
    if len(payload) > MAX_PAYLOAD:
        return Rejection(f"payload too large ({len(payload)} bytes)", known)
    if payload == b"ON":
        return HoldCommand(pid, True)
    if payload == b"OFF":
        return HoldCommand(pid, False)
    return Rejection("hold payload must be exactly ON or OFF", known)
