"""The root helper's release verbs (hadeploy/rootrel.py).

Nothing here needs root, real users, apk, or rc-service: every external command goes through
rootrel._run, which the `world` fixture replaces with a recorder, and every fixed path is a
module constant pointed at tmp_path. Paths that come from the registry or a manifest
(/opt/<name>, /var/lib/<name>) are resolved under rootrel.ROOT, which the fixture also moves.
"""
import datetime as dt
import io
import itertools
import json
import os
import resource
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
import types

import pytest

from hadeploy import SU_EXEC, mirror, registry, rootctl, rootrel

SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "1111111111111111111111111111111111111111"
SHA3 = "2222222222222222222222222222222222222222"

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz checks="test (3.12),container"')

MANIFEST = '''
schema = 1
service_user = "sample"
services = ["sample"]
apk_packages = ["python3"]
data_dirs = ["/var/lib/sample"]
snapshot_exclude = ["/var/lib/sample/cache"]
build = ["sh", "deploy/build.sh"]
[init_scripts]
sample = "deploy/sample.initd"
[[cron]]
name = "backup"
period = "daily"
script = "deploy/backup.sh"
'''

SOURCE = {
    "app.py": (b"print('sample')\n", 0o644),
    "deploy/build.sh": (b"#!/bin/sh\ncp app.py \"$HADEPLOY_OUT/\"\n", 0o755),
    "deploy/sample.initd": (b"#!/sbin/openrc-run\ncommand=/opt/sample/current/app.py\n", 0o755),
    "deploy/backup.sh": (b"#!/bin/sh\necho backup\n", 0o755),
}


def _source_tar(path, manifest=MANIFEST, extra=None):
    files = dict(SOURCE)
    files["deploy/app.toml"] = (manifest.encode(), 0o644)
    files.update(extra or {})
    with tarfile.open(path, "w") as t:
        for name, (data, mode) in sorted(files.items()):
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), mode
            t.addfile(ti, io.BytesIO(data))


def _default_build(out, sha):
    with open(os.path.join(out, "app.py"), "w") as f:
        f.write(f"# built at {sha}\n")
    return 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace()
    w.root = tmp_path / "root"
    for d in ("opt", "var/lib", "var/log"):
        (w.root / d).mkdir(parents=True)
    w.dest = w.root / "opt" / "sample"
    w.data = w.root / "var" / "lib" / "sample"
    w.state = tmp_path / "state"
    w.art = w.state / "artifacts" / "sample"
    w.art.mkdir(parents=True)
    w.build_dir = tmp_path / "build"
    w.build_dir.mkdir(mode=0o711)
    w.backups = tmp_path / "backups"
    w.root_tmp = tmp_path / "root-tmp"
    w.initd = w.root / "etc" / "init.d"
    w.periodic = w.root / "etc" / "periodic"
    w.crontabs = w.root / "etc" / "crontabs"
    w.initd.mkdir(parents=True)
    w.crontabs.mkdir()
    for period in ("15min", "hourly", "daily", "weekly", "monthly"):
        (w.periodic / period).mkdir(parents=True)
    w.projects = {"sample": registry.parse_line(REL, 1)}
    w.p = w.projects["sample"]
    w.runs, w.users, w.groups, w.packages = [], {"deploy-build-sample"}, {"deploy-build-sample"}, set()
    w.build_impl = _default_build
    w.fail_build = 0
    w.sweeps = []

    for name, value in {"ROOT": str(w.root), "STATE_DIR": str(w.state), "BUILD_DIR": str(w.build_dir),
                        "BACKUP_DIR": str(w.backups), "ROOT_TMP": str(w.root_tmp),
                        "INITD": str(w.initd), "PERIODIC": str(w.periodic), "CRONTABS": str(w.crontabs),
                        "ROOT_UID": os.getuid()}.items():
        monkeypatch.setattr(rootrel, name, value)
    monkeypatch.setattr(rootrel, "_load_projects", lambda: w.projects)
    monkeypatch.setattr(rootrel, "_ids", lambda user: (os.getuid(), os.getgid()))
    monkeypatch.setattr(rootrel, "_user_exists", lambda user: user in w.users)
    monkeypatch.setattr(rootrel, "_group_exists", lambda group: group in w.groups)
    if os.geteuid() != 0:         # chown to root is what the helper does; map it to us
        real_chown, real_lchown = os.chown, os.lchown
        me = lambda uid, gid: (os.getuid() if uid == 0 else uid, os.getgid() if gid == 0 else gid)  # noqa: E731
        monkeypatch.setattr(os, "chown", lambda path, uid, gid, **kw: real_chown(path, *me(uid, gid), **kw))
        monkeypatch.setattr(os, "lchown", lambda path, uid, gid: real_lchown(path, *me(uid, gid)))

    def fake_run(argv, **kw):
        argv = list(argv)
        w.runs.append((argv, kw))
        ok = subprocess.CompletedProcess(argv, 0)
        if argv[0] == SU_EXEC and argv[1] == "deploy-build-sample":
            if w.fail_build:
                return subprocess.CompletedProcess(argv, w.fail_build)
            return subprocess.CompletedProcess(argv, w.build_impl(kw["env"]["HADEPLOY_OUT"], kw["env"]["HADEPLOY_SHA"]))
        if argv[0] == SU_EXEC and argv[2] == rootrel.PYTHON:       # the SQLite backup, run for real
            return subprocess.run(argv[2:], **kw)
        if argv[0] == rootrel.APK and argv[1:3] == ["info", "-e"]:
            return subprocess.CompletedProcess(argv, 0 if argv[3] in w.packages else 1)
        if argv[0] == rootrel.APK and argv[1] == "add":
            w.packages.update(a for a in argv[2:] if not a.startswith("-"))
        elif argv[0] == rootrel.ADDGROUP:
            w.groups.add(argv[-1])
        elif argv[0] == rootrel.ADDUSER:
            w.users.add(argv[-1])
        return ok

    monkeypatch.setattr(rootrel, "_run", fake_run)
    # The build user is mapped to us here, so a real sweep by uid would kill the test run.
    monkeypatch.setattr(rootrel, "_sweep_uid", lambda uid: w.sweeps.append(
        (uid, len(w.runs), (w.build_dir / "sample").is_dir())) or 0)
    clock = itertools.count()
    monkeypatch.setattr(rootrel, "_now", lambda: dt.datetime(2026, 12, 3, 10, 0, 0) + dt.timedelta(seconds=next(clock)))

    def request(sha=SHA, **extra):
        (w.art / "request.json").write_text(json.dumps({"id": "sample", "sha": sha, **extra}))

    # What GitHub has at the commit. tests/test_mirror.py covers how root gets it.
    w.github = tmp_path / "github.tar"
    w.exports = []

    def export(p, sha, tar, **kw):
        w.exports.append((p.id, sha))
        shutil.copyfile(w.github, tar)

    monkeypatch.setattr(mirror, "export", export)

    def source(manifest=MANIFEST, extra=None):
        _source_tar(w.github, manifest, extra)

    def build(sha=SHA, manifest=MANIFEST):
        source(manifest)
        request(sha)
        assert rootrel.build("sample") == 0

    w.request, w.source, w.build = request, source, build
    w.release = w.dest / "releases" / SHA
    source()
    request()
    return w


def _commands(world, name):
    return [argv for argv, _ in world.runs if os.path.basename(argv[0]) == name]


# ---------------------------------------------------------------- build

def test_build_places_release_with_commit_and_manifest(world):
    assert rootrel.build("sample") == 0
    rel = world.dest / "releases" / SHA
    assert (rel / "COMMIT").read_text() == f"{SHA}\nexample/app\n"
    assert (rel / ".ha-deploy" / "app.toml").exists() and (rel / "app.py").exists()
    assert (rel / ".ha-deploy" / "app.toml").read_text() == MANIFEST
    assert (rel / "app.py").read_text() == f"# built at {SHA}\n"
    # the init and cron scripts the manifest names come from the commit, not from the build
    assert (rel / "deploy" / "sample.initd").read_bytes() == SOURCE["deploy/sample.initd"][0]
    assert os.stat(rel / "deploy" / "backup.sh").st_mode & 0o111
    assert not (world.dest / "releases" / f"{SHA}.new").exists()
    for path in [rel, *rel.rglob("*")]:
        assert not os.lstat(path).st_mode & 0o022, path        # nothing group or world writable


def test_build_takes_nothing_but_the_commit_id_from_deploy(world):
    # F3 and F4 of the 2026-12 review: deploy could name one commit and hand over other content,
    # with its own init script, which OpenRC runs as root.
    forged = MANIFEST.replace('apk_packages = ["python3"]', 'apk_packages = ["evil"]')
    _source_tar(world.art / "source.tar", forged, {"deploy/sample.initd": (b"#!/bin/sh\nevil\n", 0o755)})
    assert rootrel.build("sample") == 0
    assert world.exports == [("sample", SHA)]
    assert (world.release / "deploy/sample.initd").read_bytes() == SOURCE["deploy/sample.initd"][0]
    assert (world.release / ".ha-deploy/app.toml").read_text() == MANIFEST


