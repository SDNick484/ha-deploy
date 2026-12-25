"""The public per-app state file and the heartbeat (hadeploy/status.py)."""
import json
import os
import stat
import threading
import time

import pytest

from hadeploy import jobs, registry, status

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz')
A = "a" * 40
B = "b" * 40


@pytest.fixture
def p(tmp_path, monkeypatch):
    monkeypatch.setattr(status, "STATUS_DIR", str(tmp_path / "status"))
    return registry.parse_line(REL, 1)


def test_read_before_any_write_gives_the_full_schema(p):
    s = status.read(p)
    assert s == {"schema": 1, "id": "sample", "repo": "example/app", "running": None, "previous": None,
                 "target": None, "result": None, "result_at": None, "failed_sha": None,
                 "failed_step": None, "bad": [], "waiting": None, "hold": None,
                 "system_changed": [], "commits": 0, "log": None}


def test_write_merges_and_is_world_readable(p, tmp_path):
    status.write(p, running=A, result="adopted")
    s = status.write(p, previous=A, running=B, result="deployed", commits=2)
    assert (s["running"], s["previous"], s["result"], s["commits"]) == (B, A, "deployed", 2)
    path = tmp_path / "status" / "sample.json"
    assert json.loads(path.read_text()) == s == status.read(p)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert s["result_at"].endswith("Z")
    assert not [n for n in os.listdir(tmp_path / "status") if n != "sample.json"]


def test_result_at_is_set_with_each_result(p):
    s = status.write(p, result="deployed", result_at="2026-12-03T10:00:00Z")
    assert s["result_at"] == "2026-12-03T10:00:00Z"
    assert status.write(p, target=A)["result_at"] == "2026-12-03T10:00:00Z"


def test_bad_list_is_capped_at_20(p):
    shas = [f"{i:040x}" for i in range(25)]
    s = status.write(p, bad=shas)
    assert s["bad"] == shas[-20:]


def test_unknown_field_is_rejected(p):
    with pytest.raises(TypeError):
        status.write(p, password="x")
    with pytest.raises(TypeError):
        status.write(p, schema=2)
    assert not os.path.exists(os.path.join(status.STATUS_DIR, "sample.json"))


@pytest.mark.parametrize("field, value", [
    ("result", "great"), ("running", "abc"), ("bad", ["not a sha"]), ("failed_step", "x" * 41),
    ("waiting", {"reason": "bored", "since": "now"}), ("hold", {"reason": "r", "by": "someone"}),
    ("system_changed", ["kernel"]), ("commits", -1), ("log", "relative/path.log"),
])
def test_values_are_checked(p, field, value):
    with pytest.raises(ValueError):
        status.write(p, **{field: value})


def test_waiting_and_hold_shapes(p):
    s = status.write(p, waiting={"reason": "ci_pending", "since": "2026-12-03T10:00:00Z"},
                     hold={"reason": "Home Assistant switch", "by": "ha", "at": "2026-12-03T10:00:00Z",
                           "pr": None})
    assert s["waiting"]["reason"] == "ci_pending" and s["hold"]["by"] == "ha"
    assert status.write(p, waiting=None, hold=None)["hold"] is None


def test_a_corrupt_file_reads_as_the_defaults(p, tmp_path):
    (tmp_path / "status").mkdir()
    (tmp_path / "status" / "sample.json").write_text("{not json")
    assert status.read(p)["result"] is None
    assert status.write(p, result="adopted", running=A)["running"] == A


def test_heartbeat_shape(p, tmp_path):
    status.heartbeat(True, [])
    path = tmp_path / "status" / "heartbeat.json"
    hb = json.loads(path.read_text())
    assert set(hb) == {"schema", "at", "ok", "problems"} and hb["schema"] == 1
    assert hb["ok"] is True and hb["problems"] == [] and hb["at"].endswith("Z")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    status.heartbeat(False, ["mqtt", "github"])
    assert json.loads(path.read_text())["problems"] == ["mqtt", "github"]


