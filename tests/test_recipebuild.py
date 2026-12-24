"""Recipe-mode builds (jobs.Job.build_artifact and hadeploy/recipebuild.py), both sides together.

The checkout and git are real. doas is replaced by a call of the root verb in this process, su-exec by
running the rest of its arguments, and npm and pip by small scripts, so nothing needs root, the network,
or real users. tests/container/run.sh does the same with the real ones.
"""
import json
import os
import stat
import subprocess
import sys
import tarfile
import types

import pytest

from hadeploy import SU_EXEC, jobs, recipebuild, registry, rootctl, rootrel

NPM = '''#!/bin/sh
echo "npm $*"
echo hacked > server.js
mkdir -p node_modules/dep/.bin && echo "module" > node_modules/dep/index.js
ln -s ../index.js node_modules/dep/.bin/dep
'''
# Stands in for `python3 -m pip wheel --no-deps --no-cache-dir -w OUT SRC`.
PIP = '''#!/bin/sh
echo "pip $*"
[ -f "$8/pyproject.toml" ] || exit 9
echo wheel > "$7/sample-1.0-py3-none-any.whl"
'''


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace(tmp=tmp_path, runs=[], sweeps=[], verbs=[])
    w.state, w.scratch, w.shims = tmp_path / "state", tmp_path / "build", tmp_path / "shims"
    for d in (w.state, w.scratch, w.shims, tmp_path / "crontabs"):
        d.mkdir()
    w.src = tmp_path / "checkout"
    w.src.mkdir()
    for name, text in {"server.js": "app\n", "package.json": "{}\n", "pyproject.toml": "\n", "secret.md": "x\n",
                       "check.sh": "#!/bin/sh\nexit 0\n"}.items():
        (w.src / name).write_text(text)
    (w.src / "check.sh").chmod(0o755)
    git = ["git", "-C", str(w.src), "-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-qm", "c"], check=True)
    w.sha = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

    def shim(name, text):
        (w.shims / name).write_text(text)
        (w.shims / name).chmod(0o755)
    w.shim = shim
    shim("npm", NPM)
    shim("python3", PIP)

    me = (os.getuid(), os.getgid())
    for mod in (jobs, rootctl, rootrel):
        monkeypatch.setattr(mod, "STATE_DIR", str(w.state))
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(rootrel, "ROOT_TMP", str(tmp_path / "root-tmp"))
    monkeypatch.setattr(rootrel, "BUILD_DIR", str(w.scratch))
    monkeypatch.setattr(rootrel, "CRONTABS", str(tmp_path / "crontabs"))
    monkeypatch.setattr(rootrel, "BUILD_PATH", f"{w.shims}:{os.environ['PATH']}")
    monkeypatch.setattr(rootrel, "_ids", lambda user: me)
    monkeypatch.setattr(rootrel, "_ensure_build_user", lambda user: w.runs.append(("user", user)) or me)
    monkeypatch.setattr(rootrel, "_sweep_uid", lambda uid: w.sweeps.append(len(w.runs)) or 0)
    if os.geteuid() != 0:
        real_chown = os.chown
        monkeypatch.setattr(os, "chown", lambda path, uid, gid, **kw: real_chown(path, *me, **kw))
    real_run = rootrel._run

    def run(argv, **kw):
        assert argv[0] == SU_EXEC, argv                          # root itself runs nothing
        w.runs.append((argv[1], argv[2:], kw))
        return real_run(argv[2:], **kw)
    monkeypatch.setattr(rootrel, "_run", run)

    def project(line):
        w.p = registry.parse_line(f"x name=X src=/srv/apps/x dest=/opt/x service=x {line}", 1)
        w.p = w.p.__class__(**{**w.p.__dict__, "src": str(w.src)})
        monkeypatch.setattr(rootctl.reg, "load", lambda *a: {"x": w.p})
        monkeypatch.setattr(rootrel, "_load_projects", lambda: {"x": w.p})
        w.job = jobs.Job(w.p, "build", "t", lambda _p, _s: None)
        monkeypatch.setattr(w.job, "push", lambda: None)
        plain = w.job.run

        def job_run(argv, **kw):
            if argv[0] != jobs.DOAS:
                assert argv[0] == "git", f"deploy runs {argv}"   # and no command of the repository's
                return plain(argv, **kw)
            w.verbs.append(argv[3:])
            try:
                assert recipebuild.build("x") == 0
            except (rootrel.RelError, rootctl.PromoteError) as e:
                raise jobs.StepFailed(str(e)) from None
        monkeypatch.setattr(w.job, "run", job_run)
        return w.job

    w.project = project
    w.art = w.state / "artifacts" / "x"
    return w