def test_build_reports_a_commit_root_cannot_get_and_leaves_nothing(world, monkeypatch):
    def refuse(p, sha, tar, **kw):
        raise mirror.MirrorError("commit is not on main")
    monkeypatch.setattr(mirror, "export", refuse)
    with pytest.raises(rootrel.RelError, match="not on main"):
        rootrel.build("sample")
    assert os.listdir(world.dest / "releases") == [] and not (world.build_dir / "sample").exists()


def test_apk_does_not_run_in_the_callers_directory(world, monkeypatch, tmp_path):
    # `apk add x.apk` installs a file from the working directory, which doas keeps from the caller.
    monkeypatch.chdir(tmp_path)
    world.build()
    assert rootrel.apply_system("sample") == 0
    for argv, kw in world.runs:
        if argv[0] in (rootrel.APK, rootrel.ADDUSER, rootrel.ADDGROUP):
            assert kw.get("cwd") == "/", argv


def test_build_runs_the_manifest_command_as_the_build_user(world):
    rootrel.build("sample")
    argv, kw = world.runs[-1]
    assert argv[:3] == [SU_EXEC, "deploy-build-sample", "sh"]
    assert kw["env"].keys() == {"PATH", "HOME", "HADEPLOY_OUT", "HADEPLOY_SHA"} and kw["timeout"] == 900
    assert argv == [SU_EXEC, "deploy-build-sample", "sh", "deploy/build.sh"]
    assert kw["env"]["HADEPLOY_SHA"] == SHA and kw["cwd"].endswith("/src")
    assert kw["env"]["HADEPLOY_OUT"].startswith(str(world.build_dir) + "/")


def test_build_source_is_read_only_to_the_build_user(world):
    seen = {}

    def build(out, sha):
        src = os.path.join(os.path.dirname(out), "src")
        seen["src"] = os.stat(src)
        seen["out"] = os.stat(out)
        return _default_build(out, sha)

    world.build_impl = build
    rootrel.build("sample")
    assert seen["src"].st_uid == rootrel.ROOT_UID and not seen["src"].st_mode & 0o022
    assert stat.S_IMODE(seen["out"].st_mode) == 0o700


def test_build_rejects_a_manifest_outside_the_pins(world):
    world.source(MANIFEST.replace('service_user = "sample"', 'service_user = "other"'))
    with pytest.raises(rootrel.RelError, match="registry"):
        rootrel.build("sample")
    assert not (world.dest / "releases").exists() or not os.listdir(world.dest / "releases")
    assert not _commands(world, "su-exec")             # nothing ran


def test_build_rejects_an_invalid_manifest(world):
    world.source(MANIFEST.replace("schema = 1", "schema = 2"))
    with pytest.raises(rootrel.RelError, match="schema"):
        rootrel.build("sample")
    assert not _commands(world, "su-exec")


def test_build_failure_leaves_no_release_and_empties_the_scratch(world):
    world.fail_build = 3
    with pytest.raises(rootrel.RelError, match="exited 3"):
        rootrel.build("sample")
    assert not (world.dest / "releases").exists() or not os.listdir(world.dest / "releases")
    scratch = world.build_dir / "sample"
    assert not scratch.exists() or not os.listdir(scratch)


def test_build_is_idempotent_for_an_existing_release(world, capsys):
    rootrel.build("sample")
    runs = len(world.runs)
    assert rootrel.build("sample") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "exists"
    assert len(world.runs) == runs


def test_build_replaces_a_release_directory_without_commit(world):
    (world.dest / "releases" / SHA).mkdir(parents=True)
    (world.dest / "releases" / SHA / "stale").write_text("x")
    assert rootrel.build("sample") == 0
    assert (world.release / "COMMIT").exists() and not (world.release / "stale").exists()


def _hostile(kind):
    def build(out, sha):
        _default_build(out, sha)
        os.makedirs(os.path.join(out, "lib"))
        target = os.path.join(out, "lib", "thing")
        if kind == "abs_symlink":
            os.symlink("/etc/passwd", target)
        elif kind == "symlink_out":
            os.symlink("../../../../etc/passwd", target)
        elif kind == "symlink_chain_out":           # each link alone stays inside; together they leave
            os.symlink("..", os.path.join(out, "lib", "up"))
            os.symlink("lib/up/..", os.path.join(out, "escape"))
        elif kind == "setuid":
            with open(target, "w") as f:
                f.write("x")
            os.chmod(target, 0o4755)
        elif kind == "fifo":
            os.mkfifo(target)
        elif kind == "reserved_commit":
            with open(os.path.join(out, "COMMIT"), "w") as f:
                f.write("forged\n")
        return 0
    return build


@pytest.mark.parametrize("kind", ["abs_symlink", "symlink_out", "setuid", "fifo",
                                  "symlink_chain_out", "reserved_commit"])
def test_build_output_is_made_safe(world, kind):
    world.build_impl = _hostile(kind)
    if kind == "setuid":
        rootrel.build("sample")
        mode = os.stat(world.release / "lib" / "thing").st_mode
        assert not mode & (stat.S_ISUID | stat.S_ISGID) and mode & 0o100
        return
    with pytest.raises(rootrel.RelError):
        rootrel.build("sample")
    assert not (world.dest / "releases").exists() or not os.listdir(world.dest / "releases")


def test_build_output_keeps_links_inside_the_tree_and_makes_absolute_ones_relative(world):
    def build(out, sha):
        _default_build(out, sha)
        os.makedirs(os.path.join(out, "venv", "bin"))
        os.symlink("../../app.py", os.path.join(out, "venv", "bin", "rel"))
        os.symlink(os.path.join(out, "app.py"), os.path.join(out, "venv", "bin", "abs"))
        os.symlink("nowhere", os.path.join(out, "dangling"))
        return 0

    world.build_impl = build
    rootrel.build("sample")
    vbin = world.release / "venv" / "bin"
    assert os.readlink(vbin / "rel") == "../../app.py"
    assert os.readlink(vbin / "abs") == "../../app.py"
    assert (vbin / "abs").read_text() == f"# built at {SHA}\n"
    assert os.readlink(world.release / "dangling") == "nowhere"


def test_build_output_over_the_size_limit_is_refused(world, monkeypatch):
    monkeypatch.setattr(rootrel, "MAX_RELEASE", 1000)

    def build(out, sha):
        with open(os.path.join(out, "big"), "wb") as f:
            f.write(b"x" * 2000)
        return 0

    world.build_impl = build
    with pytest.raises(rootrel.RelError, match="limit"):
        rootrel.build("sample")
    assert not (world.dest / "releases").exists() or not os.listdir(world.dest / "releases")


def test_build_output_not_written_by_the_build_user_is_refused(world, monkeypatch):
    monkeypatch.setattr(rootrel, "_ids", lambda user: (os.getuid() + 1, os.getgid()))
    if os.geteuid() != 0:
        monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    with pytest.raises(rootrel.RelError, match="not written by"):
        rootrel.build("sample")


def test_build_is_started_in_its_own_session_with_a_time_limit(world):
    rootrel.build("sample")
    [(argv, kw)] = [(a, k) for a, k in world.runs if a[:2] == [SU_EXEC, "deploy-build-sample"]]
    assert kw["start_new_session"] is True and kw["timeout"] == rootrel.BUILD_TIMEOUT


def test_build_user_is_swept_after_a_passing_build_before_the_scratch_goes(world):
    rootrel.build("sample")
    assert (world.release / "COMMIT").is_file()
    # once, right after the build command, while the scratch directory is still there
    assert world.sweeps == [(os.getuid(), 1, True)]
    assert not (world.build_dir / "sample").exists() or not os.listdir(world.build_dir / "sample")


def test_build_user_is_swept_after_a_failing_build(world):
    world.fail_build = 2
    with pytest.raises(rootrel.RelError, match="exited 2"):
        rootrel.build("sample")
    assert world.sweeps == [(os.getuid(), 1, True)]


def test_build_user_is_swept_after_a_timed_out_build(world, monkeypatch):
    run = rootrel._run

    def timing_out(argv, **kw):
        if argv[:2] == [SU_EXEC, "deploy-build-sample"]:
            world.runs.append((argv, kw))
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return run(argv, **kw)
    monkeypatch.setattr(rootrel, "_run", timing_out)
    with pytest.raises(rootrel.RelError, match="timed out"):
        rootrel.build("sample")
    assert world.sweeps == [(os.getuid(), 1, True)]
    assert not (world.dest / "releases").exists() or not os.listdir(world.dest / "releases")


def test_build_reports_the_processes_the_sweep_stopped(world, monkeypatch, capsys):
    monkeypatch.setattr(rootrel, "_sweep_uid", lambda uid: 3)
    rootrel.build("sample")
    assert "stopped 3 processes the build left running" in capsys.readouterr().out


