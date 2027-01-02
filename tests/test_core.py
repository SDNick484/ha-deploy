import dataclasses
import json
import os
import re
import shlex
import signal
import subprocess
import tarfile
import threading
import time
import types

import pytest

from hadeploy import cli, discovery, guard, jobs, registry, rootctl
from hadeploy.validate import Command, HoldCommand, Rejection, is_hold_topic, validate, validate_hold

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "conf", "projects.conf.example")
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "projects.conf")


@pytest.fixture
def projects():
    with open(FIXTURE, encoding="utf-8") as f:
        return registry.parse(f.read())


# ---------------------------------------------------------------- registry

def test_shipped_example_has_no_live_project_and_every_example_line_parses():
    # install.sh copies the example to /etc/ha-deploy/projects.conf on a first install, so it must
    # not hand a new host projects it does not have.
    with open(EXAMPLE, encoding="utf-8") as f:
        text = f.read()
    assert registry.parse(text) == {}
    examples = [l[1:] for l in text.splitlines() if re.match(r"#[a-z0-9-]+ +name=", l)]
    parsed = registry.parse("\n".join(examples))
    assert {p.recipe for p in parsed.values() if p.mode == "recipe"} == {"copy", "node", "wheel"}
    assert [p.id for p in parsed.values() if p.mode == "release"] == ["sample", "sample-mcp"]
    assert parsed["sample-mcp"].repo == parsed["sample"].repo
    assert parsed["sample-mcp"].manifest == "deploy/mcp/app.toml"
    assert [(p.id, p.compose) for p in parsed.values() if p.mode == "compose"] == [("box", "/opt/box/compose.yaml")]
    assert parsed["private-app"].ssh_key == "/etc/ha-deploy/keys/private-app"


def test_example_registry_parses(projects):
    assert len(projects) == 14
    p = projects["dinner-log"]
    assert p.oid == "dinner_log" and p.services == ("dinner-log",) and p.files == ("app.py", "templates", "static")
    assert projects["mcp-harmony"].venv == "/opt/mcp-server-harmony/venv"
    assert projects["wishlist"].ssh_key == "/etc/ha-deploy/keys/family-wishlist"


def test_example_registry_steam_projects(projects):
    # backlog-triage ships three modules the registry used to forget
    assert {"backlog_query.py", "ask.py", "access_jwt.py"} <= set(projects["backlog-triage"].files)
    assert projects["wishlist-deals"].health == "http://127.0.0.1:8485/healthz"
    m = projects["mcp-steam-backlog"]          # live, so no longer commented out
    assert m.recipe == "wheel" and m.health == "http://192.0.2.10:8486/healthz"


def test_example_registry_files_and_noship_are_consistent(projects):
    for p in projects.values():
        assert len(set(p.files)) == len(p.files), p.id
        assert not set(p.files) & set(p.noship), p.id


def test_registry_noship_parses():
    p = registry.parse('x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x '
                       'files="a.py" noship="b.py c.py"')["x"]
    assert p.noship == ("b.py", "c.py") and p.files == ("a.py",)
    q = registry.parse("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py")["x"]
    assert q.noship == ()


