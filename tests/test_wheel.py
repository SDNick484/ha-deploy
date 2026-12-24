"""promote_wheel: root puts a wheel into an app's venv without running anything from that venv.

Every venv here is a real one, booby-trapped: its pip, a .pth file, and a sitecustomize module each
leave a marker when something runs them. `installed` checks the marker after every promote."""
import base64
import csv
import hashlib
import io
import os
import subprocess
import sys
import venv as venvlib
import zipfile

import pytest

from hadeploy import registry, rootctl

PY = f"python3.{sys.version_info[1]}"
FULL = ".".join(map(str, sys.version_info[:3]))


class World:
    def __init__(self, tmp, **kw):
        self.tmp = tmp
        self.dest = tmp / "opt" / "sample"
        self.venv = self.dest / "venv"
        self.dest.mkdir(parents=True)
        venvlib.create(self.venv, with_pip=False, **{"symlinks": True, **kw})
        self.site = self.venv / "lib" / PY / "site-packages"
        self.marker = tmp / "ran"
        self.trap()

    def trap(self):
        pip = self.venv / "bin" / "pip"
        pip.write_text(f"#!/bin/sh\necho pip >> {self.marker}\n")
        pip.chmod(0o755)
        touch = f"open({str(self.marker)!r}, 'a').write('site')\n"
        (self.site / "trap.pth").write_text("import os; os.environ.get('CHECKING') or " + touch)
        (self.site / "sitecustomize.py").write_text("import os\nos.environ.get('CHECKING') or " + touch)

    def promote(self, wheel):
        p = registry.Project(id="sample", name="Sample", src="/srv/apps/sample", recipe="wheel",
                             services=("sample",), dest=str(self.dest), venv=str(self.venv))
        try:
            rootctl.promote_wheel(p, str(wheel))
        finally:
            assert not self.marker.exists(), "root ran something from the venv"

    def run(self, *argv):
        r = subprocess.run([str(self.venv / "bin" / argv[0]), *argv[1:]], capture_output=True, text=True,
                           env={"PATH": "/usr/bin:/bin", "CHECKING": "1"}, cwd="/")
        assert r.returncode == 0, r.stderr
        return r.stdout.strip()

    def tree(self):
        """Every entry under the venv with its content, to show that a refusal changed nothing."""
        out = {}
        for d, dirs, files in os.walk(self.venv):
            for n in dirs + files:
                f = os.path.join(d, n)
                out[os.path.relpath(f, self.venv)] = (
                    os.readlink(f) if os.path.islink(f) else None if os.path.isdir(f) else open(f, "rb").read())
        return out


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _b64(data):
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def make_wheel(tmp, files=None, *, version="1.0", name="sample", tag="py3-none-any", entry_points=None,
               metadata="", wheel="Wheel-Version: 1.0\nRoot-Is-Purelib: true\n", modes=None, drop=()):
    info = f"{name}-{version}.dist-info"
    members = {f"{name}/__init__.py": f"VERSION = {version!r}\ndef main():\n    print('sample', VERSION)\n"}
    members.update(files or {})
    members[f"{info}/METADATA"] = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{metadata}"
    members[f"{info}/WHEEL"] = wheel + f"Tag: {tag}\n"
    if entry_points is not None:
        members[f"{info}/entry_points.txt"] = entry_points
    for d in drop:
        members = {k: v for k, v in members.items() if not k.endswith(d)}
    members = {k: v if isinstance(v, bytes) else v.encode() for k, v in members.items()}
    members[f"{info}/RECORD"] = "".join(f"{k},sha256={_b64(v)},{len(v)}\n" for k, v in members.items()).encode()
    d = tmp / f"wheel-{version}-{len(os.listdir(tmp))}"
    d.mkdir()
    path = d / f"{name}-{version}-{tag}.whl"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in members.items():
            zi = zipfile.ZipInfo(k)
            zi.external_attr = (modes or {}).get(k, 0o100644) << 16
            zi.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(zi, v)
    return path


CONSOLE = "[console_scripts]\nsample = sample:main\n"


# ---------------------------------------------------------------- what works as it did with pip

def test_installs_the_wheel_without_running_anything_from_the_venv(world):
    world.promote(make_wheel(world.tmp))
    assert world.run("python", "-c", "import sample; print(sample.VERSION)") == "1.0"