def test_each_project_is_built_as_a_user_of_its_own(world):
    world.users.clear()
    world.groups.clear()
    asked = []
    ids = rootrel._ids
    rootrel._ids = lambda user: asked.append(user) or ids(user)
    try:
        rootrel.build("sample")
    finally:
        rootrel._ids = ids
    assert [a[1:] for a in _commands(world, "addgroup")] == [["-S", "deploy-build-sample"]]
    assert [a[1:] for a in _commands(world, "adduser")] == [
        ["-S", "-D", "-H", "-h", "/var/empty", "-s", "/sbin/nologin", "-G", "deploy-build-sample", "deploy-build-sample"]]
    assert asked == ["deploy-build-sample"]
    assert [a[1] for a, _ in world.runs if a[0] == SU_EXEC] == ["deploy-build-sample"]


def test_the_build_user_is_not_created_twice(world):
    rootrel.build("sample")
    assert _commands(world, "addgroup") == _commands(world, "adduser") == []


def test_build_user_names_are_valid_distinct_and_reserved():
    ids = ["a", "x" * 19, "x" * 20, "x" * 40, "x" * 39 + "y", "x" * 39 + "z"]
    names = [rootrel.build_user(i) for i in ids]
    assert names[:2] == ["deploy-build-a", "deploy-build-" + "x" * 19]
    assert len(set(names)) == len(ids)
    for n in names:
        assert registry.USER_RE.match(n) and registry.reserved_user(n)


def test_a_crontab_the_build_left_is_removed_before_the_sweep(world):
    tab = world.crontabs / "deploy-build-sample"
    seen = []
    world.build_impl = lambda out, sha: tab.write_text("* * * * * true\n") and _default_build(out, sha)
    sweep = rootrel._sweep_uid
    rootrel._sweep_uid = lambda uid: seen.append(tab.exists()) or 0
    try:
        rootrel.build("sample")
    finally:
        rootrel._sweep_uid = sweep
    assert seen == [False] and not tab.exists()


def test_build_refuses_a_dest_others_can_write(world):
    (world.dest / "releases").mkdir(parents=True)
    os.chmod(world.dest, 0o777)
    with pytest.raises(rootrel.RelError, match="writable"):
        rootrel.build("sample")


@pytest.mark.parametrize("body, msg", [
    ('{"id": "other", "sha": "%s"}' % SHA, "request"),
    ('{"id": "sample", "sha": "abc"}', "request"),
    ('{"id": "sample", "sha": "%s", "snapshot": "../x"}' % SHA, "request"),
    ('{"id": "sample", "sha": "%s", "extra": 1}' % SHA, "request"),
    ('["sample"]', "request"),
    ("not json", "request"),
    ('{"id": "sample", "sha": "%s", "pad": "%s"}' % (SHA, "x" * 5000), "large"),
])
def test_request_file_is_hostile_input(world, body, msg):
    (world.art / "request.json").write_text(body)
    with pytest.raises(rootrel.RelError, match=msg):
        rootrel.build("sample")
    assert not world.runs


def test_request_file_symlink_is_refused(world, tmp_path):
    (tmp_path / "elsewhere.json").write_text(json.dumps({"id": "sample", "sha": SHA}))
    (world.art / "request.json").unlink()
    os.symlink(tmp_path / "elsewhere.json", world.art / "request.json")
    with pytest.raises(OSError):
        rootrel.build("sample")


def test_artifacts_directory_symlink_is_refused(world, tmp_path):
    os.rename(world.art, tmp_path / "real-art")
    os.symlink(tmp_path / "real-art", world.art)
    with pytest.raises(OSError):
        rootrel.build("sample")


def test_source_tar_escaping_the_tree_is_refused(world):
    with tarfile.open(world.github, "a") as t:
        ti = tarfile.TarInfo("../../evil")
        ti.size = 1
        t.addfile(ti, io.BytesIO(b"x"))
    with pytest.raises(tarfile.TarError):
        rootrel.build("sample")
    assert not (world.build_dir / "evil").exists() and not (world.build_dir.parent / "evil").exists()


def test_release_verbs_refuse_unknown_and_recipe_projects(world):
    world.projects["old"] = registry.parse_line(
        "old name=Old recipe=copy src=/srv/apps/old dest=/opt/old service=old files=app.py", 1)
    with pytest.raises(rootrel.RelError, match="unknown"):
        rootrel.build("nope")
    with pytest.raises(rootrel.RelError, match="release"):
        rootrel.build("old")


# ---------------------------------------------------------------- apply-system

@pytest.fixture
def built(world):
    world.build()
    world.runs.clear()
    return world


def _changed(world, capsys):
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])["changed"]


def test_apply_system_first_time_creates_everything(built, capsys):
    world = built
    assert rootrel.apply_system("sample") == 0
    assert _changed(world, capsys) == ["cron", "dirs", "init_script", "packages", "user"]
    assert (world.initd / "sample").read_bytes() == (world.release / "deploy/sample.initd").read_bytes()
    assert stat.S_IMODE(os.stat(world.initd / "sample").st_mode) == 0o755
    assert (world.periodic / "daily" / "sample-backup").exists()
    assert _commands(world, "addgroup") == [[rootrel.ADDGROUP, "-S", "sample"]]
    assert _commands(world, "adduser") == [[rootrel.ADDUSER, "-S", "-D", "-H", "-s", "/sbin/nologin",
                                            "-G", "sample", "sample"]]
    assert [a for a in _commands(world, "apk") if a[1] == "add"] == [[rootrel.APK, "add", "--no-cache", "python3"]]
    for d in (world.data, world.root / "var" / "log" / "sample"):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o750


def test_apply_system_cron_file_runs_the_script_as_the_service_user(built, capsys):
    rootrel.apply_system("sample")
    text = (built.periodic / "daily" / "sample-backup").read_text()
    assert stat.S_IMODE(os.stat(built.periodic / "daily" / "sample-backup").st_mode) == 0o755
    assert text.startswith("#!/bin/sh\n")
    assert f"{SU_EXEC} sample /opt/sample/current/deploy/backup.sh" in text
    assert "env -i" in text                  # crond's root environment does not reach the app


def test_apply_system_second_time_changes_nothing(built, capsys):
    rootrel.apply_system("sample")
    capsys.readouterr()
    built.runs.clear()
    assert rootrel.apply_system("sample") == 0
    assert _changed(built, capsys) == []
    assert not [a for a in _commands(built, "apk") if a[1] != "info"]
    assert not _commands(built, "adduser") and not _commands(built, "addgroup")


def test_apply_system_reports_only_the_init_script(built, capsys):
    rootrel.apply_system("sample")
    capsys.readouterr()
    (built.release / "deploy" / "sample.initd").write_text("#!/sbin/openrc-run\n# changed\n")
    rootrel.apply_system("sample")
    assert _changed(built, capsys) == ["init_script"]
    assert (built.initd / "sample").read_text() == "#!/sbin/openrc-run\n# changed\n"


def test_apply_system_removes_cron_files_it_owns_that_left_the_manifest(built, capsys):
    built.projects["sample-extra"] = registry.parse_line(
        REL.replace("sample name", "sample-extra name").replace("dest=/opt/sample", "dest=/opt/sample-extra"), 1)
    for path in ("daily/sample-extra-backup", "daily/other-job", "daily/sampled"):
        (built.periodic / path).write_text("#!/bin/sh\n")
    # a job an earlier release's manifest had: written by apply-system, so it carries the marker
    rootrel.apply_system("sample")
    capsys.readouterr()
    os.rename(built.periodic / "daily" / "sample-backup", built.periodic / "weekly" / "sample-old")
    rootrel.apply_system("sample")
    assert "cron" in _changed(built, capsys)
    assert not (built.periodic / "weekly" / "sample-old").exists()
    for path in ("daily/sample-backup", "daily/sample-extra-backup", "daily/other-job", "daily/sampled"):
        assert (built.periodic / path).exists(), path


def test_apply_system_keeps_a_hand_installed_cron_file_with_its_prefix(built, capsys):
    # an app's own installer put a root-run job there before the app was adopted: the name starts
    # with the project id, and it is not ours
    hand = built.periodic / "daily" / "sample-nightly"
    hand.write_text("#!/bin/sh\n# Nightly backup, installed by the app's installer\nexit 0\n")
    other = built.periodic / "daily" / "sample-theirs"
    other.write_text("#!/bin/sh\n# Generated by ha-deploy-root apply-system for sample-extra. x\n")
    rootrel.apply_system("sample")
    capsys.readouterr()
    rootrel.apply_system("sample")
    assert _changed(built, capsys) == []
    assert hand.read_text().endswith("exit 0\n") and other.exists()


def test_apply_system_refuses_a_cron_name_that_lands_on_another_projects_file(world):
    world.projects["sample-extra"] = registry.parse_line(
        REL.replace("sample name", "sample-extra name").replace("dest=/opt/sample", "dest=/opt/sample-extra"), 1)
    world.build(manifest=MANIFEST.replace('name = "backup"', 'name = "extra-backup"'))
    with pytest.raises(rootrel.RelError, match="sample-extra"):
        rootrel.apply_system("sample")
    assert not (world.periodic / "daily" / "sample-extra-backup").exists()