@pytest.mark.parametrize("line,msg", [
    ("x name=X recipe=copy src=/etc/x dest=/opt/x service=x files=a", "src=/etc/x"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/../etc service=x files=a", "normalised"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x/y service=x files=a", "/opt/<name>"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x", "needs files"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service='x y' files=a", "bad service"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=../a", "top-level"),
    ("x name=X recipe=shell src=/srv/apps/x dest=/opt/x service=x", "recipe must"),
    ("x name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x venv=/usr/lib", "venv="),
    ("x name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x ssh_key=/root/.ssh/id_rsa", "ssh_key"),
    ("X! name=X", "bad project id"),
    ("x name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x evil=1", "unknown key"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a noship=../b", "noship entries"),
    ("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py noship=a.py", "both files= and noship="),
    ("heartbeat name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x", "reserved"),
    ("registry name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x", "reserved"),
    ("self name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x", "reserved"),
])
def test_registry_rejects(line, msg):
    with pytest.raises(registry.RegistryError, match=msg):
        registry.parse(line)


def test_registry_duplicate_dest():
    text = ("a name=A recipe=wheel src=/srv/apps/a dest=/opt/a service=a\n"
            "b name=B recipe=wheel src=/srv/apps/b dest=/opt/a service=b\n")
    with pytest.raises(registry.RegistryError, match="already used"):
        registry.parse(text)


# ---------------------------------------------------------------- registry: release mode

REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz checks="test (3.12),container"')


def test_release_mode_parses():
    p = registry.parse_line(REL, 1)
    assert (p.mode, p.repo, p.user) == ("release", "example/app", "sample")
    assert p.data == ("/var/lib/sample",) and p.checks == ("test (3.12)", "container")
    assert p.services == ("sample",) and p.dest == "/opt/sample" and p.health == "http://127.0.0.1:8900/healthz"


def test_release_mode_optional_keys():
    p = registry.parse_line(REL.replace(' checks="test (3.12),container"', "")
                            + " data=/var/lib/sample,/var/lib/sample-extra", 1)
    assert p.checks == () and p.data == ("/var/lib/sample", "/var/lib/sample-extra")
    q = registry.parse_line(REL.replace("dest=/opt/sample", "dest=/opt/other"), 1)
    assert q.data == ("/var/lib/other",)          # the default follows the basename of dest


@pytest.mark.parametrize("edit, msg", [
    (("repo=example/app", ""), "missing repo"),
    (("repo=example/app", "repo=example"), "repo"),
    (("repo=example/app", "repo=a/b/c"), "repo"),
    (("repo=example/app", "repo=-x/y;z"), "repo"),
    (("user=sample", ""), "missing user"),
    (("user=sample", "user=root"), "user"),
    (("user=sample", "user=deploy"), "user"),
    (("user=sample", "user=deploy-build-other"), "user"),
    (("user=sample", "user=Bad"), "user"),
    (("mode=release", "mode=release recipe=copy"), "recipe"),
    (("mode=release", "mode=release files=app.py"), "files"),
    (("mode=release", "mode=release venv=/opt/sample/venv"), "venv"),
    (("mode=release", "mode=release db_dir=/var/lib/sample"), "db_dir"),
    (("mode=release", "mode=bogus"), "mode"),
    (("health=http://127.0.0.1:8900/healthz", ""), "missing health"),
    (("dest=/opt/sample", "dest=/opt/sample data=/etc/x"), "/var/lib/"),
    (("dest=/opt/sample", "dest=/opt/sample data=/var/lib/../etc"), "normalised"),
    (("dest=/opt/sample", "dest=/opt/sample data=var/lib/x"), "absolute"),
])
def test_release_mode_rejects(edit, msg):
    with pytest.raises(registry.RegistryError, match=msg):
        registry.parse_line(REL.replace(*edit), 1)


@pytest.mark.parametrize("extra", ["repo=example/app", "user=sample", "data=/var/lib/x", 'checks="a,b"',
                                   "manifest=deploy/mcp/app.toml"])
def test_release_keys_are_refused_in_recipe_mode(extra):
    line = f"x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py {extra}"
    with pytest.raises(registry.RegistryError, match=extra.split("=")[0]):
        registry.parse_line(line, 1)


def test_recipe_is_required_unless_release():
    with pytest.raises(registry.RegistryError, match="missing recipe"):
        registry.parse_line("x name=X src=/srv/apps/x dest=/opt/x service=x files=a.py", 1)
    with pytest.raises(registry.RegistryError, match="mode must be"):
        registry.parse_line("x name=X mode=bogus recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)


def test_recipe_lines_are_unchanged(projects):
    for p in projects.values():
        assert p.mode == "recipe" and p.recipe in registry.RECIPES, p.id
        assert (p.repo, p.user, p.data, p.checks) == (None, None, (), ()), p.id
    explicit = registry.parse_line("x name=X mode=recipe recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a.py", 1)
    assert explicit.mode == "recipe"


def test_example_release_line_parses_when_uncommented():
    with open(EXAMPLE, encoding="utf-8") as f:
        lines = [l[1:] for l in f.read().splitlines() if l.startswith("#sample ")]
    assert len(lines) == 1
    p = registry.parse_line(lines[0], 1)
    assert p.mode == "release" and p.repo and p.user and p.health


# ---------------------------------------------------------------- registry: two projects from one repository

MCP = ('sample-mcp name="Sample MCP" mode=release repo=example/app manifest=deploy/mcp/app.toml src=/srv/apps/app-mcp '
       'dest=/opt/sample-mcp service=sample-mcp user=sample-mcp health=http://127.0.0.1:8901/healthz')
OTHER = MCP.replace("repo=example/app", "repo=example/other")
RECIPE = ("plain name=Plain recipe=copy src=/srv/apps/plain dest=/opt/plain service=plain files=a.py "
          "db_dir=/var/lib/plain health=http://127.0.0.1:8902/")


def test_the_manifest_key_defaults_to_deploy_app_toml():
    assert registry.parse_line(REL, 1).manifest == "deploy/app.toml"
    assert registry.parse_line(REL + " manifest=deploy/app.toml", 1) == registry.parse_line(REL, 1)
    assert registry.parse_line(MCP, 1).manifest == "deploy/mcp/app.toml"
    assert registry.parse_line(RECIPE, 1).manifest == ""


@pytest.mark.parametrize("path", ["", "/etc/app.toml", "../app.toml", "deploy/../app.toml", "./deploy/app.toml", ".",
                                  "deploy//app.toml", "deploy/app.toml/", "deploy/./app.toml"])
def test_a_manifest_path_outside_the_repo_or_not_normalised_is_refused(path):
    with pytest.raises(registry.RegistryError, match=r"line 7 \(sample\): manifest"):
        registry.parse_line(f'{REL} "manifest={path}"', 7)


def test_two_projects_share_a_repository_when_nothing_else_is_shared():
    for lines in ((REL, MCP, RECIPE), (MCP, RECIPE, REL)):
        projects = registry.parse("\n".join(lines))
        assert projects["sample"].repo == projects["sample-mcp"].repo == "example/app"
    key = " ssh_key=/etc/ha-deploy/keys/app"         # GitHub takes a deploy key for one repository, so both use it
    assert len(registry.parse(f"{REL}{key}\n{MCP}{key}")) == 2


@pytest.mark.parametrize("old, new, named", [
    ("dest=/opt/sample-mcp", "dest=/opt/sample data=/var/lib/sample-mcp", "dest /opt/sample"),
    ("dest=/opt/sample-mcp", "dest=/opt/sample/ data=/var/lib/sample-mcp", "dest /opt/sample"),
    ("user=sample-mcp", "user=sample", "user sample"),
    ("service=sample-mcp", "service=sample", "service sample"),
    ("service=sample-mcp", "service=sample-mcp,sample", "service sample"),
    ("service=sample-mcp", "service=sample.mcp", "service sample.mcp and sample, which both read /etc/conf.d/sample"),
    ("src=/srv/apps/app-mcp", "src=/srv/apps/app", "src /srv/apps/app"),
    ("src=/srv/apps/app-mcp", "src=/srv/apps/app/", "src /srv/apps/app"),
    ("src=/srv/apps/app-mcp", "src=/srv/apps/app/mcp", "one inside the other"),
    ("user=", "data=/var/lib/sample user=", "data /var/lib/sample"),
    ("user=", "data=/var/lib/sample/ user=", "data /var/lib/sample"),
    ("user=", "data=/var/lib/sample-mcp,/var/lib/sample/mcp user=", "one inside the other"),
    (":8901/", ":8900/", "health http://127.0.0.1:8900/healthz"),
    ("127.0.0.1:8901/", "localhost:8900/", "health http://localhost:8900/healthz and http://127.0.0.1:8900/"),
])
@pytest.mark.parametrize("manifest", ["manifest=deploy/mcp/app.toml ", ""])
@pytest.mark.parametrize("repo", ["example/app", "Example/APP", "example/app.git"])
def test_two_projects_of_one_repository_share_nothing_else(old, new, named, manifest, repo):
    assert old in MCP
    mcp = (MCP.replace(old, new).replace("manifest=deploy/mcp/app.toml ", manifest)
           .replace("repo=example/app", f"repo={repo}"))
    for lines in ((REL, mcp), (mcp, REL)):           # whichever comes first
        with pytest.raises(registry.RegistryError, match=r"^line 2: sample(-mcp)? and sample(-mcp)? must be") as e:
            registry.parse("\n".join(lines))
        assert lines[0] is mcp or named in str(e.value)


@pytest.mark.parametrize("old, new", [
    ("src=/srv/apps/app-mcp", "src=/srv/apps/../apps/app"), ("src=/srv/apps/app-mcp", "src=/srv/apps//app"),
    ("src=/srv/apps/app-mcp", "src=/srv/apps/./app"), ("user=", "data=/var/lib/x/../sample user="),
    ("user=", "data=/var/lib//sample user="), ("dest=/opt/sample-mcp", "dest=/opt/x/../sample"),
    ("dest=/opt/sample-mcp", "dest=/opt/sample/mcp"), ("dest=/opt/sample-mcp", "dest=//opt/sample"),
    ("service=sample-mcp", "service=Sample"), ("service=sample-mcp", '"service= sample"'),
    ("service=sample-mcp", "service=./sample"), ("user=sample-mcp", "user=Sample"),
    ("user=sample-mcp", "user=deploy-build-sample"),
])
def test_another_spelling_of_a_pinned_value_is_refused_on_its_own_line(old, new):
    with pytest.raises(registry.RegistryError):
        registry.parse_line(MCP.replace(old, new), 1)


def test_a_line_with_its_own_manifest_shares_nothing_with_any_project():
    assert len(registry.parse(f"{RECIPE}\n{OTHER}\n{REL}")) == 3
    for old, new in (("service=sample-mcp", "service=sample-mcp,plain"), ("src=/srv/apps/app-mcp", "src=/srv/apps/plain"),
                     ("user=", "data=/var/lib/plain/mcp user="), (":8901/healthz", ":8902")):
        with pytest.raises(registry.RegistryError, match="sample-mcp and plain must be separate"):
            registry.parse(f"{RECIPE}\n{OTHER.replace(old, new)}")


def test_projects_of_different_repositories_may_still_share_what_they_did():
    other = ('other name="Other" mode=release repo=example/other src=/srv/apps/app dest=/opt/other service=sample '
             'user=sample data=/var/lib/sample/other health=http://127.0.0.1:8900/healthz')
    plain = "plain name=Plain recipe=copy src=/srv/apps/app dest=/opt/plain service=sample files=a.py db_dir=/var/lib/sample"
    for last in ("", MCP):                           # and a sidecar beside them does not change that
        assert len(registry.parse("\n".join((REL, other, plain, last)))) == 3 + bool(last)


def test_check_warns_when_two_checkouts_are_one_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1)))
    env = {"MQTT_HOST": "127.0.0.1", "MQTT_USER": "u", "MQTT_PASSWORD": "p"}
    (tmp_path / "app").mkdir()
    (tmp_path / "app-mcp").symlink_to("app")
    projects = {p.id: dataclasses.replace(p, src=str(tmp_path / os.path.basename(p.src)))
                for p in registry.parse(f"{REL}\n{MCP}").values()}
    assert cli.cmd_check(projects, env) == 0
    assert f"WARNING sample-mcp: {tmp_path}/app-mcp is the same directory as {tmp_path}/app" in capsys.readouterr().out
    (tmp_path / "app-mcp").unlink()
    cli.cmd_check(projects, env)
    assert "same directory" not in capsys.readouterr().out


# ---------------------------------------------------------------- validation

def _msg(action="deploy", age=0.0, **extra):
    d = {"action": action, "request_id": "ha-1-123456", "ts": time.time() - age}
    d.update(extra)
    return json.dumps(d).encode()


def test_valid_command(projects):
    r = validate("homelab/deploy/cookbooks/set", _msg(), False, projects, time.time())
    assert isinstance(r, Command) and r.project == "cookbooks" and r.action == "deploy"


@pytest.mark.parametrize("topic,payload,retain,reason", [
    ("homelab/deploy/nope/set", _msg(), False, "unknown project"),
    ("homelab/deploy/cookbooks/set", _msg(), True, "retained"),
    ("homelab/deploy/cookbooks/set", _msg(age=31), False, "stale"),
    ("homelab/deploy/cookbooks/set", _msg(age=-60), False, "future"),
    ("homelab/deploy/cookbooks/set", _msg(action="rm -rf"), False, "unknown action"),
    ("homelab/deploy/cookbooks/set", b"not json", False, "malformed"),
    ("homelab/deploy/cookbooks/set", b"[1,2]", False, "not a JSON object"),
    ("homelab/deploy/cookbooks/set", json.dumps({"action": "pull", "ts": time.time()}).encode(), False, "request_id"),
    ("homelab/deploy/cookbooks/set", json.dumps({"action": "pull", "request_id": "x", "ts": True}).encode(), False, "ts"),
    ("homelab/deploy/cookbooks/set", _msg(request_id="a b;c"), False, "request_id"),
    ("homelab/deploy/cookbooks/set", b"{" + b" " * 2000 + b"}", False, "too large"),
    ("homelab/deploy/a/b/set", _msg(), False, "unexpected topic"),
])
def test_rejections(projects, topic, payload, retain, reason):
    r = validate(topic, payload, retain, projects, time.time())
    assert isinstance(r, Rejection) and reason in r.reason


