"""Per-app deploy holds (hadeploy/holds.py) and the `hold` and `release` commands."""
import json
import os

import pytest

from hadeploy import cli, holds, jobs, registry, status

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz')
T1 = "2026-12-01T10:00:00Z"
T2 = "2026-12-02T11:00:00Z"


@pytest.fixture
def p(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    return registry.parse_line(REL, 1)


def test_set_get_clear_round_trip(p):
    assert holds.get(p) is None and holds.clear(p) is False
    h = holds.set(p, "waiting for the vendor", "cli", now=lambda: T1)
    assert h == {"reason": "waiting for the vendor", "by": "cli", "at": T1, "pr": None}
    assert holds.get(p) == h
    assert holds.clear(p) is True
    assert holds.get(p) is None and holds.clear(p) is False


def test_set_mirrors_into_the_state_file(p):
    h = holds.set(p, "PR 12 is labelled", "label", pr=12, now=lambda: T1)
    assert status.read(p)["hold"] == h == {"reason": "PR 12 is labelled", "by": "label", "at": T1, "pr": 12}
    holds.clear(p)
    assert status.read(p)["hold"] is None


def test_clear_also_clears_a_mirror_whose_hold_file_is_gone(p):
    holds.set(p, "x", "cli")
    os.unlink(os.path.join(jobs.project_dir(p), "hold.json"))
    assert holds.clear(p) is False
    assert status.read(p)["hold"] is None


def test_by_must_be_ha_cli_or_label(p):
    for by in ("ha", "cli", "label"):
        holds.set(p, "x", by)
    for by in ("poll", "", "CLI", None):
        with pytest.raises(ValueError):
            holds.set(p, "x", by)
    assert holds.get(p)["by"] == "label"            # a refused call changed nothing


@pytest.mark.parametrize("pr", [0, -3, "12", 1.5, True])
def test_pr_must_be_a_positive_integer_or_none(p, pr):
    with pytest.raises(ValueError):
        holds.set(p, "x", "label", pr=pr)
    assert holds.get(p) is None


@pytest.mark.parametrize("reason", ["", "two\nlines", "carriage\rreturn", "x" * 201, "   ", None])
def test_reason_is_limited_to_200_characters_and_one_line(p, reason):
    with pytest.raises(ValueError):
        holds.set(p, reason, "cli")
    assert holds.get(p) is None and status.read(p)["hold"] is None


def test_a_reason_of_exactly_200_characters_is_fine(p):
    assert holds.set(p, "x" * 200, "cli")["reason"] == "x" * 200


def test_setting_again_keeps_the_original_time(p):
    holds.set(p, "first", "cli", now=lambda: T1)
    h = holds.set(p, "second", "ha", now=lambda: T2)
    assert (h["at"], h["reason"], h["by"]) == (T1, "second", "ha")
    assert holds.get(p)["at"] == T1 and status.read(p)["hold"]["at"] == T1


def test_an_unreadable_hold_file_still_holds(p):
    os.makedirs(jobs.project_dir(p))
    path = os.path.join(jobs.project_dir(p), "hold.json")
    for junk in ("{not json", json.dumps({"reason": "x", "by": "nobody", "at": T1, "pr": None}),
                 json.dumps(["list"]), ""):
        with open(path, "w") as f:
            f.write(junk)
        h = holds.get(p)
        assert h is not None and h["by"] == "cli" and "unreadable" in h["reason"]
    assert holds.clear(p) is True and holds.get(p) is None


def test_hold_file_is_not_a_link_that_gets_followed(p, tmp_path):
    os.makedirs(jobs.project_dir(p))
    target = tmp_path / "elsewhere"
    target.write_text("keep")
    os.symlink(target, os.path.join(jobs.project_dir(p), "hold.json"))
    holds.set(p, "x", "cli")
    assert target.read_text() == "keep" and holds.get(p)["reason"] == "x"


def _cli(monkeypatch, p, *argv):
    monkeypatch.setattr(cli.registry, "load", lambda path: {"sample": p})
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    return cli.main(list(argv))


def test_cli_hold_and_release(p, monkeypatch, capsys):
    assert _cli(monkeypatch, p, "hold", "sample", "--reason", "vendor outage") == 0
    h = holds.get(p)
    assert (h["reason"], h["by"], h["pr"]) == ("vendor outage", "cli", None)
    assert status.read(p)["hold"] == h
    assert _cli(monkeypatch, p, "release", "sample") == 0
    assert holds.get(p) is None and status.read(p)["hold"] is None
    assert _cli(monkeypatch, p, "release", "sample") == 0           # releasing nothing is not an error
    out = capsys.readouterr().out
    assert "vendor outage" in out and "no hold" in out


def test_cli_hold_refuses_a_bad_reason_and_a_recipe_project(p, monkeypatch, capsys):
    assert _cli(monkeypatch, p, "hold", "sample", "--reason", "x" * 201) == 2
    assert holds.get(p) is None
    recipe = registry.parse_line('x name=X src=/srv/apps/x recipe=copy files=a service=x dest=/opt/x', 1)
    assert _cli(monkeypatch, recipe, "hold", "sample", "--reason", "r") == 2
    assert _cli(monkeypatch, recipe, "release", "sample") == 2
    assert "release-mode" in capsys.readouterr().err