def test_deploying_marker_on_and_off(p, tmp_path):
    marker = tmp_path / "status" / "sample.deploying"
    status.deploying(p, True)
    assert marker.exists() and stat.S_IMODE(os.stat(marker).st_mode) == 0o644
    status.deploying(p, True)
    status.deploying(p, False)
    assert not marker.exists()
    status.deploying(p, False)          # removing a missing marker is not an error


# ---------------------------------------------------------------- registry summary

RECIPE = ('notes name="Notes" recipe=copy src=/srv/apps/notes dest=/opt/notes service=notes '
          'health=http://192.0.2.10:8801/healthz files="app.py static" ssh_key=/etc/ha-deploy/keys/notes')


def test_registry_summary_lists_every_project_without_hosts_or_keys(p, tmp_path):
    projects = registry.parse(RECIPE + "\n" + REL)
    status.write(p, running=A, result="adopted")
    out = status.registry_summary(projects)
    path = tmp_path / "status" / "registry.json"
    assert json.loads(path.read_text()) == out
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644
    assert out == {"schema": 1, "projects": [
        {"id": "notes", "name": "Notes", "mode": "recipe", "recipe": "copy", "repo": None,
         "src": "/srv/apps/notes", "adopted": None},
        {"id": "sample", "name": "Sample", "mode": "release", "recipe": "release",
         "repo": "example/app", "src": "/srv/apps/app", "adopted": True},
    ]}
    text = path.read_text()
    assert "192.0.2.10" not in text and "keys" not in text and "/opt/" not in text


def test_registry_summary_release_project_not_yet_adopted(p):
    out = status.registry_summary({"sample": p})
    assert out["projects"][0]["adopted"] is False


def test_registry_summary_rejects_a_multi_line_name(p):
    bad = registry.Project(**{**p.__dict__, "name": "two\nlines"})
    with pytest.raises(ValueError):
        status.registry_summary({"sample": bad})
    assert not os.path.exists(os.path.join(status.STATUS_DIR, "registry.json"))


def test_writes_at_the_same_time_lose_nothing(p, monkeypatch):
    """A hold from the listener and a result from a job (or the poll, another process) each change
    their own field, and each keeps the other's."""
    real = status.read

    def slow(project):
        data = real(project)
        time.sleep(0.05)                # widen the window between the read and the write
        return data
    monkeypatch.setattr(status, "read", slow)
    errors = []

    def writer(**fields):
        try:
            status.write(p, **fields)
        except Exception as e:  # noqa: BLE001
            errors.append(e)
    sha = "0123456789abcdef0123456789abcdef01234567"
    hold = {"reason": "wait", "by": "ha", "at": "2026-12-03T10:00:00Z", "pr": None}
    ts = [threading.Thread(target=writer, kwargs=kw) for kw in (
        {"running": sha}, {"hold": hold}, {"bad": [sha]}, {"commits": 7})]
    [t.start() for t in ts]
    [t.join() for t in ts]
    got = real(p)
    assert errors == []
    assert (got["running"], got["hold"], got["bad"], got["commits"]) == (sha, hold, [sha], 7)


def test_the_lock_file_cannot_be_opened_by_other_users(p, tmp_path):
    status.write(p, commits=1)          # whoever can open it can hold the lock
    lock = os.path.join(status.STATE_DIR, "sample", "status.lock")
    assert stat.S_IMODE(os.stat(lock).st_mode) == 0o600


def test_private_state_updates_at_the_same_time_lose_nothing(p, monkeypatch, tmp_path):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    real = jobs.StateStore.load

    def slow(self):
        data = real(self)
        time.sleep(0.05)
        return data
    monkeypatch.setattr(jobs.StateStore, "load", slow)
    ts = [threading.Thread(target=jobs.StateStore(p).update, kwargs={f"k{n}": n}) for n in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert real(jobs.StateStore(p)) == {f"k{n}": n for n in range(4)}
