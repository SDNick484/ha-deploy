"""The per-repo deploy manifest: deploy/app.toml.

A release-mode repo describes the system side of its deployment here (service user, services and
their init scripts, apk packages, data directories, build and migrate commands, cron jobs). The
file is hostile input: `parse` accepts only the keys below, with exactly the types below, and
raises ManifestError for anything else. `check_pins` then compares a valid manifest with what the
root-owned registry allows for the project, so a repo can describe its needs but never widen them.

Keys (see docs/contract.md for one example of each):
  schema            required, must be 1
  service_user      required, the unprivileged user the services run as
  services          required, non-empty list of OpenRC service names
  init_scripts      required, table: service name -> init script path in the repo (one per service)
  data_dirs         required, list of absolute directories under /var/lib/ (may be empty)
  build             required, argv list run as the build user
  apk_packages      optional, list of Alpine packages (default none)
  snapshot_exclude  optional, paths under data_dirs left out of a snapshot (default none)
  migrate           optional, argv list run as the service user after a build (default none)
  cron              optional, array of tables {name, period, script} (default none)
  health_timeout_s  optional, 5..600 (default 60)
  ignore_paths      optional, repo paths whose changes alone do not need a deploy (default none)
"""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass

from .registry import RESERVED_USERS, SVC_RE, USER_RE, Project, reserved_user

MANIFEST_PATH = "deploy/app.toml"
MAX_BYTES = 64 * 1024

SCHEMA = 1
APK_RE = re.compile(r"^[a-z0-9][a-z0-9+._-]{0,63}\Z")
CRON_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}\Z")
CRON_PERIODS = ("15min", "hourly", "daily", "weekly", "monthly")
DATA_PREFIX = "/var/lib/"
HEALTH_TIMEOUT_DEFAULT = 60
HEALTH_TIMEOUT_RANGE = (5, 600)

KNOWN_KEYS = {"schema", "service_user", "services", "init_scripts", "apk_packages", "data_dirs",
              "snapshot_exclude", "build", "migrate", "cron", "health_timeout_s", "ignore_paths"}
REQUIRED_KEYS = ("schema", "service_user", "services", "init_scripts", "data_dirs", "build")
CRON_KEYS = {"name", "period", "script"}


class ManifestError(ValueError):
    pass


@dataclass(frozen=True)
class CronJob:
    name: str
    period: str          # 15min|hourly|daily|weekly|monthly
    script: str


@dataclass(frozen=True)
class Manifest:
    service_user: str
    services: tuple[str, ...]
    init_scripts: dict[str, str]          # service name -> path in the repo
    apk_packages: tuple[str, ...]
    data_dirs: tuple[str, ...]
    snapshot_exclude: tuple[str, ...]
    build: tuple[str, ...]                # argv
    migrate: tuple[str, ...]              # argv, may be empty
    cron: tuple[CronJob, ...]
    health_timeout_s: int                 # default 60, allowed 5..600
    ignore_paths: tuple[str, ...]