def test_retained_unknown_project_has_no_project(projects):
    r = validate("homelab/deploy/nope/set", _msg(), True, projects, time.time())
    assert isinstance(r, Rejection) and r.project is None


@pytest.mark.parametrize("payload, on", [(b"ON", True), (b"OFF", False)])
def test_hold_command_validation_accepts_on_and_off(payload, on):
    projects = {"sample": _release_project()}
    r = validate_hold("homelab/deploy/sample/hold/set", payload, False, projects)
    assert r == HoldCommand("sample", on)


@pytest.mark.parametrize("topic, payload, retain, project, reason", [
    ("homelab/deploy/sample/hold/set", b"ON", True, "sample", "retained"),
    ("homelab/deploy/sample/hold/set", b"OFF", True, "sample", "retained"),
    ("homelab/deploy/sample/hold/set", b"on", False, "sample", "ON or OFF"),
    ("homelab/deploy/sample/hold/set", b"true", False, "sample", "ON or OFF"),
    ("homelab/deploy/sample/hold/set", b"ON ", False, "sample", "ON or OFF"),
    ("homelab/deploy/sample/hold/set", b"", False, "sample", "ON or OFF"),
    ("homelab/deploy/sample/hold/set", b'{"action":"deploy"}', False, "sample", "ON or OFF"),
    ("homelab/deploy/sample/hold/set", b"ON" * 600, False, "sample", "too large"),
    ("homelab/deploy/ghost/hold/set", b"ON", False, None, "unknown project"),
    ("homelab/deploy/ghost/hold/set", b"ON", True, None, "retained"),
    ("homelab/deploy/plain/hold/set", b"ON", False, "plain", "release-mode"),
    ("homelab/deploy/sample/hold/state", b"ON", False, None, "unexpected topic"),
    ("homelab/deploy/sample/set", b"ON", False, None, "unexpected topic"),
    ("homelab/deploy/a/b/hold/set", b"ON", False, None, "unexpected topic"),
    ("homelab/deploy//hold/set", b"ON", False, None, "unexpected topic"),
    ("other/sample/hold/set", b"ON", False, None, "unexpected topic"),
])
def test_hold_command_validation(topic, payload, retain, project, reason):
    projects = {"sample": _release_project(),
                "plain": registry.parse_line("plain name=Plain src=/srv/apps/p recipe=copy files=a "
                                             "service=p dest=/opt/p", 1)}
    r = validate_hold(topic, payload, retain, projects)
    assert isinstance(r, Rejection) and reason in r.reason and r.project == project


def test_hold_topics_are_not_commands_and_commands_are_not_hold_topics():
    projects = {"sample": _release_project()}
    r = validate("homelab/deploy/sample/hold/set", _msg(), False, projects, time.time())
    assert isinstance(r, Rejection) and "unexpected topic" in r.reason
    assert is_hold_topic("homelab/deploy/sample/hold/set", "homelab/deploy") is True
    assert is_hold_topic("homelab/deploy/sample/set", "homelab/deploy") is False


# ---------------------------------------------------------------- guard

def _none(_):
    return None


def test_guard_code_only_change_passes():
    assert guard.check("copy", ["app.py", "static/x.css", "tests/t.py"], _none, _none) == []


def test_guard_flags_installer_and_requirements():
    r = guard.check("copy", ["installer/build.sh", "requirements.txt", "requirements-dev.txt", "ops/app-health"],
                    _none, _none)
    assert len(r) == 3 and not any("requirements-dev" in x for x in r)


def test_guard_pyproject_version_bump_ok_dependency_change_blocked():
    old = '[project]\nname="x"\nversion="1"\ndependencies=["a"]\n'
    bump = '[project]\nname="x"\nversion="2"\ndependencies=["a"]\n'
    dep = '[project]\nname="x"\nversion="2"\ndependencies=["a","b"]\n'
    assert guard.check("wheel", ["pyproject.toml"], lambda _: old, lambda _: bump) == []
    assert guard.check("wheel", ["pyproject.toml"], lambda _: old, lambda _: dep)


def test_guard_node_lockfile_ok_engines_blocked():
    a = json.dumps({"dependencies": {"x": "1"}, "engines": {"node": ">=22"}})
    b = json.dumps({"dependencies": {"x": "2"}, "engines": {"node": ">=22"}})
    c = json.dumps({"dependencies": {"x": "2"}, "engines": {"node": ">=24"}})
    assert guard.check("node", ["package-lock.json", "package.json"], lambda _: a, lambda _: b) == []
    assert guard.check("node", ["package.json"], lambda _: a, lambda _: c)
    assert guard.check("copy", ["package-lock.json"], lambda _: a, lambda _: b)


def test_guard_extra_paths():
    assert guard.check("copy", ["schema/1.sql"], _none, _none, extra=("schema/",))


# ---------------------------------------------------------------- guard: registry coverage

@pytest.mark.parametrize("name", ["app.py", "x.js", "y.mjs", "page.html", "run-export.sh",
                                  "templates", "static", "src", "public"])
def test_is_shippable(name):
    assert guard.is_shippable(name)


@pytest.mark.parametrize("name", ["tests", "docs", ".github", "README.md", "README", "LICENSE",
                                  "LICENSE.txt", "readme.html", "notes.txt", "requirements.txt",
                                  ".env.example", "ops", "scripts", "seed.json"])
def test_is_not_shippable(name):
    assert not guard.is_shippable(name)


def test_unshipped_respects_files_and_noship():
    names = ["app.py", "ask.py", "run-export.sh", "tests", "README.md", "static", "notes.txt"]
    assert guard.unshipped(names, files=("app.py",)) == ["ask.py", "run-export.sh", "static"]
    assert guard.unshipped(names, files=("app.py", "static"), noship=("run-export.sh",)) == ["ask.py"]
    assert guard.unshipped(["tests", "README.md"], files=()) == []


def _repo(tmp_path, name="repo"):
    path = tmp_path / name
    path.mkdir()
    sh = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    sh("git", "init", "-q", "-b", "main")

    def commit(files, msg="c", delete=()):
        for rel, text in files.items():
            f = path / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        for rel in delete:
            (path / rel).unlink()
        sh("git", "add", "-A")
        sh("git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", msg)
        return sh("git", "rev-parse", "HEAD")
    return path, commit


def _steam_project(path, *, recipe="copy", files=("steam_backlog_export.py", "backlog_server.py",
                                                  "run-export.sh", "backlog.html"), noship=()):
    return registry.Project(id="backlog-triage", name="Backlog Triage", src=str(path), recipe=recipe,
                            services=("backlog-triage",), dest="/opt/steam-backlog-triage",
                            files=tuple(files), noship=tuple(noship))


# the repo from the bug report: shipped modules the registry forgot
STEAM_V1 = {
    "steam_backlog_export.py": "1\n", "backlog_server.py": "1\n", "backlog.html": "1\n",
    "run-export.sh": "1\n", "backlog_query.py": "1\n", "ask.py": "1\n", "access_jwt.py": "1\n",
    "README.md": "1\n", "LICENSE": "1\n", "tests/test_x.py": "1\n", "docs/a.md": "1\n",
    ".github/ci.yml": "1\n", "notes.txt": "1\n",
}


def _check(monkeypatch, tmp_path, p, old, new):
    """Run the real Job.check_guard against a real git checkout."""
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    logged = []
    stub = types.SimpleNamespace(p=p, log=logged.append)
    jobs.Job.check_guard(stub, old, new)
    return logged


@pytest.mark.parametrize("recipe", ["copy", "node"])
def test_guard_fails_on_changed_module_missing_from_files(monkeypatch, tmp_path, recipe):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_query.py": "2\n"})
    p = _steam_project(repo, recipe=recipe)
    with pytest.raises(jobs.StepFailed) as e:
        _check(monkeypatch, tmp_path, p, c1, c2)
    assert "backlog_query.py: changed but not in files= for backlog-triage; add it to the registry" in str(e.value)
    # the advice must not send him to the repo's installer: that is not the fix here
    assert "installer" not in str(e.value) and "reload" in str(e.value)