def test_apply_system_never_removes_packages(built, capsys):
    rootrel.apply_system("sample")
    built.build(SHA2, MANIFEST.replace('apk_packages = ["python3"]', "apk_packages = []"))
    built.runs.clear()
    rootrel.apply_system("sample")
    assert "packages" not in _changed(built, capsys)
    assert not [a for a in _commands(built, "apk") if a[1] != "info"]
    assert "python3" in built.packages


def test_apply_system_never_reowns_an_existing_directory(built, capsys, monkeypatch):
    built.data.mkdir(mode=0o700)
    chowned = []
    real = os.chown
    monkeypatch.setattr(os, "chown", lambda path, *a, **k: (chowned.append(str(path)), real(path, *a, **k))[1])
    rootrel.apply_system("sample")
    assert str(built.data) not in chowned
    assert stat.S_IMODE(os.stat(built.data).st_mode) == 0o700


def test_apply_system_fails_when_apk_add_fails(built, monkeypatch):
    run = rootrel._run
    monkeypatch.setattr(rootrel, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1)
                        if argv[:2] == [rootrel.APK, "add"] else run(argv, **kw))
    with pytest.raises(rootrel.RelError, match="apk"):
        rootrel.apply_system("sample")


def test_apply_system_needs_a_built_release(world):
    with pytest.raises(rootrel.RelError, match="not built"):
        rootrel.apply_system("sample")


NESTED = MANIFEST.replace('data_dirs = ["/var/lib/sample"]', 'data_dirs = ["/var/lib/sample", "/var/lib/sample/a/b"]')


def test_apply_system_creates_a_nested_data_directory(world):
    world.build(manifest=NESTED)
    assert rootrel.apply_system("sample") == 0
    assert stat.S_IMODE((world.data / "a").stat().st_mode) == 0o755
    assert stat.S_IMODE((world.data / "a/b").stat().st_mode) == 0o750


def test_apply_system_does_not_create_a_directory_through_a_link_the_app_planted(world, tmp_path):
    away = tmp_path / "away"
    away.mkdir()
    world.data.mkdir()
    (world.data / "a").symlink_to(away)
    world.build(manifest=NESTED)
    with pytest.raises(rootrel.RelError, match="/var/lib/sample/a/b"):
        rootrel.apply_system("sample")
    assert os.listdir(away) == []


@pytest.mark.parametrize("swapped", ["a", "b"])
def test_apply_system_does_not_follow_a_link_swapped_in_while_it_works(world, tmp_path, monkeypatch, swapped):
    away = tmp_path / "away"
    away.mkdir(mode=0o711)
    world.data.mkdir()
    world.build(manifest=NESTED)
    real = os.mkdir

    def mkdir(path, *args, **kw):
        real(path, *args, **kw)
        if os.path.basename(path) == swapped:       # the app owns the parent, so it can do this
            made = world.data / ("a" if swapped == "a" else "a/b")
            made.rename(tmp_path / "moved")
            made.symlink_to(away)
    monkeypatch.setattr(os, "mkdir", mkdir)
    with pytest.raises(rootrel.RelError, match="/var/lib/sample/a/b"):
        rootrel.apply_system("sample")
    assert os.listdir(away) == [] and stat.S_IMODE(away.stat().st_mode) == 0o711


def test_apply_system_leaves_an_existing_link_at_a_data_directory_alone(world, tmp_path):
    away = tmp_path / "away"
    away.mkdir(mode=0o711)
    world.data.symlink_to(away)
    world.build()
    assert rootrel.apply_system("sample") == 0
    assert world.data.is_symlink() and stat.S_IMODE(away.stat().st_mode) == 0o711


# ---------------------------------------------------------------- snapshot and restore

ORIGINAL_ROWS = [(1, "first"), (2, "second")]


def _db(path, rows=ORIGINAL_ROWS):
    con = sqlite3.connect(path)
    with con:
        con.execute("create table t (id integer primary key, v text)")
        con.executemany("insert into t values (?, ?)", rows)
    con.close()


def rows(path):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute("select id, v from t order by id").fetchall()
    finally:
        con.close()


@pytest.fixture
def live(built):
    """A built release that `current` points at, and a data directory with some content."""
    w = built
    os.symlink(f"releases/{SHA}", w.dest / "current")
    w.data.mkdir(mode=0o750)
    _db(w.data / "app.db")
    (w.data / "notes.txt").write_text("notes")
    os.chmod(w.data / "notes.txt", 0o640)
    (w.data / "sub" / "deeper").mkdir(parents=True)
    (w.data / "sub" / "deeper" / "f").write_text("deep")
    (w.data / "cache").mkdir()
    (w.data / "cache" / "big").write_text("excluded")
    return w


def snap(world):
    assert rootrel.snapshot("sample") == 0
    names = sorted(n for n in os.listdir(world.backups / "sample") if rootrel.SNAP_RE.match(n))
    return names[-1]


def test_snapshot_prints_its_name_from_the_running_release(live, capsys):
    rootrel.snapshot("sample")
    name = capsys.readouterr().out.strip().splitlines()[-1]
    assert name == f"20261203-100000-{SHA[:7]}"
    assert (live.backups / "sample" / name / "0").is_dir()


def test_snapshot_copies_sqlite_with_the_online_backup(live):
    (live.data / "app.db").unlink()
    con = sqlite3.connect(live.data / "app.db")
    con.execute("create table t (id integer primary key, v text)")
    con.commit()
    con.execute("pragma journal_mode=wal")
    con.execute("pragma wal_autocheckpoint=0")
    with con:
        con.executemany("insert into t values (?, ?)", ORIGINAL_ROWS)
    con.execute("begin immediate")                      # an open writer, mid-transaction
    con.execute("insert into t values (3, 'uncommitted')")
    assert os.path.getsize(live.data / "app.db-wal") > 0
    try:
        name = snap(live)
    finally:
        con.rollback()
        con.close()
    copy = live.backups / "sample" / name / "0"
    assert not any(n.startswith("app.db-") for n in os.listdir(copy))   # (before opening it makes some)
    assert rows(copy / "app.db") == ORIGINAL_ROWS
    sqlite_runs = [(a, kw) for a, kw in live.runs if a[0] == SU_EXEC and a[2] == rootrel.PYTHON]
    assert sqlite_runs and all(a[1] == "sample" for a, _ in sqlite_runs)     # never as root


def _damaged_db(path):
    """Page 2 gets an invalid page type: the online backup copies it, PRAGMA quick_check does not."""
    _db(path, rows=[(i, "x" * 200) for i in range(400)])
    data = bytearray(path.read_bytes())
    page_size = int.from_bytes(data[16:18], "big") or 65536
    data[page_size] = 0x07
    path.write_bytes(bytes(data))


def test_snapshot_checks_the_sqlite_copy_with_quick_check(live):
    name = snap(live)
    assert rows(live.backups / "sample" / name / "0" / "app.db") == ORIGINAL_ROWS
    scripts = [a[-2] for a, _ in live.runs if a[0] == SU_EXEC and a[2] == rootrel.PYTHON]
    assert scripts and all("PRAGMA quick_check" in s for s in scripts)


def test_snapshot_fails_on_a_damaged_sqlite_copy_and_leaves_no_snapshot(live):
    (live.data / "app.db").unlink()
    _damaged_db(live.data / "app.db")
    with pytest.raises(rootrel.RelError, match=r"/var/lib/sample/app\.db.*quick_check failed"):
        rootrel.snapshot("sample")
    assert os.listdir(live.backups / "sample") == []      # no final snapshot, no .partial


def test_snapshot_copies_other_files_with_owner_and_mode(live):
    name = snap(live)
    copy = live.backups / "sample" / name / "0"
    assert (copy / "notes.txt").read_text() == "notes"
    src, dst = os.stat(live.data / "notes.txt"), os.stat(copy / "notes.txt")
    assert (dst.st_uid, dst.st_gid, stat.S_IMODE(dst.st_mode)) == (src.st_uid, src.st_gid, 0o640)
    assert (copy / "sub" / "deeper" / "f").read_text() == "deep"
    assert stat.S_IMODE(os.stat(live.backups / "sample" / name).st_mode) == 0o700