def _names(path):
    with tarfile.open(path) as t:
        return sorted(m.name for m in t if not m.isdir())


def test_node_build_runs_as_the_build_user_and_ships_the_commit_with_node_modules(world):
    world.project('recipe=node files="server.js package.json"').build_artifact(world.sha)
    assert _names(world.art / "artifact.tar") == [
        "node_modules/dep/.bin/dep", "node_modules/dep/index.js", "package.json", "server.js"]
    with tarfile.open(world.art / "artifact.tar") as t:
        assert t.extractfile("server.js").read() == b"app\n"         # the commit's, not what npm made of it
        assert {(m.uid, m.gid, m.uname) for m in t if m.name.startswith("node_modules")} == {(0, 0, "root")}
    assert json.loads((world.art / "manifest.json").read_text())["sha"] == world.sha
    assert sorted(os.listdir(world.art)) == ["artifact.tar", "manifest.json"]
    assert world.verbs == [["build", "x"]] and list(world.scratch.iterdir()) == []
    assert not (world.src / "node_modules").exists()                 # the checkout is not touched
    assert world.runs[0] == ("user", "deploy-build-x")
    assert {r[0] for r in world.runs[1:]} == {"deploy-build-x"}
    npm = next(r for r in world.runs[1:] if r[1][0] == "npm")
    assert npm[1] == ["npm", "ci", "--omit=dev", "--no-audit", "--no-fund"]


def test_what_the_repository_runs_gets_a_clean_environment_and_limits(world, monkeypatch):
    monkeypatch.setenv("MQTT_PASSWORD", "x")
    world.project('recipe=copy files=server.js test="./check.sh"').build_artifact(world.sha)
    _user, argv, kw = next(r for r in world.runs[1:] if r[1][0] == "./check.sh")
    assert set(kw["env"]) == {"PATH", "HOME", "LANG", "PIP_DISABLE_PIP_VERSION_CHECK"}
    assert kw["env"]["HOME"].startswith(str(world.scratch)) and kw["cwd"].startswith(str(world.scratch))
    assert kw["stdin"] is subprocess.DEVNULL and kw["start_new_session"] and 0 < kw["timeout"] <= 900
    assert len(world.sweeps) == len(world.runs) - 1                  # after every one of them
    assert _names(world.art / "artifact.tar") == ["server.js"]


def test_a_copy_project_without_a_test_needs_no_build_user(world):
    world.project("recipe=copy files=server.js").build_artifact(world.sha)
    assert world.verbs == [] and _names(world.art / "artifact.tar") == ["server.js"]
    with pytest.raises(rootrel.RelError, match="nothing to run"):
        recipebuild.build("x")


def test_wheel_build(world):
    world.project('recipe=wheel test="./check.sh"').build_artifact(world.sha)
    assert sorted(os.listdir(world.art)) == ["manifest.json", "sample-1.0-py3-none-any.whl"]
    assert (world.art / "sample-1.0-py3-none-any.whl").read_text() == "wheel\n"
    order = [r[1][0] for r in world.runs[1:] if r[1][0] != sys.executable]
    assert order == ["./check.sh", "python3"]


def test_a_wheel_build_with_two_wheels_is_refused(world):
    world.shim("python3", PIP + 'echo two > "$7/other-1.0-py3-none-any.whl"\n')
    with pytest.raises(jobs.StepFailed, match="expected one wheel"):
        world.project("recipe=wheel").build_artifact(world.sha)


@pytest.mark.parametrize("line, shim, err", [
    ('recipe=node files=server.js', "#!/bin/sh\nexit 3\n", "npm exited 3"),
    ('recipe=node files=server.js', "#!/bin/sh\n", "npm ci produced no node_modules"),
    ('recipe=node files=server.js', "#!/bin/sh\nln -s / node_modules\n", "npm ci produced no node_modules"),
    ('recipe=copy files=server.js test="false"', None, "false exited 1"),
])
def test_a_failed_step_stops_the_build_and_leaves_nothing(world, line, shim, err):
    if shim:
        world.shim("npm", shim)
    with pytest.raises(jobs.StepFailed, match=err):
        world.project(line).build_artifact(world.sha)
    assert not (world.art / "manifest.json").exists() and not (world.art / "source.tar").exists()
    assert list(world.scratch.iterdir()) == [] and world.sweeps