def test_guard_reports_every_forgotten_module_in_the_log(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_query.py": "2\n", "ask.py": "2\n", "access_jwt.py": "2\n", "backlog_server.py": "2\n"})
    logged = []
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    stub = types.SimpleNamespace(p=_steam_project(repo), log=logged.append)
    with pytest.raises(jobs.StepFailed):
        jobs.Job.check_guard(stub, c1, c2)
    assert sorted(l.split(":")[1].strip() for l in logged) == ["access_jwt.py", "ask.py", "backlog_query.py"]


def test_guard_passes_when_changed_module_is_listed(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_query.py": "2\n", "ask.py": "2\n", "backlog_server.py": "2\n"})
    p = _steam_project(repo, files=("steam_backlog_export.py", "backlog_server.py", "backlog_query.py",
                                    "ask.py", "access_jwt.py", "run-export.sh", "backlog.html"))
    _check(monkeypatch, tmp_path, p, c1, c2)          # does not raise


def test_guard_passes_for_tests_docs_readme_license_and_other_files(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"tests/test_x.py": "2\n", "docs/a.md": "2\n", "README.md": "2\n", "LICENSE": "2\n",
                 ".github/ci.yml": "2\n", "notes.txt": "2\n", "backlog_server.py": "2\n"})
    _check(monkeypatch, tmp_path, _steam_project(repo), c1, c2)    # does not raise


def test_guard_catches_unlisted_top_level_sh_and_dirs(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit({**STEAM_V1, "templates/index.html": "1\n"})
    p = _steam_project(repo, files=("steam_backlog_export.py", "backlog_server.py", "backlog.html",
                                    "backlog_query.py", "ask.py", "access_jwt.py"))
    c2 = commit({"run-export.sh": "2\n"})
    with pytest.raises(jobs.StepFailed, match="run-export.sh: changed but not in files="):
        _check(monkeypatch, tmp_path, p, c1, c2)
    c3 = commit({"templates/index.html": "2\n"})
    with pytest.raises(jobs.StepFailed, match="templates: changed but not in files="):
        _check(monkeypatch, tmp_path, p, c2, c3)


def test_guard_noship_silences_changed_and_new_entries(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_query.py": "2\n", "ask.py": "2\n", "access_jwt.py": "2\n"})
    with pytest.raises(jobs.StepFailed):
        _check(monkeypatch, tmp_path, _steam_project(repo), c1, c2)
    quiet = _steam_project(repo, noship=("backlog_query.py", "ask.py", "access_jwt.py"))
    _check(monkeypatch, tmp_path, quiet, c1, c2)                    # silenced
    c3 = commit({"brand_new.py": "1\n"})                            # the pre-existing new-entry check
    with pytest.raises(jobs.StepFailed, match="brand_new.py: new top-level entry not in files="):
        _check(monkeypatch, tmp_path, quiet, c2, c3)
    _check(monkeypatch, tmp_path, _steam_project(repo, noship=("brand_new.py",)), c2, c3)


def test_guard_ignores_deleted_modules(monkeypatch, tmp_path):
    """A deleted file can't go into files= (git archive would fail on the missing path)."""
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_server.py": "2\n"}, delete=("ask.py",))
    _check(monkeypatch, tmp_path, _steam_project(repo), c1, c2)     # does not raise


def test_guard_only_applies_to_copy_and_node(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"backlog_query.py": "2\n"})
    _check(monkeypatch, tmp_path, _steam_project(repo, recipe="wheel", files=()), c1, c2)


def test_guard_installer_change_still_sends_him_to_the_installer(monkeypatch, tmp_path):
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"installer/build.sh": "x\n", "backlog_query.py": "2\n"})
    logged = []
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    stub = types.SimpleNamespace(p=_steam_project(repo), log=logged.append)
    with pytest.raises(jobs.StepFailed) as e:
        jobs.Job.check_guard(stub, c1, c2)
    assert "installer" in str(e.value) and "baseline" in str(e.value)
    assert any("backlog_query.py: changed but not in files=" in l for l in logged)   # both reasons logged


# ---------------------------------------------------------------- registry lint (ha-deploy check)

def test_messages_that_name_an_installer_do_not_send_root_into_the_deploy_checkout(monkeypatch, tmp_path, capsys):
    """Root runs that installer, and deploy can change its own checkout."""
    repo, commit = _repo(tmp_path)
    c1 = commit(STEAM_V1)
    c2 = commit({"installer/build.sh": "x\n"})
    p = _steam_project(repo)
    with pytest.raises(jobs.StepFailed, match="clone that belongs to root"):
        _check(monkeypatch, tmp_path, p, c1, c2)
    monkeypatch.setattr(jobs, "git", lambda *a: "")
    assert cli.cmd_baseline(p, None) == 1
    assert "clone that belongs to root" in capsys.readouterr().err


def test_lint_lists_the_forgotten_modules_for_a_fixture_repo(tmp_path):
    repo, commit = _repo(tmp_path)
    commit(STEAM_V1)
    checked, warnings = cli.lint_registry({"backlog-triage": _steam_project(repo)})
    assert checked == 1
    assert warnings == [
        "WARNING backlog-triage: tracked at HEAD but not in files=: access_jwt.py ask.py backlog_query.py "
        "(add to files=, or to noship= if deliberately not deployed)"]


def test_lint_is_silenced_by_noship_and_clean_after_the_registry_is_fixed(tmp_path):
    repo, commit = _repo(tmp_path)
    commit(STEAM_V1)
    partly = _steam_project(repo, noship=("access_jwt.py",))
    assert cli.lint_registry({"b": partly})[1] == [
        "WARNING backlog-triage: tracked at HEAD but not in files=: ask.py backlog_query.py "
        "(add to files=, or to noship= if deliberately not deployed)"]
    fixed = _steam_project(repo, files=("steam_backlog_export.py", "backlog_server.py", "backlog_query.py",
                                        "ask.py", "access_jwt.py", "run-export.sh", "backlog.html"))
    assert cli.lint_registry({"b": fixed}) == (1, [])


def test_lint_skips_wheel_projects_and_missing_checkouts(tmp_path):
    repo, commit = _repo(tmp_path)
    commit(STEAM_V1)
    wheel = _steam_project(repo, recipe="wheel", files=())
    gone = registry.Project(id="gone", name="G", src=str(tmp_path / "nope"), recipe="copy",
                            services=("g",), dest="/opt/g", files=("app.py",))
    assert cli.lint_registry({"w": wheel, "g": gone}) == (0, [])


def test_check_prints_lint_warnings_and_keeps_the_exit_status(tmp_path, monkeypatch, capsys):
    repo, commit = _repo(tmp_path)
    commit(STEAM_V1)
    monkeypatch.setattr(cli, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1)))     # no doas in the test box
    projects = {"backlog-triage": _steam_project(repo)}
    ok_env = {"MQTT_HOST": "h", "MQTT_USER": "u", "MQTT_PASSWORD": "p"}
    assert cli.cmd_check(projects, ok_env) == 0                       # warnings never change the status
    out = capsys.readouterr().out
    assert "registry OK: 1 projects (backlog-triage)" in out
    assert "  WARNING backlog-triage: tracked at HEAD but not in files=: access_jwt.py ask.py backlog_query.py" in out
    assert "registry lint OK" not in out

    assert cli.cmd_check(projects, {}) == 1                           # missing env still fails it
    capsys.readouterr()
    assert cli.cmd_check(projects, {**ok_env, "DEVICE_ID": "a/b"}) == 1
    assert "env: DEVICE_ID 'a/b'" in capsys.readouterr().out

    fixed = {"backlog-triage": _steam_project(repo, noship=("access_jwt.py", "ask.py", "backlog_query.py"))}
    assert cli.cmd_check(fixed, ok_env) == 0
    out = capsys.readouterr().out
    assert "tracked at HEAD" not in out
    assert "registry lint OK (copy/node projects checked: 1)" in out


# ---------------------------------------------------------------- discovery

