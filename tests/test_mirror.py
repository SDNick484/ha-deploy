"""Root's own copy of a release-mode repo (hadeploy/mirror.py), against real git repositories.

`run` stands in for rootrel._run: it checks that every command is git as the fetch user, and runs it
as us with a system gitconfig that sends GitHub's URL to a local repository. A host's root can do the
same in /etc/gitconfig, and the container rehearsal does."""
import base64
import hashlib
import os
import subprocess
import tarfile
import types

import pytest

from hadeploy import SU_EXEC, mirror, registry

LINE = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
        'service=sample user=sample health=http://127.0.0.1:8900/healthz')


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = types.SimpleNamespace(tmp=tmp_path, calls=[], fail=[], sleeps=[], seen_auth=[])
    w.fetch_dir = tmp_path / "fetch"
    w.fetch_dir.mkdir()
    monkeypatch.setattr(mirror, "FETCH_DIR", str(w.fetch_dir))
    monkeypatch.setattr(mirror, "time", types.SimpleNamespace(sleep=w.sleeps.append))
    w.origin = tmp_path / "origin"
    w.p = registry.parse_line(LINE, 1)
    w.key = tmp_path / "key"
    w.private = types.SimpleNamespace(**{**{f: getattr(w.p, f) for f in ("id", "repo", "branch")},
                                         "ssh_key": str(w.key)})
    conf = tmp_path / "gitconfig"
    conf.write_text(f'[url "file://{w.origin}"]\n\tinsteadOf = https://github.com/example/app.git\n'
                    f'\tinsteadOf = ssh://git@github.com/example/app.git\n[safe]\n\tdirectory = *\n')

    def git(*args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
        return subprocess.run(["git", "-C", str(w.origin), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                              check=True, capture_output=True, text=True, env=env).stdout.strip()

    def commit(text):
        (w.origin / "app.py").write_text(text)
        git("add", "-A")
        git("commit", "-qm", text)
        return git("rev-parse", "HEAD")

    def run(argv, **kw):
        assert argv[:3] == [SU_EXEC, "deploy-fetch", mirror.GIT]
        w.calls.append((argv[3:], kw))
        if "fetch" in argv:
            auth = w.fetch_dir / "sample.auth"
            w.seen_auth.append({n: ((auth / n).read_text(), (auth / n).stat().st_mode & 0o777)
                                for n in os.listdir(auth)} if auth.exists() else None)
            if w.fail:
                return subprocess.CompletedProcess(argv, w.fail.pop())
        return subprocess.run(["git", *argv[3:]], **{**kw, "env": {**kw["env"], "GIT_CONFIG_SYSTEM": str(conf)}})

    def export(sha, p=None):
        out = tmp_path / "source.tar"
        out.unlink(missing_ok=True)
        mirror.export(p or w.p, sha, str(out), run=run, ids=lambda user: (os.getuid(), os.getgid()))
        with tarfile.open(out) as t:
            return t.extractfile("app.py").read().decode()

    w.origin.mkdir()
    git("init", "-q", "-b", "main")
    w.git, w.commit, w.export = git, commit, export
    w.a, w.b = commit("a"), commit("b")
    return w


def test_exports_the_tip_and_any_earlier_commit_of_the_branch(world):
    assert world.export(world.b) == "b"
    assert world.export(world.a) == "a"
    assert world.export(world.commit("c")) == "c"          # fetched into the mirror that is there


def test_only_the_pinned_repository_is_asked(world):
    world.export(world.b)
    fetch = next(argv for argv, _ in world.calls if "fetch" in argv)
    assert "https://github.com/example/app.git" in fetch
    assert "+refs/heads/main:refs/deploy/head" in fetch


def test_a_commit_that_is_not_on_the_branch_is_refused(world):
    world.git("checkout", "-q", "-b", "topic")
    topic = world.commit("topic")
    world.git("update-ref", "refs/pull/1/head", topic)
    for sha in (topic, "0" * 40, world.git("rev-parse", "main^{tree}")):
        with pytest.raises(mirror.MirrorError, match="not on main of example/app"):
            world.export(sha)


def test_a_commit_that_was_removed_from_the_branch_is_refused(world):
    world.export(world.b)
    world.git("reset", "-q", "--hard", world.a)
    with pytest.raises(mirror.MirrorError, match="not on main"):
        world.export(world.b)
    assert world.export(world.a) == "a"


def test_another_pinned_branch_may_replace_the_first(world):
    world.export(world.b)
    world.git("branch", "-m", "main", "main/next")          # git cannot hold main and main/next at once
    p = registry.parse_line(LINE + " branch=main/next", 1)
    assert world.export(world.b, p) == "b"


def test_git_gets_a_fixed_environment_and_limits(world, monkeypatch):
    monkeypatch.setenv("GIT_DIR", "/nowhere")
    monkeypatch.setenv("LD_PRELOAD", "x.so")
    world.export(world.b)
    for argv, kw in world.calls:
        assert set(kw["env"]) <= {"PATH", "HOME", "LANG", "GIT_TERMINAL_PROMPT", "GIT_CONFIG_GLOBAL", "GIT_SSH_COMMAND"}
        assert kw["env"]["GIT_CONFIG_GLOBAL"] == "/dev/null" and kw["cwd"] == "/"
        assert kw["timeout"] > 0 and kw["start_new_session"] and kw["stdin"] == subprocess.DEVNULL


def test_a_failed_fetch_is_tried_again_and_then_reported(world):
    world.fail[:] = [128, 128]
    assert world.export(world.b) == "b" and len(world.sleeps) == 2
    world.fail[:] = [128] * 10
    with pytest.raises(mirror.MirrorError, match="ssh_key="):       # what a private repo without a key needs
        world.export(world.b)
    assert len(world.sleeps) == 4


def test_a_command_that_takes_too_long_is_an_error(world):
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    with pytest.raises(mirror.MirrorError, match="timed out"):
        mirror.export(world.p, world.b, str(world.tmp / "x.tar"), run=slow, ids=lambda u: (os.getuid(), os.getgid()))


def test_a_missing_fetch_user_says_to_run_the_installer(world):
    def ids(user):
        raise KeyError(user)
    with pytest.raises(mirror.MirrorError, match="install.sh"):
        mirror.export(world.p, world.b, str(world.tmp / "x.tar"), run=None, ids=ids)


def test_a_private_repository_uses_the_key_and_only_github_host_keys(world):
    world.key.write_text("the key")
    assert world.export(world.b, world.private) == "b"
    files = world.seen_auth[0]
    assert files["key"] == ("the key", 0o600)
    hosts = files["known_hosts"][0].splitlines()
    assert len(hosts) == 3 and all(h.startswith("github.com ") for h in hosts)
    argv, kw = next(c for c in world.calls if "fetch" in c[0])
    assert "ssh://git@github.com/example/app.git" in argv
    ssh = kw["env"]["GIT_SSH_COMMAND"]
    auth = f"{world.fetch_dir}/sample.auth"
    for opt in (f"-i {auth}/key", f"UserKnownHostsFile={auth}/known_hosts", "GlobalKnownHostsFile=/dev/null",
                "StrictHostKeyChecking=yes", "BatchMode=yes", "IdentitiesOnly=yes", "-F /dev/null"):
        assert opt in ssh
    assert not os.path.exists(auth)


def test_the_key_copy_is_removed_when_the_fetch_fails(world):
    world.key.write_text("the key")
    world.fail[:] = [128] * 10
    with pytest.raises(mirror.MirrorError):
        world.export(world.b, world.private)
    assert os.listdir(world.fetch_dir) == ["sample.git"]


def test_the_host_keys_have_the_fingerprints_github_publishes():
    # https://docs.github.com/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
    got = {}
    for line in mirror.known_hosts().splitlines():
        host, kind, key = line.split(" ")
        assert host == "github.com"
        got[kind] = base64.b64encode(hashlib.sha256(base64.b64decode(key, validate=True)).digest()).decode().rstrip("=")
    assert got == {"ssh-ed25519": "+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU",
                   "ecdsa-sha2-nistp256": "p2QAMXNIC1TJYWeIOttrVc98/R1BUFWu3/LiyKgUfQM",
                   "ssh-rsa": "uNiVztksCsDhcc0u9e8BujQXVUpKZIDTMczCvj3tD2s"}


def test_a_key_that_is_a_link_is_refused(world):
    (world.tmp / "shadow").write_text("secret")
    world.key.symlink_to(world.tmp / "shadow")
    with pytest.raises(mirror.MirrorError, match="ssh_key"):
        world.export(world.b, world.private)
    assert "sample.auth" not in os.listdir(world.fetch_dir)


def test_the_mirror_is_private_to_the_fetch_user(world):
    world.export(world.b)
    assert (world.fetch_dir / "sample.git").stat().st_mode & 0o777 == 0o700
