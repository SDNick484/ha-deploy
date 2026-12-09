"""Installer guard.

A deploy from HA only replaces application code. If the change between the
deployed commit and the target touches anything that needs root beyond
"copy code into /opt" (system packages, init scripts, cron, /usr/local/bin,
venv dependencies), the deploy stops and asks for a one-time manual run of
the repo's own installer.
"""
from __future__ import annotations

import json
import os
import tomllib

# Directory prefixes that hold installer / ops material in the repos it deploys.
GUARD_DIRS = ("installer/", "deploy/", "install/", "ops/")

# What counts as "shippable" at the top level of a copy/node repo: application code
# and assets that the registry's files= must list, or the deploy silently leaves them
# behind. One definition, used by the installer guard (new and changed entries) and by
# the `ha-deploy check` registry lint, so the two can't drift apart.
SHIPPABLE_SUFFIXES = (".py", ".js", ".mjs", ".html", ".sh")
SHIPPABLE_DIRS = ("templates", "static", "src", "public")
# Never shippable, whatever they contain.
NEVER_SHIPPABLE_DIRS = ("tests", "docs", ".github")
NEVER_SHIPPABLE_STEMS = ("README", "LICENSE")      # README, README.md, LICENSE, LICENSE.txt, ...


def is_shippable(name: str) -> bool:
    """True if a top-level entry (file or directory name) looks like deployable app code."""
    if name in NEVER_SHIPPABLE_DIRS or name.split(".", 1)[0].upper() in NEVER_SHIPPABLE_STEMS:
        return False
    return name.endswith(SHIPPABLE_SUFFIXES) or name in SHIPPABLE_DIRS


def top_level(path: str) -> str:
    """Top-level entry a repo path belongs to: 'static/a.css' -> 'static', 'app.py' -> 'app.py'."""
    return path.split("/", 1)[0]


def unshipped(names, files, noship=()) -> list[str]:
    """Shippable top-level names that neither files= nor noship= accounts for (sorted)."""
    covered = set(files) | set(noship)
    return sorted(n for n in set(names) if is_shippable(n) and n not in covered)


def _pyproject_deps(text: str | None):
    if text is None:
        return None
    data = tomllib.loads(text)
    proj = data.get("project", {})
    return (proj.get("dependencies"), proj.get("optional-dependencies"),
            proj.get("scripts"), proj.get("requires-python"), data.get("build-system"))


def _package_deps(text: str | None):
    if text is None:
        return None
    data = json.loads(text)
    return (data.get("dependencies"), data.get("optionalDependencies"), data.get("engines"))


def check(recipe: str, changed: list[str], read_old, read_new, extra: tuple[str, ...] = ()) -> list[str]:
    """Return the reasons this change can't go out via HA (empty = OK).

    changed:  paths from `git diff --name-only OLD NEW`
    read_old / read_new: callables path -> file text at OLD / NEW (None if absent)
    """
    reasons: list[str] = []
    for path in changed:
        base = os.path.basename(path)
        if path.startswith(GUARD_DIRS):
            reasons.append(f"{path}: installer/ops file changed")
        elif any(path == g or path.startswith(g.rstrip("/") + "/") for g in extra):
            reasons.append(f"{path}: listed in this project's guard=")
        elif recipe == "copy" and base.startswith("requirements") and base.endswith(".txt") \
                and "dev" not in base:
            reasons.append(f"{path}: Python requirements changed (system packages)")
        elif recipe in ("copy", "wheel") and path == "pyproject.toml":
            try:
                if _pyproject_deps(read_old(path)) != _pyproject_deps(read_new(path)):
                    reasons.append("pyproject.toml: dependencies, scripts or build system changed")
            except (tomllib.TOMLDecodeError, TypeError):
                reasons.append("pyproject.toml: changed and could not be compared")
        elif recipe == "copy" and path in ("package.json", "package-lock.json"):
            reasons.append(f"{path}: Node dependencies changed")
        elif recipe == "node" and path == "package.json":
            # npm ci rebuilds node_modules unprivileged, so only an engine
            # (Node version) change needs a human.
            try:
                old, new = _package_deps(read_old(path)), _package_deps(read_new(path))
                if (old or (None,) * 3)[2] != (new or (None,) * 3)[2]:
                    reasons.append("package.json: engines changed (Node version)")
            except (json.JSONDecodeError, TypeError):
                reasons.append("package.json: changed and could not be compared")
    return reasons