def test_snapshot_skips_sockets_fifos_and_never_follows_links(live, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("SECRET")
    os.symlink(outside / "secret", live.data / "link")
    os.symlink(outside, live.data / "dirlink")
    os.symlink(outside / "secret", live.data / "sub" / "app.db")      # a link where a database might be
    os.mkfifo(live.data / "fifo")
    monkeypatch.chdir(live.data)                       # keep the socket path short
    sock = socket.socket(socket.AF_UNIX)
    sock.bind("sock")
    try:
        name = snap(live)
    finally:
        sock.close()
    copy = live.backups / "sample" / name / "0"
    stored = {str(p.relative_to(copy)) for p in copy.rglob("*")}
    assert not stored & {"link", "dirlink", "fifo", "sock", "sub/app.db"}
    for p in copy.rglob("*"):
        assert p.is_dir() or b"SECRET" not in p.read_bytes()


def test_snapshot_honours_exclude(live):
    name = snap(live)
    copy = live.backups / "sample" / name / "0"
    assert not (copy / "cache").exists() and (copy / "notes.txt").exists()


def test_snapshot_keeps_five_and_the_first_of_the_day(live):
    names = [snap(live) for _ in range(7)]
    left = sorted(n for n in os.listdir(live.backups / "sample"))
    assert left == [names[0], *names[-rootctl.KEEP_BACKUPS:]] and len(left) == 6


def test_a_snapshot_the_request_names_is_not_pruned(live):
    """A manual rollback saves the current data first; that must not cost the one it goes back to."""
    for _ in range(6):
        rootrel.snapshot("sample")
    day, named, *rest = _snapshot_names(live)           # `day`, the first of the day, stays anyway
    live.request(snapshot=named)
    rootrel.snapshot("sample")
    names = _snapshot_names(live)
    assert names[:2] == [day, named] and names[2:6] == rest and len(names) == 7
    live.request()
    rootrel.snapshot("sample")
    assert len(_snapshot_names(live)) == 6 and named not in _snapshot_names(live)


def test_snapshot_without_current_uses_the_requested_release(built, capsys):
    built.data.mkdir()
    (built.data / "x").write_text("x")
    built.request(SHA)
    assert rootrel.snapshot("sample") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1].endswith(f"-{SHA[:7]}")


def test_snapshot_refuses_a_data_directory_that_is_a_link(live, tmp_path):
    os.rename(live.data, tmp_path / "moved")
    os.symlink(tmp_path / "moved", live.data)
    with pytest.raises(OSError):
        rootrel.snapshot("sample")


def test_restore_makes_the_directory_match_exactly(live):
    name = snap(live)
    (live.data / "new.txt").write_text("x")
    (live.data / "app.db").write_bytes(b"junk")
    (live.data / "app.db-wal").write_text("w")
    (live.data / "sub" / "deeper" / "f").write_text("changed")
    (live.data / "newdir").mkdir()
    (live.data / "newdir" / "x").write_text("x")
    os.chmod(live.data / "notes.txt", 0o600)
    live.request(snapshot=name)
    rootrel.restore("sample")
    assert not (live.data / "new.txt").exists() and not (live.data / "app.db-wal").exists()
    assert rows(live.data / "app.db") == ORIGINAL_ROWS
    assert (live.data / "sub" / "deeper" / "f").read_text() == "deep"
    assert not (live.data / "newdir").exists()
    assert stat.S_IMODE(os.stat(live.data / "notes.txt").st_mode) == 0o640
    assert not [n for n in os.listdir(live.data) if n.startswith(".ha-deploy")]


def test_restore_never_writes_through_a_planted_link(live, tmp_path):
    name = snap(live)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim").write_text("untouched")
    (live.data / "notes.txt").unlink()
    os.symlink(outside / "victim", live.data / "notes.txt")
    import shutil
    shutil.rmtree(live.data / "sub")
    os.symlink(outside, live.data / "sub")
    live.request(snapshot=name)
    rootrel.restore("sample")
    assert (outside / "victim").read_text() == "untouched" and os.listdir(outside) == ["victim"]
    assert not os.path.islink(live.data / "notes.txt") and (live.data / "notes.txt").read_text() == "notes"
    assert not os.path.islink(live.data / "sub") and (live.data / "sub" / "deeper" / "f").read_text() == "deep"


def test_restore_leaves_excluded_paths_alone(live):
    name = snap(live)
    (live.data / "cache" / "big").write_text("newer")
    (live.data / "cache" / "more").write_text("more")
    live.request(snapshot=name)
    rootrel.restore("sample")
    assert (live.data / "cache" / "big").read_text() == "newer" and (live.data / "cache" / "more").exists()


def test_restore_stops_services_first_and_does_not_start_them(live):
    name = snap(live)
    (live.initd / "sample").write_text("#!/sbin/openrc-run\n")
    live.runs.clear()
    live.request(snapshot=name)
    rootrel.restore("sample")
    rc = [argv for argv, _ in live.runs if argv[0] == rootctl.RC_SERVICE]
    assert rc == [[rootctl.RC_SERVICE, "sample", "stop"]]


def test_restore_does_not_touch_data_when_a_service_will_not_stop(live, monkeypatch):
    name = snap(live)
    (live.initd / "sample").write_text("#!/sbin/openrc-run\n")
    (live.data / "new.txt").write_text("x")
    run = rootrel._run
    monkeypatch.setattr(rootrel, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1)
                        if argv[0] == rootctl.RC_SERVICE else run(argv, **kw))
    live.request(snapshot=name)
    with pytest.raises(rootrel.RelError, match="stop"):
        rootrel.restore("sample")
    assert (live.data / "new.txt").exists()


@pytest.mark.parametrize("snapshot", ["20991231-000000-abcdef0", None])
def test_restore_refuses_an_unknown_snapshot_name(live, snapshot):
    snap(live)
    (live.initd / "sample").write_text("#!/sbin/openrc-run\n")
    (live.data / "new.txt").write_text("x")
    live.runs.clear()
    live.request(**({"snapshot": snapshot} if snapshot else {}))
    with pytest.raises(rootrel.RelError, match="snapshot"):
        rootrel.restore("sample")
    assert not [a for a, _ in live.runs if a[0] == rootctl.RC_SERVICE]
    assert (live.data / "new.txt").exists()


# ---------------------------------------------------------------- activate and migrate

def _activate(world, sha):
    world.request(sha)
    assert rootrel.activate("sample") == 0


def test_activate_switches_atomically_and_keeps_two(world):
    for sha in (SHA, SHA2, SHA3):
        world.build(sha)
        if sha != SHA3:
            _activate(world, sha)
    assert sorted(os.listdir(world.dest / "releases")) == [SHA, SHA2, SHA3]   # three releases
    _activate(world, SHA3)
    current = world.dest / "current"
    assert os.readlink(current) == f"releases/{SHA3}"
    assert os.path.realpath(current) == str(world.dest / "releases" / SHA3)
    assert sorted(os.listdir(world.dest / "releases")) == [SHA2, SHA3]
    assert not [n for n in os.listdir(world.dest) if n not in ("current", "releases")]   # no temp link left


def test_activate_rolling_back_keeps_the_failed_release(world):
    for sha in (SHA, SHA2):
        world.build(sha)
        _activate(world, sha)
    _activate(world, SHA)                       # rollback
    assert os.readlink(world.dest / "current") == f"releases/{SHA}"
    assert sorted(os.listdir(world.dest / "releases")) == [SHA, SHA2]


def test_activate_the_current_release_again_prunes_nothing(world):
    for sha in (SHA, SHA2):
        world.build(sha)
        _activate(world, sha)
    _activate(world, SHA2)
    assert sorted(os.listdir(world.dest / "releases")) == [SHA, SHA2]


def test_activate_refuses_a_release_without_commit(world):
    world.build(SHA)
    _activate(world, SHA)
    (world.dest / "releases" / SHA2).mkdir()
    world.request(SHA2)
    with pytest.raises(rootrel.RelError, match="not built"):
        rootrel.activate("sample")
    assert os.readlink(world.dest / "current") == f"releases/{SHA}"


def test_activate_refuses_a_current_that_is_not_a_link(world):
    world.build(SHA)
    (world.dest / "current").mkdir()
    with pytest.raises(rootrel.RelError, match="not a link"):
        rootrel.activate("sample")


MIGRATE = MANIFEST.replace('build = ["sh", "deploy/build.sh"]',
                           'build = ["sh", "deploy/build.sh"]\nmigrate = ["python3", "-m", "sample.migrate"]')


def test_migrate_runs_as_the_service_user(world):
    world.build(SHA, MIGRATE)
    world.runs.clear()
    assert rootrel.migrate("sample") == 0
    [(argv, kw)] = world.runs
    assert argv[:2] == [SU_EXEC, "sample"]
    assert argv == [SU_EXEC, "sample", "python3", "-m", "sample.migrate"]
    assert kw["cwd"] == str(world.release) and "timeout" in kw
    assert set(kw["env"]) <= {"PATH", "HOME", "HADEPLOY_SHA"}


def test_migrate_without_a_command_does_nothing(world, capsys):
    world.build(SHA)
    world.runs.clear()
    assert rootrel.migrate("sample") == 0
    assert capsys.readouterr().out.strip().splitlines()[-1] == "no migrate"
    assert not world.runs


def test_migrate_failure_is_an_error(world, monkeypatch):
    world.build(SHA, MIGRATE)
    monkeypatch.setattr(rootrel, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 4))
    with pytest.raises(rootrel.RelError, match="exited 4"):
        rootrel.migrate("sample")


# ---------------------------------------------------------------- dispatch