def test_a_step_that_does_not_end_is_stopped(world, monkeypatch):
    monkeypatch.setattr(recipebuild, "STEP_TIMEOUT", 1)
    world.shim("npm", "#!/bin/sh\nsleep 30\n")
    with pytest.raises(jobs.StepFailed, match="npm timed out"):
        world.project("recipe=node files=server.js").build_artifact(world.sha)
    assert list(world.scratch.iterdir()) == []


def test_the_steps_share_one_time_limit_that_ends_before_deploy_stops_waiting(world, monkeypatch):
    assert recipebuild.TOTAL_TIMEOUT < jobs.RECIPE_BUILD_TIMEOUT
    monkeypatch.setattr(recipebuild, "TOTAL_TIMEOUT", 0)
    with pytest.raises(jobs.StepFailed, match="timed out"):
        world.project("recipe=node files=server.js").build_artifact(world.sha)


def test_the_output_is_limited(world, monkeypatch):
    monkeypatch.setattr(recipebuild, "MAX_OUTPUT", 200_000)
    world.shim("npm", "#!/bin/sh\nmkdir node_modules && head -c 400000 /dev/zero > node_modules/big\n")
    with pytest.raises(jobs.StepFailed, match="collecting the output"):
        world.project("recipe=node files=server.js").build_artifact(world.sha)


def _by_hand(world):
    world.project("recipe=node files=server.js")
    world.art.mkdir(parents=True)
    subprocess.run(["git", "-C", str(world.src), "archive", "-o", str(world.art / "source.tar"), world.sha], check=True)


def test_what_deploy_plants_is_not_followed(world):
    _by_hand(world)
    victim = world.tmp / "victim"
    victim.write_text("root's\n")
    (world.art / "built.tar").symlink_to(victim)
    assert recipebuild.build("x") == 0
    assert victim.read_text() == "root's\n"
    st = os.lstat(world.art / "built.tar")
    assert stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600

    (world.art / "source.tar").unlink()
    (world.art / "source.tar").symlink_to(victim)
    with pytest.raises((rootrel.RelError, OSError)):
        recipebuild.build("x")


def test_a_linked_artifact_directory_is_refused(world):
    _by_hand(world)
    away = world.tmp / "away"
    world.art.rename(away)
    world.art.symlink_to(away)
    with pytest.raises((rootrel.RelError, rootctl.PromoteError, OSError)):
        recipebuild.build("x")
    assert not (away / "built.tar").exists()


def test_source_that_leaves_the_scratch_is_refused(world):
    _by_hand(world)
    with tarfile.open(world.art / "source.tar", "w") as t:
        ti = tarfile.TarInfo("../../escaped")
        t.addfile(ti)
    with pytest.raises(rootrel.RelError, match="unpacking the source"):
        recipebuild.build("x")
    assert not (world.tmp / "escaped").exists() and list(world.scratch.iterdir()) == []


def test_doas_lets_deploy_build_only_what_needs_it():
    lines = {i: registry.parse_line(f"{i} name=X src=/srv/apps/{i} dest=/opt/{i} service={i} {rest}", 1) for i, rest in {
        "plain": "recipe=copy files=a", "tested": "recipe=copy files=a test=true",
        "node": "recipe=node files=a", "wheel": "recipe=wheel"}.items()}
    text = rootctl.doas_rules(lines)
    assert [i for i in lines if f"ha-deploy-root args build {i}\n" in text] == ["tested", "node", "wheel"]
    assert all(f"ha-deploy-root args promote {i}\n" in text for i in lines)


def test_the_root_helper_picks_the_build_for_the_mode(world, monkeypatch):
    monkeypatch.setattr(rootctl.os, "geteuid", lambda: 0)
    monkeypatch.setattr(rootctl.os, "umask", lambda m: 0)
    monkeypatch.setattr(rootrel, "build", lambda pid: 40)
    monkeypatch.setattr(recipebuild, "build", lambda pid: 41)
    world.project("recipe=node files=server.js")
    assert rootctl.main(["build", "x"]) == 41
    rel = registry.parse_line("x name=X mode=release repo=example/x src=/srv/apps/x dest=/opt/x service=x user=x "
                              "health=http://127.0.0.1:1/healthz", 1)
    monkeypatch.setattr(rootrel, "_load_projects", lambda: {"x": rel})
    assert rootctl.main(["build", "x"]) == 40