def test_discovery_payload(projects):
    d = discovery.device_payload(projects, "homelab/deploy")
    cmps = d["cmps"]
    assert len(cmps) == 14 * 10 + 1          # the projects' entities, and the update entity for ha-deploy itself
    b = cmps["dinner_log_btn_deploy"]
    assert b["default_entity_id"] == "button.deploy_dinner_log_deploy"
    assert b["cmd_t"] == "homelab/deploy/dinner-log/set" and b["retain"] is False
    assert b["cmd_tpl"].startswith('{"action":"deploy","request_id":"ha-{{ now().timestamp() | int }}-')
    assert b["cmd_tpl"].endswith('"ts":{{ now().timestamp() }}}')
    assert "range(" not in b["cmd_tpl"]          # HA's sandbox caps range() at 100000 items
    assert cmps["cookbooks_status"]["json_attr_t"] == "homelab/deploy/cookbooks/state"
    assert d["avty"] == [{"t": "homelab/deploy/availability"}]
    assert len(json.dumps(d)) < 256 * 1024


def test_discovery_identity_defaults_to_a_generic_device(projects):
    assert discovery.identity({}) == ("ha_deploy", "HA Deploy")
    assert discovery.identity({"DEVICE_ID": "", "DEVICE_NAME": ""}) == ("ha_deploy", "HA Deploy")
    d = discovery.device_payload(projects, "homelab/deploy")
    assert d["dev"]["ids"] == ["ha_deploy"] and d["dev"]["name"] == "HA Deploy"
    assert d["cmps"]["dinner_log_btn_deploy"]["unique_id"] == "ha_deploy_dinner_log_deploy"
    assert discovery.config_topic("homeassistant") == "homeassistant/device/ha_deploy/config"


def test_discovery_identity_from_the_env_names_the_topic_the_device_and_every_unique_id(projects):
    dev_id, name = discovery.identity({"DEVICE_ID": "rack-2_deploy", "DEVICE_NAME": "Rack 2 Deploy"})
    assert (dev_id, name) == ("rack-2_deploy", "Rack 2 Deploy")
    assert discovery.config_topic("homeassistant", dev_id) == "homeassistant/device/rack-2_deploy/config"
    rel = _release_project("sample-app")
    d = discovery.device_payload({**projects, "sample-app": rel}, "homelab/deploy",
                                 device_id=dev_id, device_name=name)
    assert d["dev"]["ids"] == ["rack-2_deploy"] and d["dev"]["name"] == "Rack 2 Deploy"
    live = [c for c in d["cmps"].values() if "unique_id" in c]
    assert len(live) == len(d["cmps"]) and all(c["unique_id"].startswith("rack-2_deploy_") for c in live)
    # the entity ids, topics and component keys do not depend on the device id
    plain = discovery.device_payload({**projects, "sample-app": rel}, "homelab/deploy")
    strip = lambda p: {k: {f: v for f, v in c.items() if f != "unique_id"} for k, c in p["cmps"].items()}  # noqa: E731
    assert strip(d) == strip(plain)


@pytest.mark.parametrize("bad", ["a/b", "a b", "a+b", "#", "x" * 65, "caf\u00e9"])
def test_discovery_identity_refuses_an_id_that_is_not_a_plain_topic_level(bad):
    with pytest.raises(ValueError, match="DEVICE_ID"):
        discovery.identity({"DEVICE_ID": bad})


def _release_project(pid="sample"):
    return registry.parse_line(
        f'{pid} name="Sample App" mode=release repo=example/app src=/srv/apps/app dest=/opt/{pid} '
        f'service={pid} user={pid} health=http://127.0.0.1:8900/healthz', 1)


def test_discovery_adds_hold_switch_only_for_release_projects(projects):
    plain = discovery.device_payload(projects, "homelab/deploy")["cmps"]
    assert not any(c["p"] == "switch" for c in plain.values())
    assert not any(k.endswith("_result") for k in plain)

    rel = _release_project("sample-app")
    d = discovery.device_payload({**projects, "sample-app": rel}, "homelab/deploy")["cmps"]
    assert len(d) == len(plain) + 12                 # the 10 every project has, and the 2 release ones
    sw = d["sample_app_hold"]
    assert sw["p"] == "switch" and sw["default_entity_id"] == "switch.deploy_sample_app_hold"
    assert sw["unique_id"] == "ha_deploy_sample_app_hold"
    assert sw["cmd_t"] == "homelab/deploy/sample-app/hold/set"
    assert sw["stat_t"] == "homelab/deploy/sample-app/hold/state"
    assert (sw["pl_on"], sw["pl_off"], sw["stat_on"], sw["stat_off"]) == ("ON", "OFF", "ON", "OFF")
    assert sw["retain"] is False and sw["qos"] == 1             # a retained command would be dropped
    res = d["sample_app_result"]
    assert res["p"] == "sensor" and res["default_entity_id"] == "sensor.deploy_sample_app_result"
    assert res["stat_t"] == res["json_attr_t"] == "homelab/deploy/sample-app/state"
    assert "value_json.result" in res["val_tpl"]
    assert set(res["ops"]) >= {"deployed", "rolled_back", "rollback_failed", "failed_before_switch"}
    # the release project still gets everything a recipe project gets
    assert {k for k in d if k.startswith("sample_app_")} >= {"sample_app_btn_deploy", "sample_app_status"}


@pytest.mark.parametrize("state, want", [
    ({"remote_sha": "a", "deployed_sha": "a", "result": "deployed", "target": None}, "OFF"),
    ({"remote_sha": "b", "deployed_sha": "a", "result": "deployed", "target": None}, "ON"),
    ({"remote_sha": "b", "deployed_sha": "a", "result": "rolled_back", "target": None}, "ON"),
    ({"remote_sha": "b", "deployed_sha": "a", "result": "current", "target": None}, "OFF"),   # only ignore_paths
    ({"remote_sha": "c", "deployed_sha": "a", "result": "current", "target": "b"}, "ON"),     # then a real change
    ({"remote_sha": None, "deployed_sha": "a", "result": "deployed", "target": None}, "OFF"),
])
def test_update_sensor_of_a_release_project_is_off_while_only_ignored_paths_are_newer(projects, state, want):
    cmps = discovery.device_payload({**projects, "sample": _release_project()}, "homelab/deploy")["cmps"]
    expr = re.fullmatch(r"\{\{ (.*) \}\}", cmps["sample_update"]["val_tpl"]).group(1)
    # the template is a plain expression that Jinja and Python read the same way
    assert eval(expr, {"value_json": types.SimpleNamespace(**state)}) == want
    assert not any("result" in c.get("val_tpl", "") for k, c in cmps.items()
                   if k.endswith("_update") and k != "sample_update")


def test_discovery_removes_a_hold_switch_when_the_project_leaves_release_mode(projects):
    rel = _release_project()
    first = discovery.device_payload({**projects, "sample": rel}, "homelab/deploy")["cmps"]
    prev = {k: v["p"] for k, v in first.items()}
    again = discovery.device_payload(projects, "homelab/deploy", prev)["cmps"]
    assert again["sample_hold"] == {"p": "switch"} and again["sample_result"] == {"p": "sensor"}


def test_discovery_removes_dropped_components(projects):
    prev = {"oldapp_btn_deploy": "button", "oldapp_status": "sensor"}
    d = discovery.device_payload(projects, "homelab/deploy", prev)
    assert d["cmps"]["oldapp_btn_deploy"] == {"p": "button"}


# ---------------------------------------------------------------- root helper pieces

def test_doas_rules_are_exact(projects):
    text = rootctl.doas_rules(projects)
    assert "permit nopass deploy as root cmd /opt/ha-deploy/bin/ha-deploy-root args promote cookbooks" in text
    assert "permit nopass deploy as root cmd /sbin/rc-service args lunch restart" in text
    assert "keepenv" not in text and "persist" not in text
    for line in text.splitlines():
        if line.startswith("permit"):
            assert " args " in line   # never a bare `cmd` rule (would allow any arguments)


def test_doas_rules_for_a_release_project_are_exact():
    text = rootctl.doas_rules({"sample": registry.parse_line(REL, 1)})
    assert "args promote sample" not in text
    for verb in ("build", "apply-system", "snapshot", "restore", "activate", "migrate"):
        assert f"cmd /opt/ha-deploy/bin/ha-deploy-root args {verb} sample\n" in text
    assert "permit nopass deploy as root cmd /sbin/rc-service args sample restart\n" in text
    assert "permit nopass deploy as root cmd /sbin/rc-service args sample status\n" in text
    permits = [l for l in text.splitlines() if l.startswith("permit")]
    assert len(permits) == 8 and all(" args " in l for l in permits)
    assert "keepenv" not in text and "persist" not in text


