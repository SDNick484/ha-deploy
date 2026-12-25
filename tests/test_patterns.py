"""Every pattern that checks a value must match all of it. In Python `$` also matches before a final
newline, so a pattern that ends in `$` lets "<value>\\n" through; these patterns end in `\\Z`."""
import importlib
import pkgutil
import re

import pytest

import hadeploy
from hadeploy import github, manifest, registry, release, rootctl, rootrel, selfupdate, status, validate, verify

SHA = "0123456789abcdef0123456789abcdef01234567"
SNAP = "20261203-101500-0123456"


@pytest.mark.parametrize("pattern, good", [
    (rootctl.SHA_RE, SHA), (rootrel.SHA_RE, SHA), (release.SHA_RE, SHA), (status.SHA_RE, SHA), (github.SHA_RE, SHA),
    (selfupdate.SHA_RE, SHA), (verify.COMMIT_RE, SHA), (rootrel.SNAP_RE, SNAP), (release.SNAP_RE, SNAP),
    (registry.ID_RE, "sample"), (registry.SVC_RE, "sample"), (registry.REPO_RE, "example/app"),
    (registry.USER_RE, "sample"), (registry.BRANCH_RE, "main"), (registry.FILE_RE, "app.py"),
    (registry.CHECK_RE, "test (3.12)"), (github.REPO_RE, "example/app"), (manifest.APK_RE, "python3"),
    (manifest.CRON_NAME_RE, "backup"), (validate.REQUEST_ID_RE, "r1"), (status.STEP_RE, "build"),
    (status.TIME_RE, "2026-12-03T10:15:00Z"),
])
def test_a_trailing_newline_does_not_match(pattern, good):
    assert pattern.match(good)
    assert not pattern.match(good + "\n")


def test_no_pattern_in_the_package_ends_in_a_dollar():
    found = []
    for info in pkgutil.iter_modules(hadeploy.__path__):
        mod = importlib.import_module(f"hadeploy.{info.name}")
        found += [f"{info.name}.{k}" for k, v in vars(mod).items()
                  if isinstance(v, re.Pattern) and v.pattern.endswith("$")]
    assert found == []