def _str_list(value, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ManifestError(f"{key} must be a list of strings")
    return tuple(value)


def _argv(value, key: str, *, allow_empty: bool) -> tuple[str, ...]:
    items = _str_list(value, key)
    if not items and not allow_empty:
        raise ManifestError(f"{key} must be a non-empty list (an argv)")
    if any(not i or "\0" in i for i in items):
        raise ManifestError(f"{key} items must be non-empty strings")
    return items


def _repo_path(value, key: str) -> str:
    """A path inside the repo: relative, normalised, no '..'. Returned unchanged."""
    if not isinstance(value, str) or not value:
        raise ManifestError(f"{key} must be a non-empty repo path")
    if value.startswith("/") or "\0" in value:
        raise ManifestError(f"{key} path {value!r} must be relative to the repo")
    if ".." in value.split("/") or value == "." or os.path.normpath(value) != value:
        raise ManifestError(f"{key} path {value!r} must be normalised and stay inside the repo")
    return value


def _abs_path(value: str, key: str) -> str:
    if not value.startswith("/"):
        raise ManifestError(f"{key} entry {value!r} must be an absolute path")
    if "\0" in value or ".." in value.split("/") or os.path.normpath(value) != value:
        raise ManifestError(f"{key} entry {value!r} must be a normalised path")
    return value


def _under(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip("/") + "/")


def _cron(value) -> tuple[CronJob, ...]:
    if not isinstance(value, list) or not all(isinstance(c, dict) for c in value):
        raise ManifestError("cron must be an array of tables")
    jobs, seen = [], set()
    for c in value:
        if extra := sorted(set(c) - CRON_KEYS):
            raise ManifestError(f"cron: unknown key {extra[0]!r}")
        name, period, script = c.get("name"), c.get("period"), c.get("script")
        if not isinstance(name, str) or not CRON_NAME_RE.match(name):
            raise ManifestError(f"cron name {name!r} must match {CRON_NAME_RE.pattern}")
        if period not in CRON_PERIODS:
            raise ManifestError(f"cron {name}: period must be one of {', '.join(CRON_PERIODS)}")
        if name in seen:
            raise ManifestError(f"cron: duplicate name {name!r}")
        seen.add(name)
        jobs.append(CronJob(name=name, period=period, script=_repo_path(script, f"cron {name} script")))
    return tuple(jobs)


def parse(text: str) -> Manifest:
    if len(text.encode("utf-8", "replace")) > MAX_BYTES:
        raise ManifestError(f"manifest is larger than {MAX_BYTES} bytes")
    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError) as e:
        raise ManifestError(f"not valid TOML: {e}") from None
    if extra := sorted(set(data) - KNOWN_KEYS):
        raise ManifestError(f"unknown key {extra[0]!r}")
    if missing := [k for k in REQUIRED_KEYS if k not in data]:
        raise ManifestError(f"missing required key {missing[0]!r}")

    if type(data["schema"]) is not int or data["schema"] != SCHEMA:
        raise ManifestError(f"schema must be {SCHEMA}")

    user = data["service_user"]
    if not isinstance(user, str) or not USER_RE.match(user) or reserved_user(user):
        raise ManifestError(f"service_user {user!r} must match {USER_RE.pattern} and not be "
                            f"{', '.join(RESERVED_USERS)}, or deploy-build-*")

    services = _str_list(data["services"], "services")
    if not services:
        raise ManifestError("services must list at least one service")
    for s in services:
        if not SVC_RE.match(s):
            raise ManifestError(f"bad service name {s!r}")
    if len(set(services)) != len(services):
        raise ManifestError("services lists a name twice")

    scripts = data["init_scripts"]
    if not isinstance(scripts, dict):
        raise ManifestError("init_scripts must be a table of service = path")
    if no_script := [s for s in services if s not in scripts]:
        raise ManifestError(f"init_scripts has no entry for service {no_script[0]!r}")
    if stray := sorted(set(scripts) - set(services)):
        raise ManifestError(f"init_scripts entry {stray[0]!r} is not in services")
    init_scripts = {s: _repo_path(scripts[s], f"init_scripts.{s}") for s in services}

    packages = _str_list(data.get("apk_packages", []), "apk_packages")
    for pkg in packages:
        if not APK_RE.match(pkg):
            raise ManifestError(f"apk_packages entry {pkg!r} must match {APK_RE.pattern}")

    data_dirs = tuple(_abs_path(d, "data_dirs") for d in _str_list(data["data_dirs"], "data_dirs"))
    for d in data_dirs:
        if not d.startswith(DATA_PREFIX) or len(d) <= len(DATA_PREFIX):
            raise ManifestError(f"data_dirs entry {d!r} must be under {DATA_PREFIX}")

    exclude = tuple(_abs_path(d, "snapshot_exclude") for d in
                    _str_list(data.get("snapshot_exclude", []), "snapshot_exclude"))
    for d in exclude:
        if not any(_under(d, base) for base in data_dirs):
            raise ManifestError(f"snapshot_exclude entry {d!r} is not under any of data_dirs")

    timeout = data.get("health_timeout_s", HEALTH_TIMEOUT_DEFAULT)
    lo, hi = HEALTH_TIMEOUT_RANGE
    if type(timeout) is not int or not lo <= timeout <= hi:
        raise ManifestError(f"health_timeout_s must be an integer from {lo} to {hi}")

    ignore = tuple(_repo_path(p, "ignore_paths") for p in
                   _str_list(data.get("ignore_paths", []), "ignore_paths"))

    return Manifest(
        service_user=user, services=services, init_scripts=init_scripts, apk_packages=packages,
        data_dirs=data_dirs, snapshot_exclude=exclude,
        build=_argv(data["build"], "build", allow_empty=False),
        migrate=_argv(data.get("migrate", []), "migrate", allow_empty=True),
        cron=_cron(data.get("cron", [])), health_timeout_s=timeout, ignore_paths=ignore,
    )


def _under_any(path: str, bases: tuple[str, ...]) -> bool:
    return any(_under(path, b) for b in bases)


def check_pins(m: Manifest, p: Project) -> list[str]:
    """Compare a valid manifest with the registry's pins for project p. Returns one string per
    violation, each naming the offending value; an empty list means the manifest is inside the
    pins. Cron names need no pin: they are installed as <project id>-<name>."""
    if p.mode != "release":
        return [f"project {p.id} is not in release mode (mode=release), so it has no pins to check against"]
    problems = []
    if m.service_user != p.user:
        problems.append(f"service_user {m.service_user!r} is not the registered user {p.user!r}")
    for s in m.services:
        if s not in p.services:
            problems.append(f"service {s!r} is not one of the registered services ({', '.join(p.services)})")
    for d in m.data_dirs:
        if not _under_any(d, p.data):
            problems.append(f"data_dirs entry {d!r} is outside the registered data directories "
                            f"({', '.join(p.data)})")
    return problems