def _tar(path, members):
    with tarfile.open(path, "w") as t:
        for name, kind in members:
            ti = tarfile.TarInfo(name)
            if kind == "file":
                data = b"x"
                ti.size = len(data)
                import io
                t.addfile(ti, io.BytesIO(data))
            elif kind == "symlink":
                ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/shadow"
                t.addfile(ti)
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
                t.addfile(ti)


def _proj(tmp_path, files=("app.py", "static")):
    return registry.Project(id="t", name="T", src="/srv/apps/t", recipe="copy", services=("t",),
                            dest=str(tmp_path / "opt" / "t"), files=tuple(files))


def test_promote_tree_overlays_and_keeps_other_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    monkeypatch.setattr(os, "lchown", lambda *a, **k: None)
    p = _proj(tmp_path)
    os.makedirs(os.path.join(p.dest, "venv"))
    open(os.path.join(p.dest, "app.py"), "w").write("old")
    tar = tmp_path / "a.tar"
    _tar(tar, [("app.py", "file"), ("static", "dir"), ("static/x.css", "file")])
    stage = tmp_path / "stage"
    stage.mkdir()
    rootctl.promote_tree(p, str(tar), str(stage))
    assert open(os.path.join(p.dest, "app.py")).read() == "x"
    assert os.path.isdir(os.path.join(p.dest, "venv"))          # untouched
    assert not [n for n in os.listdir(p.dest) if n.startswith(".ha-deploy-old")]


@pytest.mark.parametrize("members,err", [
    ([("app.py", "file"), ("static", "dir"), ("evil.py", "file")], "unexpected top-level"),
    ([("app.py", "file")], "missing"),
    ([("app.py", "file"), ("static", "dir"), ("static/link", "symlink")], ""),
    ([("app.py", "file"), ("static", "dir"), ("../../etc/passwd", "file")], ""),
])
def test_promote_tree_rejects_hostile_artifacts(tmp_path, monkeypatch, members, err):
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    p = _proj(tmp_path)
    tar = tmp_path / "a.tar"
    _tar(tar, members)
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises((rootctl.PromoteError, tarfile.TarError)) as e:
        rootctl.promote_tree(p, str(tar), str(stage))
    assert err in str(e.value)


def test_copy_untrusted_refuses_symlink(tmp_path):
    (tmp_path / "real").write_text("secret")
    os.symlink(tmp_path / "real", tmp_path / "link")
    with pytest.raises(OSError):
        rootctl._copy_untrusted(str(tmp_path / "link"), str(tmp_path / "out"))


# ---------------------------------------------------------------- git archive artifact round trip