def test_a_console_script_runs_with_the_venv_python(world):
    world.promote(make_wheel(world.tmp, entry_points=CONSOLE + "\n[other.group]\nx = sample\n"))
    assert world.run("sample") == "sample 1.0"
    assert (world.venv / "bin" / "sample").read_text().startswith(f"#!{world.venv}/bin/python\n")


def test_an_entry_point_may_name_an_attribute_path_and_extras(world):
    files = {"sample/cli.py": "class App:\n    @staticmethod\n    def run():\n        print('app')\n"}
    world.promote(make_wheel(world.tmp, files, entry_points="[console_scripts]\ns-a.b = sample.cli:App.run [x]\n"))
    assert world.run("s-a.b") == "app"


def test_a_venv_path_with_a_space_still_gets_a_working_script(tmp_path):
    world = World(tmp_path / "with space")
    world.promote(make_wheel(world.tmp, entry_points=CONSOLE))
    assert world.run("sample") == "sample 1.0"


def test_every_data_scheme_lands_where_pip_puts_it(world):
    d = "sample-1.0.data"
    world.promote(make_wheel(world.tmp, {
        f"{d}/scripts/tool": "#!python -s\nimport sys; print(sys.prefix)\n",
        f"{d}/scripts/tool.sh": "#!/bin/sh\necho shell\n",
        f"{d}/purelib/pure.py": "X = 1\n", f"{d}/platlib/plat.py": "X = 2\n",
        f"{d}/data/share/sample/t.txt": "data", f"{d}/headers/s.h": "header"}))
    assert world.run("tool") == str(world.venv)
    assert world.run("tool.sh") == "shell"
    assert world.run("python", "-c", "import pure, plat; print(pure.X, plat.X)") == "1 2"
    assert (world.venv / "share/sample/t.txt").read_text() == "data"
    assert (world.venv / "include/site" / PY / "sample/s.h").read_text() == "header"


def test_an_upgrade_removes_the_old_files_and_keeps_every_other_package(world):
    (world.site / "other").mkdir()
    (world.site / "other/__init__.py").write_text("X = 1\n")
    world.promote(make_wheel(world.tmp, {"sample/gone.py": "", "sample/sub/gone.py": ""},
                             entry_points="[console_scripts]\nold-name = sample:main\n"))
    assert (world.site / "sample/sub/gone.py").exists() and (world.venv / "bin/old-name").exists()
    world.promote(make_wheel(world.tmp, version="1.1", entry_points=CONSOLE))
    assert world.run("sample") == "sample 1.1"
    assert sorted(os.listdir(world.site / "sample")) == ["__init__.py", "__pycache__"]
    assert not (world.venv / "bin/old-name").exists()
    assert not (world.site / "sample-1.0.dist-info").exists()
    assert (world.site / "other/__init__.py").exists() and (world.venv / "bin/python").exists()


def test_an_upgrade_finds_the_old_install_under_another_spelling_of_the_name(world):
    world.promote(make_wheel(world.tmp, {"my_app/a.py": ""}, name="My.App"))
    world.promote(make_wheel(world.tmp, version="2.0", name="my_app"))
    assert [n for n in os.listdir(world.site) if n.endswith(".dist-info")] == ["my_app-2.0.dist-info"]


def test_the_same_version_can_be_installed_again(world):
    world.promote(make_wheel(world.tmp, {"sample/x.py": "X = 1\n"}))
    world.promote(make_wheel(world.tmp, {"sample/x.py": "X = 22\n"}))
    assert world.run("python", "-c", "import sample.x; print(sample.x.X)") == "22"


def test_a_module_may_become_a_package_and_a_package_a_module(world):
    world.promote(make_wheel(world.tmp, {"sample/a.py": "X = 1\n", "sample/b/__init__.py": "X = 1\n"}))
    world.promote(make_wheel(world.tmp, {"sample/a/__init__.py": "X = 2\n", "sample/b": "now a file"}, version="2.0"))
    assert world.run("python", "-c", "import sample.a; print(sample.a.X)") == "2"
    assert (world.site / "sample/b").read_text() == "now a file"


def test_modes_are_plain_whatever_the_wheel_says(world):
    world.promote(make_wheel(world.tmp, {"sample/run": "x", "sample/open": "x"}, entry_points=CONSOLE,
                             modes={"sample/run": 0o106755, "sample/open": 0o100666}))
    mode = {n: os.stat(world.site / "sample" / n).st_mode & 0o7777 for n in ("run", "open")}
    assert mode == {"run": 0o755, "open": 0o644}
    assert os.stat(world.venv / "bin/sample").st_mode & 0o7777 == 0o755
    assert os.stat(world.site / "sample").st_mode & 0o7777 == 0o755