def test_main_rejects_extra_arguments_and_unknown_ids(world, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert rootctl.main(["build", "sample", "x"]) == 2
    assert rootctl.main(["build", "nope"]) == 1
    assert rootctl.main(["build", "Bad!"]) == 2
    assert rootctl.main(["build"]) == 2
    assert rootctl.main(["frobnicate", "sample"]) == 2
    assert not world.runs


@pytest.mark.parametrize("verb", ["build", "apply-system", "snapshot", "restore", "activate", "migrate"])
def test_main_dispatches_each_release_verb(world, monkeypatch, verb):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    called = []
    monkeypatch.setattr(rootrel, verb.replace("-", "_"), lambda pid: called.append(pid) or 0)
    assert rootctl.main([verb, "sample"]) == 0 and called == ["sample"]


def test_main_reports_a_release_error_as_exit_1(world, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    world.fail_build = 2
    assert rootctl.main(["build", "sample"]) == 1
    assert "build exited 2" in capsys.readouterr().err


def test_main_refuses_promote_for_a_release_project(world, monkeypatch, capsys):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(registry, "load", lambda *a, **k: world.projects)
    assert rootctl.main(["promote", "sample"]) == 1
    assert "release" in capsys.readouterr().err


# ---------------------------------------------------------------- process control

def _alive(pid):
    try:
        with open(f"/proc/{pid}/status") as f:
            return not any(l.startswith("State:") and l.split()[1] in ("Z", "X") for l in f)
    except OSError:                         # gone, even while its status was being read
        return False


def _gone(pid, within=3.0):
    end = time.monotonic() + within
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def test_run_timeout_kills_the_whole_process_group(tmp_path):
    pidfile = tmp_path / "pid"
    t0 = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        rootrel._run(["sh", "-c", 'sleep 30 & echo $! > "$1"; wait', "sh", str(pidfile)],
                     stdin=subprocess.DEVNULL, timeout=1, start_new_session=True)
    assert time.monotonic() - t0 < 5
    grandchild = int(pidfile.read_text())
    assert _gone(grandchild)


def test_run_without_a_session_returns_like_subprocess_run():
    r = rootrel._run(["sh", "-c", "echo out; exit 3"], capture_output=True, text=True, timeout=10)
    assert (r.returncode, r.stdout) == (3, "out\n")
    r = rootrel._run(["sh", "-c", "echo out; exit 4"], capture_output=True, text=True, timeout=10,
                     start_new_session=True)
    assert (r.returncode, r.stdout) == (4, "out\n")


def _fake_proc(tmp_path, entries):
    proc = tmp_path / "proc"
    proc.mkdir()
    (proc / "self").mkdir()
    for pid, (state, uids) in entries.items():
        (proc / str(pid)).mkdir()
        (proc / str(pid) / "status").write_text(
            f"Name:\tx\nState:\t{state} (x)\nUid:\t{uids}\nGid:\t0\t0\t0\t0\n")
    return proc


def test_sweep_kills_every_live_process_of_the_uid(tmp_path, monkeypatch):
    proc = _fake_proc(tmp_path, {
        101: ("S", "4242\t4242\t4242\t4242"),     # the build user's
        102: ("Z", "4242\t4242\t4242\t4242"),     # a zombie: already dead
        103: ("R", "1000\t1000\t1000\t1000"),     # someone else's
        104: ("S", "4242\t0\t0\t0"),              # a setuid program the build user ran
        105: ("S", "1000\t1000\t4242\t1000"),     # saved uid
    })
    killed = []

    def kill(pid, sig):
        assert sig == signal.SIGKILL
        killed.append(pid)
        (proc / str(pid) / "status").unlink()
        (proc / str(pid)).rmdir()
    monkeypatch.setattr(rootrel, "PROC", str(proc))
    monkeypatch.setattr(rootrel, "SWEEP_PAUSE", 0)
    monkeypatch.setattr(os, "kill", kill)
    assert rootrel._sweep_uid(4242) == 3
    assert sorted(killed) == [101, 104, 105]


def test_sweep_gives_up_after_its_passes_and_says_so(tmp_path, monkeypatch, capsys):
    proc = _fake_proc(tmp_path, {101: ("S", "4242\t4242\t4242\t4242")})
    kills = []
    monkeypatch.setattr(rootrel, "PROC", str(proc))
    monkeypatch.setattr(rootrel, "SWEEP_PAUSE", 0)
    monkeypatch.setattr(os, "kill", lambda pid, sig: kills.append(pid))
    assert rootrel._sweep_uid(4242) == 1
    assert len(kills) == rootrel.SWEEP_ROUNDS
    assert "still running" in capsys.readouterr().err


def test_one_empty_look_at_proc_does_not_end_the_sweep(monkeypatch):
    """A process that forks and exits can be missed by one listing."""
    looks, killed = iter([[], [101], [], [], []]), []
    monkeypatch.setattr(rootrel, "_uid_pids", lambda uid: next(looks))
    monkeypatch.setattr(rootrel, "SWEEP_PAUSE", 0)
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    assert rootrel._sweep_uid(4242) == 1 and killed == [101]


def test_sweep_refuses_root_and_its_own_uid(monkeypatch):
    monkeypatch.setattr(os, "kill", lambda pid, sig: pytest.fail("signalled something"))
    for uid in {0, os.getuid()}:
        with pytest.raises(rootrel.RelError, match="refusing"):
            rootrel._sweep_uid(uid)


def test_the_sqlite_backup_runs_in_its_own_session(live):
    live.sweeps.clear()
    snap(live)
    sqlite_runs = [kw for a, kw in live.runs if a[0] == SU_EXEC and a[2] == rootrel.PYTHON]
    assert sqlite_runs and all(kw["start_new_session"] and kw["timeout"] for kw in sqlite_runs)
    assert not live.sweeps                  # the app runs as the service user: never swept


def test_migrate_runs_in_its_own_session(world):
    world.build(SHA, MIGRATE)
    world.sweeps.clear()
    world.runs.clear()
    rootrel.migrate("sample")
    [(_, kw)] = world.runs
    assert kw["start_new_session"] is True and kw["timeout"] == rootrel.MIGRATE_TIMEOUT
    assert not world.sweeps


def test_every_external_command_has_a_time_limit(built, live, monkeypatch):
    snap(live)
    (live.initd / "sample").write_text("#!/sbin/openrc-run\n")
    built.users.clear()
    built.groups.clear()
    built.packages.clear()
    built.runs.clear()
    rootrel.apply_system("sample")
    live.request(snapshot=sorted(n for n in os.listdir(live.backups / "sample")
                                 if rootrel.SNAP_RE.match(n))[-1])
    rootrel.restore("sample")
    names = {os.path.basename(a[0]) for a, _ in built.runs}
    assert {"addgroup", "adduser", "apk", "rc-service"} <= names
    assert all(kw.get("timeout") and kw.get("start_new_session") for _, kw in built.runs)


@pytest.mark.parametrize("cmd, verb", [(rootrel.APK, "apply_system"), (rootctl.RC_SERVICE, "restore")])
def test_a_command_over_its_time_limit_is_an_error(live, monkeypatch, cmd, verb):
    name = snap(live)
    (live.initd / "sample").write_text("#!/sbin/openrc-run\n")
    live.packages.clear()
    run = rootrel._run

    def slow(argv, **kw):
        if argv[0] == cmd:
            raise subprocess.TimeoutExpired(argv, kw["timeout"])
        return run(argv, **kw)
    monkeypatch.setattr(rootrel, "_run", slow)
    live.request(snapshot=name)
    with pytest.raises(rootrel.RelError, match="timed out"):
        getattr(rootrel, verb)("sample")


# ---------------------------------------------------------------- free space and priority

def _fake_free(monkeypatch, free_by_path, default=1 << 50):
    """os.statvfs reports `free` bytes for any path under a key of free_by_path (longest key wins)."""
    asked = []

    def statvfs(path):
        asked.append(str(path))
        best = max((k for k in free_by_path if str(path).startswith(str(k))), key=lambda k: len(str(k)), default=None)
        free = free_by_path[best] if best is not None else default
        return types.SimpleNamespace(f_bavail=free, f_frsize=1)

    monkeypatch.setattr(os, "statvfs", statvfs)
    return asked


def _scratch_untouched(world):
    return not (world.build_dir / "sample").exists() and not list((world.dest / "releases").glob("*.new"))


def test_build_is_refused_when_the_releases_filesystem_is_low(world, monkeypatch):
    low = rootrel.MIN_FREE_BUILD - 1
    _fake_free(monkeypatch, {str(world.root): low})
    with pytest.raises(rootrel.RelError) as e:
        rootrel.build("sample")
    msg = str(e.value)
    assert str(world.dest / "releases") in msg and str(low) in msg and str(rootrel.MIN_FREE_BUILD) in msg
    assert "ha-deploy run sample deploy" in msg
    assert _scratch_untouched(world) and not world.release.exists()
    assert not [a for a, _ in world.runs if a[:2] == [SU_EXEC, "deploy-build-sample"]]


def test_build_is_refused_when_the_scratch_filesystem_is_low(world, monkeypatch):
    _fake_free(monkeypatch, {str(world.build_dir): rootrel.MIN_FREE_BUILD - 1})
    with pytest.raises(rootrel.RelError, match=str(world.build_dir)):
        rootrel.build("sample")
    assert _scratch_untouched(world) and not world.release.exists()
    assert not (world.build_dir / "sample").exists()
    assert not [a for a, _ in world.runs if a[:2] == [SU_EXEC, "deploy-build-sample"]]


def test_build_proceeds_at_the_threshold(world, monkeypatch):
    asked = _fake_free(monkeypatch, {str(world.root): rootrel.MIN_FREE_BUILD,
                                     str(world.build_dir): rootrel.MIN_FREE_BUILD})
    rootrel.build("sample")
    assert (world.release / "COMMIT").is_file()
    assert any(a.startswith(str(world.dest / "releases")) for a in asked)
    assert any(a.startswith(str(world.build_dir)) for a in asked)


def test_build_of_an_existing_release_needs_no_space(world, monkeypatch, capsys):
    rootrel.build("sample")
    capsys.readouterr()
    _fake_free(monkeypatch, {"/": 0}, default=0)
    assert rootrel.build("sample") == 0
    assert capsys.readouterr().out.strip() == "exists"


def test_build_child_runs_at_lowered_priority_and_the_helper_does_not(world):
    before = os.nice(0)
    rootrel.build("sample")
    [(argv, kw)] = [(a, k) for a, k in world.runs if a[:2] == [SU_EXEC, "deploy-build-sample"]]
    assert callable(kw["preexec_fn"])
    assert os.nice(0) == before
    rootrel.apply_system("sample")
    others = [k for a, k in world.runs if a[:2] != [SU_EXEC, "deploy-build-sample"]]
    assert others and all("preexec_fn" not in k for k in others)


def test_the_priority_step_lowers_nice_and_sets_the_idle_io_class():
    probe = ("import ctypes, os, platform, sys\n"
             "nr = {'x86_64': 252, 'aarch64': 31}.get(platform.machine())\n"      # ioprio_get
             "got = ctypes.CDLL(None, use_errno=True).syscall(nr, 1, 0) if nr else -1\n"
             "print(os.nice(0), got >> 13 if got >= 0 else 'unknown')\n")
    r = rootrel._run([sys.executable, "-I", "-c", probe], capture_output=True, text=True, timeout=30,
                     start_new_session=True, preexec_fn=rootrel._lowered_priority())
    assert r.returncode == 0, r.stderr
    nice, io_class = r.stdout.split()
    assert int(nice) >= rootrel.BUILD_NICE
    assert io_class in (str(rootrel.IOPRIO_CLASS_IDLE), "unknown")


def test_the_priority_step_survives_a_host_without_ioprio_set(monkeypatch):
    monkeypatch.setattr(rootrel.platform, "machine", lambda: "no-such-machine")
    r = rootrel._run([sys.executable, "-I", "-c", "import os; print(os.nice(0))"], capture_output=True,
                     text=True, timeout=30, start_new_session=True, preexec_fn=rootrel._lowered_priority())
    assert r.returncode == 0 and int(r.stdout) >= rootrel.BUILD_NICE


def test_migrate_and_the_sqlite_backup_keep_normal_priority(live):
    snap(live)
    rootrel.migrate("sample")
    assert live.runs and all("preexec_fn" not in k for a, k in live.runs if a[:2] != [SU_EXEC, "deploy-build-sample"])


def _snapshot_names(world):
    base = world.backups / "sample"
    return sorted(n for n in os.listdir(base) if rootrel.SNAP_RE.match(n)) if base.exists() else []


def test_first_snapshot_needs_the_fixed_floor(live, monkeypatch):
    live.backups.mkdir(mode=0o700)                         # BACKUP_DIR exists; the project's directory does not
    _fake_free(monkeypatch, {str(live.backups): rootrel.MIN_FREE_SNAPSHOT - 1})
    with pytest.raises(rootrel.RelError, match="not enough free space"):
        rootrel.snapshot("sample")
    assert not (live.backups / "sample").exists()          # not even the project's directory
    _fake_free(monkeypatch, {str(live.backups): rootrel.MIN_FREE_SNAPSHOT})
    assert snap(live)


def test_snapshot_needs_the_size_of_the_newest_one_plus_the_margin(live, monkeypatch):
    first = snap(live)
    (live.data / "big").write_bytes(b"x" * 3_000_000)
    second = snap(live)
    size = sum(f.stat().st_size for f in (live.backups / "sample" / second).rglob("*") if f.is_file())
    assert size > 3_000_000
    need = size + rootrel.SNAPSHOT_MARGIN
    asked = _fake_free(monkeypatch, {str(live.backups): need - 1})
    with pytest.raises(rootrel.RelError) as e:
        rootrel.snapshot("sample")
    assert str(live.backups / "sample") in str(e.value) and str(need) in str(e.value)
    assert "ha-deploy run sample deploy" in str(e.value)
    assert _snapshot_names(live) == [first, second]
    assert not list((live.backups / "sample").glob("*.partial"))
    _fake_free(monkeypatch, {str(live.backups): need})
    assert snap(live) not in (first, second)
    assert asked


def test_snapshot_sizing_does_not_follow_links(live, tmp_path, monkeypatch):
    first = snap(live)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "huge").write_bytes(b"y" * 2_000_000)
    newest = live.backups / "sample" / first
    os.symlink(outside, newest / "0" / "dirlink")
    os.symlink(outside / "huge", newest / "0" / "filelink")
    plain = rootrel._tree_size(str(newest))
    assert rootrel._tree_size(str(newest)) < 1_000_000 and plain > 0
    # a snapshot directory that is itself a link counts for nothing
    os.symlink(outside, live.backups / "sample" / "99999999-999999-aaaaaaa")
    assert rootrel._tree_size(str(live.backups / "sample" / "99999999-999999-aaaaaaa")) == 0
    # sized from the newest (a link): the margin alone is needed
    _fake_free(monkeypatch, {str(live.backups): rootrel.SNAPSHOT_MARGIN})
    assert snap(live)


def test_a_sha_with_a_trailing_newline_is_refused(world):
    (world.art / "request.json").write_text(json.dumps({"id": "sample", "sha": SHA + "\n"}))
    with pytest.raises(rootrel.RelError, match="sha must be 40"):
        rootrel.activate("sample")


# ---------------------------------------------------------------- a snapshot of hostile data

def test_a_snapshot_stops_before_a_sparse_file_fills_the_disk(live, monkeypatch):
    with open(live.data / "sparse", "wb") as f:
        f.truncate(rootrel.MIN_FREE_SNAPSHOT)               # costs the app nothing
    live.backups.mkdir(mode=0o700)
    _fake_free(monkeypatch, {str(live.backups): rootrel.MIN_FREE_SNAPSHOT})
    with pytest.raises(rootrel.RelError, match="free space"):
        rootrel.snapshot("sample")
    assert os.listdir(live.backups / "sample") == []


def test_a_snapshot_stops_before_a_database_fills_the_disk(live, monkeypatch):
    monkeypatch.setattr(rootrel, "MIN_FREE_SNAPSHOT", 1)
    monkeypatch.setattr(rootrel, "SNAPSHOT_RESERVE", 0, raising=False)
    for f in live.data.rglob("*"):
        if f.is_file() and not f.is_symlink() and f.suffix != ".db":
            f.unlink()
    live.backups.mkdir(mode=0o700)
    _fake_free(monkeypatch, {str(live.backups): 5000})
    with pytest.raises(rootrel.RelError, match="free space"):
        rootrel.snapshot("sample")
    assert os.listdir(live.backups / "sample") == []


def _on_backup(monkeypatch, hook):
    real = rootrel._run

    def run(argv, **kw):
        if argv[0] == SU_EXEC and argv[2] == rootrel.PYTHON:
            hook(kw["stdout"])
        return real(argv, **kw)
    monkeypatch.setattr(rootrel, "_run", run)


def test_the_database_backup_never_holds_the_snapshot_file(live, monkeypatch):
    """It runs as the app's user, so any process of that user can take its descriptors."""
    modes = []
    _on_backup(monkeypatch, lambda out: modes.append(os.fstat(out if isinstance(out, int) else out.fileno()).st_mode))
    snap(live)
    assert modes and all(stat.S_ISFIFO(m) for m in modes)


def test_a_backup_whose_output_is_kept_open_fails_on_time(live, monkeypatch):
    monkeypatch.setattr(rootrel, "PIPE_GRACE", 0.5, raising=False)
    held = []
    _on_backup(monkeypatch, lambda out: held.append(os.dup(out if isinstance(out, int) else out.fileno())))
    t0 = time.monotonic()
    try:
        with pytest.raises(rootrel.RelError, match="still holds its output"):
            rootrel.snapshot("sample")
    finally:
        for fd in held:
            os.close(fd)
    assert time.monotonic() - t0 < 5 and os.listdir(live.backups / "sample") == []


# ---------------------------------------------------------------- removing deep trees

@pytest.fixture
def few_descriptors():
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
    yield
    resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _deep(path, levels=3000):
    os.mkdir(path)
    fd = os.open(path, os.O_RDONLY)
    for _ in range(levels):
        os.mkdir("d", dir_fd=fd)
        os.close(os.open("file", os.O_CREAT | os.O_WRONLY, dir_fd=fd))
        nxt = os.open("d", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = nxt
    os.close(fd)


def test_a_very_deep_tree_is_removed(tmp_path, few_descriptors):
    keep = tmp_path / "keep"
    keep.mkdir()
    (keep / "file").write_text("x")
    _deep(tmp_path / "deep")
    os.symlink(keep, tmp_path / "deep" / "link")
    rootrel._rmtree(str(tmp_path / "deep"))
    assert sorted(os.listdir(tmp_path)) == ["keep"] and (keep / "file").exists()


def test_restore_removes_a_very_deep_tree(live, few_descriptors):
    name = snap(live)
    (live.art / "request.json").write_text(json.dumps({"id": "sample", "sha": SHA, "snapshot": name}))
    _deep(live.data / "deep")
    assert rootrel.restore("sample") == 0
    assert not (live.data / "deep").exists() and (live.data / "notes.txt").exists()


# ---------------------------------------------------------------- the init script an adoption replaces

def test_an_adoption_saves_the_init_script_it_replaces(built, capsys):
    script = built.initd / "sample"
    script.write_text("#!/sbin/openrc-run\n# the old install\n")
    rootrel.apply_system("sample")
    saved = built.backups / "sample" / "init.d" / "sample"
    assert saved.read_text() == "#!/sbin/openrc-run\n# the old install\n"
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600 and "current/app.py" in script.read_text()
    script.write_text("#!/sbin/openrc-run\n# changed by a second attempt\n")
    rootrel.apply_system("sample")                          # the first attempt holds the original
    assert "the old install" in saved.read_text()


def test_a_later_deploy_saves_no_init_script(built):
    os.symlink(f"releases/{SHA}", built.dest / "current")
    (built.initd / "sample").write_text("#!/sbin/openrc-run\n# the release before\n")
    rootrel.apply_system("sample")
    assert not (built.backups / "sample" / "init.d").exists()


# ---------------------------------------------------------------- two projects from one repository

MCP_MANIFEST = (MANIFEST.replace("sample", "sample-mcp").replace("deploy/", "deploy/mcp/"))
MCP_FILES = {"deploy/mcp/app.toml": (MCP_MANIFEST.encode(), 0o644),
             **{f"deploy/mcp/{n}": (b"#!/bin/sh\n# the sidecar's\n", 0o755)
                for n in ("build.sh", "sample-mcp.initd", "backup.sh")}}


@pytest.fixture
def pair(world):
    """`sample`, and `sample-mcp` from the same repository and commit."""
    line = (REL.replace("sample", "sample-mcp").replace("apps/app", "apps/app-mcp").replace(":8900", ":8901")
            + " manifest=deploy/mcp/app.toml")
    world.projects = registry.parse(f"{REL}\n{line}")
    art = world.state / "artifacts" / "sample-mcp"
    art.mkdir()
    world.mcp_dest, world.mcp_data = world.root / "opt/sample-mcp", world.root / "var/lib/sample-mcp"
    world.mcp_request = lambda sha=SHA, **kw: (art / "request.json").write_text(
        json.dumps({"id": "sample-mcp", "sha": sha, **kw}))
    world.source(extra=MCP_FILES)
    world.mcp_request()
    return world


def _tree(*roots):
    return {str(f): (os.lstat(f).st_mtime_ns, os.readlink(f) if f.is_symlink() else f.is_file() and f.read_bytes())
            for root in roots for f in sorted(root.rglob("*"))}


def test_each_project_is_built_from_the_manifest_its_line_names(pair):
    assert rootrel.build("sample") == rootrel.build("sample-mcp") == 0
    assert pair.exports == [("sample", SHA), ("sample-mcp", SHA)]
    assert (pair.release / ".ha-deploy/app.toml").read_text() == MANIFEST
    rel = pair.mcp_dest / "releases" / SHA
    assert (rel / ".ha-deploy/app.toml").read_text() == MCP_MANIFEST
    assert (rel / "deploy/mcp/sample-mcp.initd").exists() and not (rel / "deploy/sample.initd").exists()
    builds = [(argv[1], argv[2:], kw["env"]["HADEPLOY_OUT"]) for argv, kw in pair.runs if argv[0] == SU_EXEC]
    assert builds == [("deploy-build-sample", ["sh", "deploy/build.sh"], f"{pair.build_dir}/sample/out"),
                      ("deploy-build-sample-mcp", ["sh", "deploy/mcp/build.sh"], f"{pair.build_dir}/sample-mcp/out")]


def test_a_commit_without_the_named_manifest_is_refused_by_its_path(pair):
    pair.source()
    with pytest.raises(rootrel.RelError, match="the commit has no deploy/mcp/app.toml"):
        rootrel.build("sample-mcp")
    assert rootrel.build("sample") == 0


def test_a_sidecar_cannot_use_the_manifest_of_the_app(pair):
    pair.source(extra={**MCP_FILES, "deploy/mcp/app.toml": (MANIFEST.encode(), 0o644)})
    with pytest.raises(rootrel.RelError, match="deploy/mcp/app.toml is outside the registry pins for sample-mcp"):
        rootrel.build("sample-mcp")
    assert not _commands(pair, "su-exec")


def test_the_verbs_of_one_project_leave_the_other_alone(pair):
    for verb in (rootrel.build, rootrel.apply_system, rootrel.activate):
        assert verb("sample") == 0
    (pair.data / "notes.txt").write_text("the app's")
    assert rootrel.snapshot("sample") == 0
    places = (pair.dest, pair.data, pair.backups / "sample", pair.state / "artifacts" / "sample")
    before = _tree(*places)
    system = {f: f.read_bytes() for f in (pair.initd / "sample", pair.periodic / "daily" / "sample-backup")}

    for verb in (rootrel.build, rootrel.apply_system, rootrel.activate):
        assert verb("sample-mcp") == 0
    (pair.mcp_data / "notes.txt").write_text("before")
    assert rootrel.snapshot("sample-mcp") == 0
    name, = os.listdir(pair.backups / "sample-mcp")
    (pair.mcp_data / "notes.txt").write_text("after")
    for sha in (SHA2, SHA3, SHA2):                       # activate prunes its own releases
        pair.mcp_request(sha)
        assert rootrel.build("sample-mcp") == rootrel.activate("sample-mcp") == 0
    pair.mcp_request(SHA2, snapshot=name)
    pair.runs.clear()
    assert rootrel.restore("sample-mcp") == rootrel.migrate("sample-mcp") == 0
    assert (pair.mcp_data / "notes.txt").read_text() == "before"
    assert [argv[1:] for argv in _commands(pair, "rc-service")] == [["sample-mcp", "stop"]]
    assert _tree(*places) == before and {f: f.read_bytes() for f in system} == system
    assert sorted(os.listdir(pair.periodic / "daily")) == ["sample-backup", "sample-mcp-backup"]


def test_a_destination_or_data_directory_that_links_to_the_other_project_is_refused(pair):
    for verb in (rootrel.build, rootrel.apply_system, rootrel.activate):
        assert verb("sample") == 0
    (pair.data / "notes.txt").write_text("the app's")
    before = _tree(pair.dest, pair.data)
    pair.mcp_dest.symlink_to("sample")
    for verb in (rootrel.build, rootrel.activate):
        with pytest.raises(rootrel.RelError, match="sample-mcp is not a directory"):
            verb("sample-mcp")
    pair.mcp_dest.unlink()
    pair.mcp_data.symlink_to("sample")
    assert rootrel.build("sample-mcp") == rootrel.apply_system("sample-mcp") == 0
    with pytest.raises(OSError):
        rootrel.snapshot("sample-mcp")
    assert os.listdir(pair.backups / "sample-mcp") == []
    (pair.backups / "sample-mcp" / "20261203-100000-0123456" / "0").mkdir(parents=True)
    pair.mcp_request(snapshot="20261203-100000-0123456")
    with pytest.raises(OSError):
        rootrel.restore("sample-mcp")
    assert _tree(pair.dest, pair.data) == before


@pytest.mark.parametrize("name, target", [("deploy/mcp", "/etc"), ("deploy/mcp/app.toml", "/etc/passwd"),
                                          ("deploy/mcp", "."), ("deploy/mcp/app.toml", "../app.toml")])
def test_a_named_manifest_behind_a_link_is_refused(pair, name, target):
    pair.source()
    with tarfile.open(pair.github, "a") as t:
        ti = tarfile.TarInfo(name)
        ti.type, ti.linkname = tarfile.SYMTYPE, target
        t.addfile(ti)
    with pytest.raises((rootrel.RelError, OSError, tarfile.TarError)):
        rootrel.build("sample-mcp")
    assert not _commands(pair, "su-exec") and not (pair.mcp_dest / "releases" / SHA).exists()