def test_git_archive_artifact_passes_member_check(tmp_path, monkeypatch):
    """git archive adds a pax global header; make sure it isn't seen as a stray entry."""
    monkeypatch.setattr(os, "chown", lambda *a, **k: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    run = lambda *a: subprocess.run(a, cwd=repo, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    (repo / "app.py").write_text("print(1)\n")
    (repo / "static").mkdir()
    (repo / "static" / "s.css").write_text("x\n")
    (repo / "installer").mkdir()
    (repo / "installer" / "build.sh").write_text("x\n")
    run("git", "add", ".")
    run("git", "-c", "user.email=a@b", "-c", "user.name=t", "commit", "-qm", "init")
    tar = tmp_path / "a.tar"
    run("git", "archive", "--format=tar", "-o", str(tar), "HEAD", "--", "app.py", "static")
    p = _proj(tmp_path)
    stage = tmp_path / "stage"
    stage.mkdir()
    rootctl.promote_tree(p, str(tar), str(stage))
    assert sorted(os.listdir(p.dest)) == ["app.py", "static"]


# ---------------------------------------------------------------- damaged private state

@pytest.mark.parametrize("junk", [b"", b'{"deployed_sha": "abc', b"[1, 2]", b'"text"', b"\xff\xfe\x00"],
                         ids=["empty", "truncated", "list", "string", "not-utf8"])
def test_a_damaged_state_file_loads_empty_and_is_kept(tmp_path, monkeypatch, caplog, junk):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    store = jobs.StateStore(_proj(tmp_path))
    with open(store.path, "wb") as f:
        f.write(junk)
    with caplog.at_level("WARNING", logger="ha-deploy"):
        assert store.load() == {}
    assert [r.levelname for r in caplog.records] == ["WARNING"]       # once per load
    with open(store.path + ".damaged", "rb") as f:
        assert f.read() == junk
    assert store.load() == {}                                         # nothing left to complain about
    store.update(deployed_sha="a" * 40)                               # and the next save starts clean
    assert store.load() == {"deployed_sha": "a" * 40}
    assert os.path.exists(store.path + ".damaged")


def test_a_newer_damaged_state_file_replaces_the_older_copy(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    store = jobs.StateStore(_proj(tmp_path))
    for junk in (b"first", b"second"):
        with open(store.path, "wb") as f:
            f.write(junk)
        assert store.load() == {}
    with open(store.path + ".damaged", "rb") as f:
        assert f.read() == b"second"


def test_a_missing_state_file_is_not_damage(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    store = jobs.StateStore(_proj(tmp_path))
    with caplog.at_level("WARNING", logger="ha-deploy"):
        assert store.load() == {}
    assert not caplog.records and not os.path.exists(store.path + ".damaged")


def test_snapshot_works_with_a_damaged_state_file(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    p = _proj(tmp_path)
    open(jobs.StateStore(p).path, "w").write('{"last": {"status": "succ')
    st = jobs.snapshot(p)
    assert st["status"] == "idle" and st["deployed_sha"] is None
    assert os.path.exists(jobs.StateStore(p).path + ".damaged")


def test_state_store_save_fsyncs_before_the_rename_and_leaves_no_temp(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path))
    store = jobs.StateStore(_proj(tmp_path))
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    store.save({"a": 1})
    assert events == ["fsync", "replace"]
    assert os.listdir(os.path.dirname(store.path)) == ["state.json"]
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.save({"a": 2})
    assert os.listdir(os.path.dirname(store.path)) == ["state.json"]    # the temporary file is removed
    assert store.load() == {"a": 1}


def test_status_write_fsyncs_before_the_rename(tmp_path, monkeypatch):
    from hadeploy import status
    events = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (events.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (events.append("replace"), real_replace(a, b))[1])
    status._write_json(str(tmp_path / "out" / "x.json"), {"a": 1})
    assert events == ["fsync", "replace"]


def _bare_listener(projects, published):
    pytest.importorskip("paho.mqtt.client")
    from hadeploy import listener
    lst = object.__new__(listener.Listener)
    lst.env = {}
    lst.projects, lst.running, lst.base, lst.avail_t = projects, {}, "homelab/deploy", "homelab/deploy/availability"
    lst.disc_prefix = "homeassistant"
    lst.client = types.SimpleNamespace(publish=lambda topic, payload=None, **kw: published.append((topic, payload)))
    return lst


def test_publish_everything_carries_on_past_one_projects_failure(tmp_path, monkeypatch, caplog):
    a, b = _proj(tmp_path), registry.Project(**{**_proj(tmp_path).__dict__, "id": "u"})
    published = []
    lst = _bare_listener({"t": a, "u": b}, published)

    def snap(p):
        if p.id == "t":
            raise RuntimeError("boom")
        return {"status": "idle"}
    monkeypatch.setattr(jobs, "snapshot", snap)
    with caplog.at_level("ERROR", logger="ha-deploy"):
        lst.publish_everything()
    assert [t for t, _ in published] == ["homelab/deploy/u/state", "homelab/deploy/self/state"]
    assert any("t" in r.getMessage() for r in caplog.records)


def test_on_connect_publishes_online_when_discovery_and_state_fail(tmp_path, monkeypatch):
    published = []
    lst = _bare_listener({"t": _proj(tmp_path)}, published)
    lst.host, lst.port = "h", 1
    lst.client._client_id = b"c"
    lst.client.subscribe = lambda *a, **k: None
    monkeypatch.setattr(jobs, "snapshot", lambda p: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(type(lst), "publish_discovery", lambda self: (_ for _ in ()).throw(OSError("ro fs")))
    lst.on_connect(lst.client, None, None, types.SimpleNamespace(is_failure=False), None)
    assert published[-1] == ("homelab/deploy/availability", "online")


def test_a_message_that_raises_does_not_escape_on_message(tmp_path, monkeypatch, caplog):
    lst = _bare_listener({"t": _proj(tmp_path)}, [])
    lst.max_age = 30.0
    monkeypatch.setattr(lst, "dispatch", lambda cmd: (_ for _ in ()).throw(RuntimeError("boom")))
    msg = types.SimpleNamespace(topic="homelab/deploy/t/set", retain=False,
                                payload=json.dumps({"action": "status", "request_id": "r1", "ts": time.time()}).encode())
    with caplog.at_level("ERROR", logger="ha-deploy"):
        lst.on_message(None, None, msg)       # must not raise
    assert any("could not handle a message" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- Job.run time limits

@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "LOG_DIR", str(tmp_path / "log"))
    monkeypatch.setattr(jobs, "STATE_DIR", str(tmp_path / "state"))
    p = registry.parse_line("x name=X recipe=copy src=/srv/apps/x dest=/opt/x service=x files=a", 1)
    job = jobs.Job(p, "build", "t", lambda _p, _s: None)
    monkeypatch.setattr(job, "push", lambda: None)
    return job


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


def test_job_run_returns_output_and_fails_on_a_nonzero_exit(runner):
    assert runner.run(["sh", "-c", r"printf 'a\nb\r\nc'"]) == ["a", "b", "c"]
    assert list(runner.tail)[-3:] == ["  a", "  b", "  c"]
    assert runner.run(["sh", "-c", "printf 'caf\\303\\251\\n\\377\\n'"]) == ["caf\u00e9", "\ufffd"]
    with pytest.raises(jobs.StepFailed, match="^sh exited 3$"):
        runner.run(["sh", "-c", "echo out; exit 3"])
    assert list(runner.tail)[-1] == "  out"


def test_job_run_fails_a_silent_command_at_its_timeout(runner):
    t0 = time.monotonic()
    with pytest.raises(jobs.StepFailed, match="sh timed out after 1s"):
        runner.run(["sh", "-c", "echo $$; sleep 30"], timeout=1)
    assert 0.9 < time.monotonic() - t0 < 4
    pid = int(list(runner.tail)[-1].strip())
    assert _gone(pid)


def test_job_run_kills_the_whole_group_at_its_timeout(runner):
    with pytest.raises(jobs.StepFailed, match="timed out"):
        runner.run(["sh", "-c", "sleep 30 & echo $!; wait"], timeout=1)
    pid = int(list(runner.tail)[-1].strip())
    assert _gone(pid)


def test_job_run_returns_when_a_grandchild_keeps_its_output_open(runner):
    t0 = time.monotonic()
    lines = runner.run(["sh", "-c", "sleep 30 & echo $!"], timeout=60)
    assert time.monotonic() - t0 < jobs.EXIT_GRACE + 3
    assert _gone(int(lines[0]))
    assert any("still holds its output" in l for l in runner.tail)


def _refuse_kill(monkeypatch, killed):
    """What a doas command looks like from the deploy side: it runs as root, so no signal lands."""
    def killpg(pgid, sig):
        killed.append(pgid)
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(jobs.os, "killpg", killpg)


def test_job_run_fails_on_time_when_the_command_cannot_be_killed(runner, monkeypatch):
    killed: list[int] = []
    _refuse_kill(monkeypatch, killed)
    t0 = time.monotonic()
    try:
        with pytest.raises(jobs.StepFailed, match="timed out"):
            runner.run(["sh", "-c", "echo $$; sleep 30"], timeout=1)
        assert time.monotonic() - t0 < 3          # no wait for a process it cannot stop
        assert killed and any("could not stop" in l for l in runner.tail)
    finally:
        monkeypatch.undo()
        os.killpg(int(list(runner.tail)[1].strip()), signal.SIGKILL)   # sh leads its group


def test_job_run_returns_when_an_unkillable_descendant_keeps_its_output_open(runner, monkeypatch):
    killed: list[int] = []
    _refuse_kill(monkeypatch, killed)
    lines = []
    try:
        t0 = time.monotonic()
        lines = runner.run(["sh", "-c", "sleep 30 & echo $!"], timeout=60)
        assert time.monotonic() - t0 < jobs.EXIT_GRACE + 3
        assert any("could not stop" in l for l in runner.tail)
    finally:
        monkeypatch.undo()
        if lines:
            os.kill(int(lines[0]), signal.SIGKILL)


def test_job_ends_and_releases_its_locks_when_a_step_times_out(runner, monkeypatch):
    monkeypatch.setattr(runner, "do_build", lambda: runner.run(["sleep", "30"], timeout=1))
    final = runner.execute()
    assert final["status"] == "failed" and "timed out" in final["error"]
    for lock in (os.path.join(jobs.project_dir(runner.p), "lock"),
                 os.path.join(jobs.STATE_DIR, "build.lock")):
        assert jobs.FileLock(lock).acquire()


class _PubClient:
    """A paho client that is already 'connected': on_connect fires from connect()."""

    def __init__(self, refuse=False):
        self.refuse, self.sent, self.on_connect = refuse, [], None

    def connect(self, host, port):
        rc = types.SimpleNamespace(is_failure=self.refuse)
        self.on_connect(self, None, None, rc, None)

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, payload, qos, retain))
        return types.SimpleNamespace(wait_for_publish=lambda timeout=None: None)


PUB_ENV = {"MQTT_HOST": "192.0.2.10", "MQTT_USER": "ha-deploy", "MQTT_PASSWORD": "hunter2-not-real"}


def test_pub_builds_its_client_with_the_shared_helper(monkeypatch, capsys):
    from hadeploy import mqttclient
    client, seen = _PubClient(), []
    monkeypatch.setattr(mqttclient, "build_client", lambda env, cid: seen.append((env, cid)) or client)
    env = {**PUB_ENV, "MQTT_TLS": "1", "MQTT_PORT": "8883", "BASE_TOPIC": "sample/deploy"}
    assert cli.cmd_pub(env, "sample", "deploy", 0, False, None) == 0
    assert seen == [(env, f"ha-deploy-cli-{os.getpid()}")]
    assert [(t, q, r) for t, _p, q, r in client.sent] == [("sample/deploy/sample/set", 1, False)]
    assert "published to sample/deploy/sample/set" in capsys.readouterr().out


def test_pub_reports_a_broker_refusal(monkeypatch, capsys):
    from hadeploy import mqttclient
    monkeypatch.setattr(mqttclient, "build_client", lambda env, cid: _PubClient(refuse=True))
    assert cli.cmd_pub(PUB_ENV, "sample", "deploy", 0, False, None) == 1
    assert "broker refused ha-deploy@192.0.2.10" in capsys.readouterr().err


def test_pub_stops_on_an_unusable_ca_file_instead_of_connecting(capsys):
    env = {**PUB_ENV, "MQTT_TLS": "1", "MQTT_PORT": "8883", "MQTT_CA": "/nonexistent/ca.pem"}
    assert cli.cmd_pub(env, "sample", "deploy", 0, False, None) == 1
    assert "cannot connect: MQTT_CA '/nonexistent/ca.pem' cannot be read" in capsys.readouterr().err


def test_check_fails_on_an_unusable_ca_and_warns_about_tls_on_the_plain_port(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(cli, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1)))     # no doas in the test box
    ok_env = {"MQTT_HOST": "h", "MQTT_USER": "u", "MQTT_PASSWORD": "p"}
    assert cli.cmd_check({}, {**ok_env, "MQTT_TLS": "1"}) == 0        # a warning never changes the status
    assert "  WARNING env: MQTT_TLS=1 with MQTT_PORT=1883" in capsys.readouterr().out
    bad = {**ok_env, "MQTT_TLS": "1", "MQTT_PORT": "8883", "MQTT_CA": str(tmp_path / "missing.pem")}
    assert cli.cmd_check({}, bad) == 1
    assert "env: MQTT_CA" in capsys.readouterr().out
    good = tmp_path / "ca.pem"
    good.write_text("x")
    assert cli.cmd_check({}, {**bad, "MQTT_CA": str(good)}) == 0


def test_check_warns_about_a_publish_log_that_does_nothing(monkeypatch, capsys):
    monkeypatch.setattr(cli, "subprocess", types.SimpleNamespace(
        run=lambda *a, **k: types.SimpleNamespace(returncode=1)))
    env = {"MQTT_HOST": "127.0.0.1", "MQTT_USER": "u", "MQTT_PASSWORD": "p"}
    for value, warned in (("true", True), ("1", False), ("0", False), ("", False)):
        assert cli.cmd_check({}, {**env, "PUBLISH_LOG": value}) == 0
        assert ("PUBLISH_LOG" in capsys.readouterr().out) is warned, value


# ---------------------------------------------------------------- what a job writes, and what it leaves behind

def test_control_characters_never_reach_the_log_the_terminal_or_the_state(runner, capsys):
    runner.echo = True
    raw = runner.run(["printf", "a\\033]0;title\\007b\\tc\\302\\233d\\rE\\n"])
    assert raw == ["a\033]0;title\007b\tc\x9bd", "E"]             # the caller still gets the real output
    shown = capsys.readouterr().out
    runner._log.flush()
    with open(runner.logfile, encoding="utf-8") as f:
        logged = f.read()
    for text in (shown, logged, "\n".join(runner.tail)):
        assert "a\\x1b]0;title\\x07b\tc\\x9bd" in text
        assert not re.search("[\x00-\x08\x0b-\x1f\x7f-\x9f]", text)


def test_an_error_message_carries_no_control_characters(runner, monkeypatch):
    monkeypatch.setattr(runner, "do_build", lambda: (_ for _ in ()).throw(jobs.StepFailed("bad \033[2Jname")))
    assert runner.execute()["error"] == "bad \\x1b[2Jname"


@pytest.mark.parametrize("broken", ["state", "publish"])
def test_the_project_lock_is_released_whatever_fails_at_the_end(runner, monkeypatch, broken):
    monkeypatch.setattr(runner, "do_build", lambda: None)
    monkeypatch.setattr(runner, broken, lambda *a: (_ for _ in ()).throw(OSError("no space left")))
    with pytest.raises(OSError):
        runner.execute()
    lock = jobs.FileLock(os.path.join(jobs.project_dir(runner.p), "lock"))
    assert lock.acquire()
    lock.release()
    assert runner._log.closed


def _checkout(path):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null"}
    git = lambda *a: subprocess.run(["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com",  # noqa: E731
                                     *a], check=True, env=env, capture_output=True)
    path.mkdir()
    git("init", "-q", "-b", "main")
    (path / "a").write_text("a")
    git("add", "a")
    git("commit", "-qm", "a")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    return git


def test_git_info_survives_a_file_name_that_is_not_utf8(runner, tmp_path):
    git = _checkout(tmp_path / "src")
    git("config", "core.quotePath", "false")
    with open(os.path.join(os.fsencode(tmp_path / "src"), b"caf\xe9"), "w") as f:
        f.write("x")
    git("add", ".")
    p = dataclasses.replace(runner.p, src=str(tmp_path / "src"))
    assert jobs.git_info(p)["dirty"] is True


def test_git_info_reports_a_git_that_hangs(runner, tmp_path, monkeypatch):
    _checkout(tmp_path / "src")
    p = dataclasses.replace(runner.p, src=str(tmp_path / "src"))

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 120)
    monkeypatch.setattr(jobs.subprocess, "run", hang)
    assert "timed out" in jobs.git_info(p)["error"]


def test_a_project_keeps_a_limited_number_of_job_logs(runner):
    d = os.path.dirname(runner.logfile)
    for n in range(jobs.KEEP_LOGS + 5):
        open(os.path.join(d, f"20260101-{n:06d}-deploy.log"), "w").close()
    for n in range(jobs.KEEP_STATUS_LOGS + 5):
        open(os.path.join(d, f"20260102-{n:06d}-status.log"), "w").close()
    open(os.path.join(d, "notes.txt"), "w").close()                     # not a job log: not ours to delete
    job = jobs.Job(runner.p, "status", "t", lambda _p, _s: None)
    names = sorted(os.listdir(d))
    status_logs = [n for n in names if n.endswith("-status.log")]
    others = [n for n in names if n.endswith(".log") and not n.endswith("-status.log")]
    assert len(status_logs) == jobs.KEEP_STATUS_LOGS and os.path.basename(job.logfile) in status_logs
    assert len(others) == jobs.KEEP_LOGS and os.path.basename(runner.logfile) in others
    assert "20260101-000000-deploy.log" not in others and "notes.txt" in names


# ---------------------------------------------------------------- promote reads what deploy wrote

def _within(seconds, fn, *args, **kw):
    """The exception fn raises, or None; fails when it blocks."""
    out = []

    def call():
        try:
            fn(*args, **kw)
            out.append(None)
        except BaseException as e:  # noqa: BLE001
            out.append(e)
    t = threading.Thread(target=call, daemon=True)
    t.start()
    t.join(seconds)
    assert out, "it blocks"
    return out[0]


def test_copy_untrusted_stops_at_the_limit_when_the_file_grows(tmp_path, monkeypatch):
    (tmp_path / "big").write_bytes(b"x" * 5000)
    real = os.fstat                     # what root saw before deploy appended to the file

    def before(fd):
        st = real(fd)
        return types.SimpleNamespace(st_mode=st.st_mode, st_size=10)
    monkeypatch.setattr(rootctl.os, "fstat", before)
    with pytest.raises(rootctl.PromoteError, match="too large"):
        rootctl._copy_untrusted(str(tmp_path / "big"), str(tmp_path / "out"), limit=1000)
    assert (tmp_path / "out").stat().st_size <= 1000


def test_copy_untrusted_does_not_wait_on_a_fifo(tmp_path):
    os.mkfifo(tmp_path / "f")
    e = _within(3, rootctl._copy_untrusted, str(tmp_path / "f"), str(tmp_path / "out"))
    assert isinstance(e, rootctl.PromoteError) and "not a regular file" in str(e)


@pytest.fixture
def promotable(tmp_path, monkeypatch):
    p = registry.parse_line("x name=X recipe=wheel src=/srv/apps/x dest=/opt/x service=x venv=/opt/x/venv", 1)
    monkeypatch.setattr(rootctl, "STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(rootctl, "ROOT_TMP", str(tmp_path / "root-tmp"))
    monkeypatch.setattr(rootctl.reg, "load", lambda *a: {"x": p})
    (tmp_path / "state" / "artifacts").mkdir(parents=True)
    os.chmod(tmp_path / "state" / "artifacts", 0o777)       # someone other than root can change it, as on a host
    return tmp_path


def test_promote_does_not_follow_a_linked_artifact_directory(promotable):
    away = promotable / "away"
    away.mkdir()
    (away / "manifest.json").write_text(json.dumps({"token": "SECRET"}))
    os.symlink(away, promotable / "state" / "artifacts" / "x")
    with pytest.raises(rootctl.PromoteError) as e:
        rootctl.promote("x")
    assert "SECRET" not in str(e.value) and "manifest does not match" not in str(e.value)


def test_promote_does_not_repeat_what_it_read(promotable):
    art = promotable / "state" / "artifacts" / "x"
    art.mkdir()
    (art / "manifest.json").write_text(json.dumps({"token": "SECRET"}))
    with pytest.raises(rootctl.PromoteError, match="manifest does not match project x") as e:
        rootctl.promote("x")
    assert "SECRET" not in str(e.value)
    (art / "manifest.json").write_text(json.dumps({"id": "x", "recipe": "wheel", "sha": "a" * 40}))
    for n in ("SECRET1.whl", "SECRET2.whl"):
        (art / n).write_text("")
    with pytest.raises(rootctl.PromoteError, match="expected one wheel .*found 2") as e:
        rootctl.promote("x")
    assert "SECRET" not in str(e.value)


def test_the_checkout_fetch_knows_githubs_host_keys(tmp_path):
    p = dataclasses.replace(_proj(tmp_path), ssh_key="/etc/ha-deploy/keys/x")
    argv = shlex.split(jobs.git_env(p)["GIT_SSH_COMMAND"])
    opts = dict(a.split("=", 1) for a in argv if "=" in a)
    with open(opts["GlobalKnownHostsFile"], encoding="utf-8") as f:
        lines = f.read().splitlines()
    pinned = {l.split()[1] for l in lines}
    assert pinned == {"ssh-ed25519", "ecdsa-sha2-nistp256", "ssh-rsa"} and all(l.startswith("github.com ") for l in lines)
    # A server may offer only the kinds of key that are pinned: any other kind would be a "new" key
    # for github.com, which accept-new takes.
    family = {"rsa-sha2-256": "ssh-rsa", "rsa-sha2-512": "ssh-rsa"}
    assert {family.get(a, a) for a in opts["HostKeyAlgorithms"].split(",")} == pinned
    assert opts["StrictHostKeyChecking"] == "accept-new"            # for a git host that is not GitHub