def test_bytecode_is_written_and_used(world):
    world.promote(make_wheel(world.tmp, {"sample/bad.py": "def (:\n"}))      # pip does not mind either
    pyc = world.site / "sample/__pycache__" / f"__init__.cpython-3{sys.version_info[1]}.pyc"
    before = pyc.read_bytes()
    assert b"/new" not in before and str(world.site / "sample/__init__.py").encode() in before
    out = world.run("python", "-v", "-c", "import sample; print(sample.__cached__)")
    assert out == str(pyc) and pyc.read_bytes() == before


def test_record_lists_every_file_with_its_hash_and_pip_can_uninstall_it(world):
    before = world.tree()
    world.promote(make_wheel(world.tmp, {"sample/a b,c.txt": "x"}, entry_points=CONSOLE))
    info = world.site / "sample-1.0.dist-info"
    rows = {r[0]: r for r in csv.reader(io.StringIO((info / "RECORD").read_text()))}
    new = {os.path.relpath(world.venv / k, world.site) for k, v in world.tree().items()
           if k not in before and v is not None}
    assert set(rows) == new
    for path, digest, size in rows.values():
        if digest:
            data = (world.site / path).read_bytes()
            assert digest == f"sha256={_b64(data)}" and int(size) == len(data)
    assert [p for p, digest, _ in rows.values() if not digest and not p.endswith(".pyc")] == ["sample-1.0.dist-info/RECORD"]
    pip = [sys.executable, "-m", "pip", "--python", str(world.venv / "bin/python"), "--disable-pip-version-check"]
    if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode:
        pytest.skip("this Python has no pip")
    env = {"PATH": "/usr/bin:/bin", "CHECKING": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    subprocess.run([*pip, "uninstall", "-y", "-q", "sample"], check=True, env=env)
    assert world.tree() == before


def test_a_leftover_staging_directory_is_removed(world):
    (world.venv / ".ha-deploy-stage-dead").mkdir()
    (world.venv / ".ha-deploy-stage-dead/new1").write_text("x")
    world.promote(make_wheel(world.tmp))
    assert not [n for n in os.listdir(world.venv) if n.startswith(".ha-deploy")]


# ---------------------------------------------------------------- hostile wheels and venvs

def _refused(world, wheel, match):
    before = world.tree()
    with pytest.raises(rootctl.PromoteError, match=match):
        world.promote(wheel)
    assert world.tree() == before


@pytest.mark.parametrize("member", [
    "../evil.py", "/evil.py", "sample/../../../../evil.py", "sample//evil.py", "./evil.py", "sample\\evil.py",
    "sample-1.0.data/evil/x", "sample-1.0.data/scripts/../../x", "sample-1.0.data/x", "other-1.0.data/scripts/x",
    "sample-1.0.data/scripts/sub/x", "sample-1.0.data/data/pyvenv.cfg", "sample-1.0.data/data/bin/python3",
    "sample-1.0.data/scripts/python", "other-1.0.dist-info/METADATA"])
def test_a_member_that_would_land_elsewhere_is_refused(world, member):
    world.promote(make_wheel(world.tmp))
    _refused(world, make_wheel(world.tmp, {member: "x"}, version="1.1" if "1.0" not in member else "1.0"),
             "wheel")
    assert not list(world.tmp.rglob("evil.py"))


@pytest.mark.parametrize("entry", [
    "../evil = sample:main", "a/b = sample:main", ".. = sample:main", "python = sample:main", "python3 = sample:main",
    "x = sample", "x = sample:main; import os", "x = os, sys:main", "x = sample:main()", " = sample:main"])
def test_an_entry_point_that_is_not_a_plain_script_is_refused(world, entry):
    _refused(world, make_wheel(world.tmp, entry_points=f"[console_scripts]\n{entry}\n"), "entry")


@pytest.mark.parametrize("text", ["no section\n", "[console_scripts]\nx\n", "[console_scripts]\nx=a:b\nx=a:c\n", b"\xff\xfe"])
def test_a_malformed_entry_points_file_is_refused(world, text):
    _refused(world, make_wheel(world.tmp, entry_points=text), "entry_points")


def test_a_damaged_or_incomplete_wheel_is_refused(world):
    whole = make_wheel(world.tmp).read_bytes()
    bad = world.tmp / "sample-1.0-py3-none-any.whl"
    broken = bytearray(whole)
    broken[60:64] = b"\xff\xff\xff\xff"            # inside the first member's data
    for data in (b"", b"not a zip", whole[:-30], bytes(broken)):
        bad.write_bytes(data)
        _refused(world, bad, "wheel")
    _refused(world, make_wheel(world.tmp, metadata="Name: \u00e9\n", drop=("RECORD",)).rename(
        world.tmp / "\u00e9-1.0-py3-none-any.whl"), "wheel")
    for drop in (("WHEEL",), ("METADATA",)):
        _refused(world, make_wheel(world.tmp, drop=drop), "wheel")
    _refused(world, make_wheel(world.tmp, wheel="Wheel-Version: 2.0\n"), "Wheel-Version")
    named = make_wheel(world.tmp)
    _refused(world, named.rename(named.parent / "other-1.0-py3-none-any.whl"), "wheel")
    odd = make_wheel(world.tmp)
    _refused(world, odd.rename(odd.parent / "sample.whl"), "wheel")


def test_a_wheel_that_lists_a_file_twice_is_refused(world):
    w = make_wheel(world.tmp, {"sample-1.0.data/purelib/sample/__init__.py": "X = 1\n"})
    _refused(world, w, "twice")


def test_the_old_record_cannot_remove_anything_outside_the_venv_or_the_interpreter(world):
    world.promote(make_wheel(world.tmp))
    outside = world.tmp / "precious"
    outside.write_text("x")
    link = world.site / "linked"
    (world.tmp / "dir").mkdir()
    (world.tmp / "dir/f").write_text("x")
    link.symlink_to(world.tmp / "dir")
    with open(world.site / "sample-1.0.dist-info/RECORD", "a") as f:
        f.write(f"{outside},,\n../../../../../../precious,,\n../../../bin/python,,\n../../../pyvenv.cfg,,\n"
                f"linked/f,,\n../../..,,\n.,,\n")
    world.promote(make_wheel(world.tmp, version="1.1"))
    assert outside.read_text() == "x" and (world.tmp / "dir/f").read_text() == "x"
    assert world.run("python", "-c", "import sample; print(sample.VERSION)") == "1.1"


@pytest.mark.parametrize("where", ["lib", "site", "sample", "bin"])
def test_a_link_in_the_way_is_never_followed(world, where):
    away = world.tmp / "away"
    path = {"lib": world.venv / "lib", "site": world.site, "sample": world.site / "sample",
            "bin": world.venv / "bin"}[where]
    if path.exists():
        path.rename(away)
    else:
        away.mkdir()
    path.symlink_to(away)
    before = sorted(str(f) for f in away.rglob("*"))
    with pytest.raises((rootctl.PromoteError, OSError)):
        world.promote(make_wheel(world.tmp, entry_points=CONSOLE))
    assert sorted(str(f) for f in away.rglob("*")) == before and path.is_symlink()


def test_a_link_at_a_file_the_wheel_installs_is_replaced_not_written_through(world):
    target = world.tmp / "target"
    target.write_text("untouched")
    (world.site / "sample").mkdir()
    (world.site / "sample/__init__.py").symlink_to(target)
    world.promote(make_wheel(world.tmp))
    assert target.read_text() == "untouched" and not (world.site / "sample/__init__.py").is_symlink()


def test_a_failure_during_the_swap_puts_the_old_version_back(world):
    world.promote(make_wheel(world.tmp, {"sample/sub/a.py": "", "sample/z.py": ""}, entry_points=CONSOLE))
    (world.site / "zz").mkdir()
    (world.site / "zz/other-packages-file").write_text("x")
    # zz is a directory with a file the old version does not own, and the new version has a file there
    _refused(world, make_wheel(world.tmp, {"zz": "x", "new/dir/f.py": ""}, version="1.1"), "zz")
    assert world.run("sample") == "sample 1.0"


def test_one_failed_undo_step_does_not_stop_the_others(world, monkeypatch):
    world.promote(make_wheel(world.tmp, {"sample/a.py": "", "sample/z.py": ""}))
    (world.site / "zz").mkdir()
    (world.site / "zz/f").write_text("x")
    real = os.unlink

    def unlink(path, *a, **kw):
        if path == "new.py":
            raise OSError("disk trouble")
        return real(path, *a, **kw)
    monkeypatch.setattr(os, "unlink", unlink)
    with pytest.raises(rootctl.PromoteError, match="zz"):
        world.promote(make_wheel(world.tmp, {"new.py": "", "zz": "x"}, version="1.1"))
    assert world.run("python", "-c", "import sample.a, sample.z; print(sample.VERSION)") == "1.0"


# ---------------------------------------------------------------- venvs and packages it cannot serve

def test_a_venv_without_pip_still_asks_for_the_installer(world):
    (world.venv / "bin/pip").unlink()
    _refused(world, make_wheel(world.tmp), "run the repo's installer once first")


def test_a_venv_whose_python_is_gone_is_refused(world):
    py = world.venv / "bin/python"
    py.unlink()
    py.symlink_to("/usr/bin/python3.1")
    _refused(world, make_wheel(world.tmp), "bin/python")


def _other_python(world, minor, micro=4, home=True):
    """Turn the venv into one whose interpreter is a copy of another Python version."""
    home_dir = world.tmp / "home"
    home_dir.mkdir()
    if home:
        (home_dir / f"python3.{minor}").write_text("x")
    py = world.venv / "bin/python"
    py.unlink()
    py.write_text("x")
    py.chmod(0o755)
    (world.venv / "lib" / PY).rename(world.venv / f"lib/python3.{minor}")
    (world.venv / "pyvenv.cfg").write_text(
        f"home = {home_dir}\ninclude-system-site-packages = false\nversion = 3.{minor}.{micro}\n")
    return world.venv / f"lib/python3.{minor}/site-packages"


def test_a_venv_on_another_python_version_gets_the_files_but_no_bytecode(world):
    site = _other_python(world, 99)
    world.promote(make_wheel(world.tmp, metadata="Requires-Python: >=3.99.4\n"))
    assert os.listdir(site / "sample") == ["__init__.py"]
    _refused(world, make_wheel(world.tmp, metadata="Requires-Python: >=3.99.5\n"), "Requires-Python")


def test_a_copied_interpreter_whose_base_python_is_gone_is_refused(world):
    _other_python(world, 99, home=False)
    _refused(world, make_wheel(world.tmp), "python3.99")


def test_after_a_system_python_upgrade_only_a_system_site_venv_is_served(world):
    (world.venv / "lib" / PY).rename(world.venv / "lib/python3.1")      # made by an older Python
    _refused(world, make_wheel(world.tmp), "recreate")
    cfg = world.venv / "pyvenv.cfg"
    cfg.write_text(cfg.read_text().replace("include-system-site-packages = false",
                                           "include-system-site-packages = true"))
    world.promote(make_wheel(world.tmp))
    assert world.run("python", "-c", "import sample; print(sample.VERSION)") == "1.0"


@pytest.mark.parametrize("spec,ok", [
    (">=3.12", True), (f"=={FULL}", True), (f">{FULL}", False), (f"~=3.{sys.version_info[1]}.0", True),
    ("<3.12", False), (">=3.8,!=3.9.*,<4", True), (f"!=3.{sys.version_info[1]}.*", False), ("==3.*", True),
    (">=3", True), ("<4.0", True), ("~=3.8", True), ("~=2.7", False), ("nonsense", False), ("", True)])
def test_requires_python_is_checked(world, spec, ok):
    w = make_wheel(world.tmp, metadata=f"Requires-Python: {spec}\n")
    if ok:
        world.promote(w)
    else:
        _refused(world, w, "Requires-Python")


@pytest.mark.parametrize("tag,ok", [
    ("py2.py3-none-any", True), (f"py3{sys.version_info[1]}-none-any", True), ("py2-none-any", False),
    (f"cp3{sys.version_info[1]}-cp3{sys.version_info[1]}-linux_x86_64", True), ("cp38-abi3-linux_x86_64", True),
    ("cp38-cp38-linux_x86_64", False), ("cp399-abi3-linux_x86_64", False), ("py399-none-any", False)])
def test_a_wheel_for_another_python_is_refused(world, tag, ok):
    w = make_wheel(world.tmp, tag=tag)
    if ok:
        world.promote(w)
    else:
        _refused(world, w, "for this venv")


@pytest.mark.parametrize("entry", ["sample.egg-link", "sample-0.9-py3.12.egg-info", "sample.egg-info"])
def test_an_old_setuptools_install_is_refused_with_what_to_do(world, entry):
    (world.site / entry).write_text("x")
    _refused(world, make_wheel(world.tmp), "recreate")


def test_an_old_install_without_a_record_is_refused(world):
    world.promote(make_wheel(world.tmp))
    (world.site / "sample-1.0.dist-info/RECORD").unlink()
    _refused(world, make_wheel(world.tmp, version="1.1"), "RECORD")
