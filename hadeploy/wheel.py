"""Install a wheel into an app's venv as root, without running anything from that venv.

A venv's pip is not safe for root to run: it is a script in the venv, started by the venv's
interpreter, which first loads every .pth file and sitecustomize module in site-packages. Earlier
wheels, which `deploy` built, chose what is in there. So this module does what
`pip install --no-deps --no-index --force-reinstall <wheel>` does with the helper's own code and the
standard library alone. Files of the venv are read and replaced, never run or imported. (A wheel may
still install a .pth file. It takes effect in the app, as the service user, and never here.)

Both the wheel and the venv are hostile input:

- Every member of the wheel must land inside the venv, at a place pip would put it, and not on the
  venv's interpreter or its pyvenv.cfg. Modes are 0644 or 0755, whatever the wheel says.
- The venv is walked through directory descriptors and no link is followed, so a directory that is
  a link stops the install, and a link at a file's place is replaced, not written through.
- The RECORD of the old version says what to remove. What it lists outside the venv is ignored.

New files are written to a private directory in the venv first. The swap is renames only, and a
failure undoes them, so the venv holds either the old version or the new one.
"""
from __future__ import annotations

import base64
import configparser
import csv
import email
import hashlib
import io
import os
import py_compile
import re
import secrets
import shutil
import stat
import sys
import warnings
import zipfile
import zlib

_O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_O_NEW = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
STAGE = ".ha-deploy-stage-"
MAX_META = 16 * 1024 * 1024        # a metadata file that is read into memory
FILENAME_RE = re.compile(r"([^\s-]+)-([^\s-]+)(?:-\d[^\s-]*)?-([^\s-]+)-([^\s-]+)-([^\s-]+)\.whl")
ENTRY_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*")
ENTRY_REF_RE = re.compile(r"([^\W\d]\w*(?:\.[^\W\d]\w*)*)\s*:\s*([^\W\d]\w*(?:\.[^\W\d]\w*)*)\s*(?:\[[^\]]*\])?")
OWN_RE = re.compile(r"pyvenv\.cfg|bin/python(3(\.\d+)?t?)?")     # the venv's own files, never a package's
CLAUSE_RE = re.compile(r"(~=|==|!=|<=|>=|<|>)\s*(\d+(?:\.\d+)*)(\.\*)?")
SAFE_PATH_RE = re.compile(r"[\w./ +@%:,=-]+")
WRITTEN_HERE = ("RECORD", "RECORD.jws", "RECORD.p7s", "INSTALLER", "REQUESTED", "direct_url.json")
SCRIPT = """\
import sys
from {module} import {first}
if __name__ == "__main__":
    sys.exit({attr}())
"""


class WheelError(Exception):
    pass


def install(venv: str, wheel_path: str) -> None:
    """Install the wheel into `venv` in place of any version of the same package."""
    try:
        venv_fd = _descend(None, venv)
        try:
            with zipfile.ZipFile(wheel_path) as z:
                _install(venv, venv_fd, z, os.path.basename(wheel_path))
        finally:
            os.close(venv_fd)
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError, ValueError) as e:
        raise WheelError(f"the wheel or the venv cannot be read: {e}") from None
    except OSError as e:
        raise WheelError(f"cannot install into {venv}: {e}") from None


def _install(venv: str, venv_fd: int, z: zipfile.ZipFile, filename: str) -> None:
    target = _Target(venv, venv_fd)
    wheel = _Wheel(z, filename)
    wheel.check(target)
    old = _old_files(target, wheel.name)
    for name in os.listdir(venv_fd):            # left by an install that was killed
        if name.startswith(STAGE):
            shutil.rmtree(name, dir_fd=venv_fd)
    stage_name = STAGE + secrets.token_hex(8)
    os.mkdir(stage_name, 0o700, dir_fd=venv_fd)
    try:
        stage = os.open(stage_name, _O_DIR, dir_fd=venv_fd)
        try:
            new = _stage(target, wheel, stage)
            _swap(target, stage, old, new)
        finally:
            os.close(stage)
    finally:
        shutil.rmtree(stage_name, dir_fd=venv_fd, ignore_errors=True)


# ---------------------------------------------------------------- directories, by descriptor

def _descend(fd: int | None, path: str) -> int:
    """Open a directory below `fd` (None: an absolute path) without following any link."""
    cur = os.open("/", _O_DIR) if fd is None else os.dup(fd)
    try:
        for part in [c for c in path.split("/") if c]:
            nxt = os.open(part, _O_DIR, dir_fd=cur)
            os.close(cur)
            cur = nxt
    except BaseException:
        os.close(cur)
        raise
    return cur


def _lstat(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _read(fd: int, rel: str) -> str:
    head, name = os.path.split(rel)
    dfd = _descend(fd, head)
    try:
        ffd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    finally:
        os.close(dfd)
    with os.fdopen(ffd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise WheelError(f"{rel} in the venv is not a regular file")
        data = f.read(MAX_META + 1)
    if len(data) > MAX_META:
        raise WheelError(f"{rel} in the venv is too large")
    return data.decode("utf-8")


# ---------------------------------------------------------------- the venv

class _Target:
    """What is known about the venv from looking at it: its Python version and its site-packages."""

    def __init__(self, venv: str, fd: int):
        self.venv, self.fd = venv, fd
        self.python = f"{venv}/bin/python"
        real = os.path.realpath(self.python)
        if not os.path.isfile(real) or not os.access(real, os.X_OK):
            raise WheelError(f"{self.python} does not lead to an interpreter (was the system Python upgraded?); "
                             "recreate the venv with the repo's installer")
        cfg = dict(map(str.strip, line.split("=", 1)) for line in _read(fd, "pyvenv.cfg").splitlines() if "=" in line)
        recorded = None
        if mt := re.match(r"3\.(\d+)\.(\d+)", cfg.get("version") or cfg.get("version_info") or ""):
            recorded = (3, int(mt[1]), int(mt[2]))
        own = os.path.realpath(sys.executable)
        if real == own:
            self.version = tuple(sys.version_info[:3])
        elif mt := re.fullmatch(r"python3\.(\d+)", os.path.basename(real)):
            minor = int(mt[1])
            self.version = recorded if recorded and recorded[1] == minor else (3, minor, 0)
        elif recorded:                          # a copy of an interpreter: it needs the one it was copied from
            self.version = recorded
            base = os.path.join(cfg.get("home", ""), f"python3.{recorded[1]}")
            if not os.path.exists(base):
                raise WheelError(f"the venv is a copy of {base}, which is gone; recreate it with the repo's installer")
        else:
            raise WheelError(f"{venv}/pyvenv.cfg does not say which Python it is for; "
                             "recreate the venv with the repo's installer")
        self.lib = f"lib/python3.{self.version[1]}"
        self.site = f"{self.lib}/site-packages"
        try:
            os.close(_descend(fd, self.site))
        except FileNotFoundError:
            # Python was upgraded under the venv. Its own packages are out of reach, so only a
            # venv that takes its dependencies from the system can still work.
            if cfg.get("include-system-site-packages", "").lower() != "true":
                raise WheelError(f"{venv}/{self.site} is missing, so the venv was made for another Python "
                                 "version; recreate it with the repo's installer") from None

    def header(self) -> bytes:
        """The first lines of a script that the venv's interpreter runs."""
        if not SAFE_PATH_RE.fullmatch(self.python):
            raise WheelError(f"{self.python} cannot be written in a script's first line")
        if " " not in self.python and len(self.python) <= 125:
            return f"#!{self.python}\n".encode()
        # Too long, or a space: sh runs the second line, and Python reads it as a string.
        return f"#!/bin/sh\n'''exec' \"{self.python}\" \"$0\" \"$@\"\n' '''\n".encode()


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _old_files(t: _Target, name: str) -> list[str]:
    """The files of the installed version of `name`, relative to the venv."""
    try:
        site = _descend(t.fd, t.site)
    except FileNotFoundError:
        return []
    try:
        entries = sorted(os.listdir(site))
    finally:
        os.close(site)
    files: dict[str, None] = {}
    for entry in entries:
        stem, ext = os.path.splitext(entry)
        if ext in (".egg-info", ".egg-link", ".egg") and name in (_canonical(stem), _canonical(stem.split("-")[0])):
            raise WheelError(f"{t.site}/{entry} is an old setuptools install of {name}, which cannot be replaced "
                             "safely; recreate the venv with the repo's installer")
        if ext != ".dist-info" or _canonical(stem.rsplit("-", 1)[0]) != name:
            continue
        try:
            rows = list(csv.reader(io.StringIO(_read(t.fd, f"{t.site}/{entry}/RECORD"))))
        except FileNotFoundError:
            raise WheelError(f"{t.site}/{entry} has no RECORD, so the installed version cannot be removed; "
                             "recreate the venv with the repo's installer") from None
        except (csv.Error, UnicodeDecodeError) as e:
            raise WheelError(f"{t.site}/{entry}/RECORD cannot be read: {e}") from None
        for row in rows:
            if not row or "\0" in row[0]:
                continue
            path = os.path.normpath(os.path.join(t.venv, t.site, row[0]))
            rel = path[len(t.venv) + 1:]
            if path.startswith(t.venv + "/") and not OWN_RE.fullmatch(rel):
                files[rel] = None
    return list(files)


# ---------------------------------------------------------------- the wheel

class _Wheel:
    def __init__(self, z: zipfile.ZipFile, filename: str):
        self.z = z
        mt = FILENAME_RE.fullmatch(filename)
        if not mt:
            raise WheelError(f"{filename!r} is not a wheel's file name")
        self.name, self.pythons, self.abis = _canonical(mt[1]), mt[3].split("."), mt[4].split(".")
        self.members = [i for i in z.infolist() if not i.is_dir()]
        for i in self.members:
            if "\\" in i.filename or any(p in ("", ".", "..") for p in i.filename.split("/")):
                raise WheelError(f"the wheel has a member with an unsafe path: {i.filename!r}")
        infos = {top for i in z.infolist() if (top := i.filename.split("/")[0]).endswith(".dist-info")}
        if len(infos) != 1:
            raise WheelError(f"the wheel must have one .dist-info directory, not {len(infos)}")
        self.info = infos.pop()
        self.stem = self.info.removesuffix(".dist-info")
        meta = email.message_from_bytes(self.meta("METADATA"))
        if {self.name} != {_canonical(self.stem.rsplit("-", 1)[0]), _canonical(str(meta.get("Name") or ""))}:
            raise WheelError(f"the wheel's metadata is not for {self.name}, which its file name says")
        self.requires_python = str(meta.get("Requires-Python") or "").strip()
        fmt = str(email.message_from_bytes(self.meta("WHEEL")).get("Wheel-Version") or "")
        if fmt.strip().split(".")[0] != "1":
            raise WheelError(f"unsupported Wheel-Version {fmt!r}")

    def meta(self, name: str, *, required: bool = True) -> bytes:
        try:
            info = self.z.getinfo(f"{self.info}/{name}")
        except KeyError:
            if required:
                raise WheelError(f"the wheel has no {name}") from None
            return b""
        with self.z.open(info) as f:
            data = f.read(MAX_META + 1)
        if len(data) > MAX_META:
            raise WheelError(f"the wheel's {name} is too large")
        return data

    def check(self, t: _Target) -> None:
        minor = t.version[1]
        if not any(_tag_fits(py, abi, minor) for py in self.pythons for abi in self.abis):
            raise WheelError(f"the wheel ({'.'.join(self.pythons)}-{'.'.join(self.abis)}) is not for this venv's "
                             f"Python 3.{minor}")
        if not _python_fits(self.requires_python, t.version):
            raise WheelError(f"Requires-Python {self.requires_python!r} does not allow the venv's Python "
                             f"{'.'.join(map(str, t.version))}")

    def place(self, i: zipfile.ZipInfo, t: _Target) -> tuple[str, bool] | None:
        """(path in the venv, is a script) for a member; None for a file that is written here."""
        parts = i.filename.split("/")
        if parts[0] == self.info and "/".join(parts[1:]) in WRITTEN_HERE:
            return None
        script = False
        if parts[0].endswith(".data"):
            scheme, rest = (parts[1:2] or [""])[0], "/".join(parts[2:])
            base = {"purelib": t.site, "platlib": t.site, "scripts": "bin", "data": "",
                    "headers": f"include/site/python3.{t.version[1]}/{self.stem.rsplit('-', 1)[0]}"}.get(scheme)
            script = scheme == "scripts"
            if parts[0] != f"{self.stem}.data" or base is None or not rest or (script and "/" in rest):
                raise WheelError(f"the wheel has a member pip would not install: {i.filename!r}")
            rel = f"{base}/{rest}".lstrip("/")
        else:
            rel = f"{t.site}/{i.filename}"
        if OWN_RE.fullmatch(rel):
            raise WheelError(f"the wheel would replace the venv's own {rel}")
        return rel, script

    def entry_points(self) -> list[tuple[str, str]]:
        """(name, script body) for each console and GUI script."""
        cp = configparser.ConfigParser(delimiters=("=",), interpolation=None, default_section="")
        cp.optionxform = str                    # names are case sensitive
        try:
            cp.read_string(self.meta("entry_points.txt", required=False).decode("utf-8"))
        except (configparser.Error, UnicodeDecodeError) as e:
            raise WheelError(f"entry_points.txt cannot be read: {' '.join(str(e).split())}") from None
        out = []
        for section in ("console_scripts", "gui_scripts"):
            for name, ref in (cp.items(section) if cp.has_section(section) else ()):
                mt = ENTRY_REF_RE.fullmatch(ref.strip())
                if not mt or not ENTRY_NAME_RE.fullmatch(name) or OWN_RE.fullmatch(f"bin/{name}"):
                    raise WheelError(f"entry point {name!r} = {ref!r} is not a plain module:function script")
                out.append((name, SCRIPT.format(module=mt[1], first=mt[2].split(".")[0], attr=mt[2])))
        return out


def _tag_fits(py: str, abi: str, minor: int) -> bool:
    if py == "py3" or py == f"py3{minor}" or (py == f"cp3{minor}" and abi in ("none", "abi3", f"cp3{minor}")):
        return True
    mt = re.fullmatch(r"(py|cp)3(\d+)", py)
    return bool(mt) and int(mt[2]) <= minor and (mt[1] == "py" or abi == "abi3")


def _python_fits(spec: str, version: tuple[int, ...]) -> bool:
    """PEP 440 comparison for the plain release numbers Requires-Python uses. False also for a
    clause that is not one of them: refusing is the safe answer."""
    def padded(v: tuple[int, ...]) -> tuple[int, ...]:
        return (*v, 0, 0, 0)[:max(3, len(v))]

    for clause in filter(None, (c.strip() for c in spec.split(","))):
        mt = CLAUSE_RE.fullmatch(clause)
        if not mt:
            return False
        op, want, star = mt[1], tuple(map(int, mt[2].split("."))), bool(mt[3])
        have, full = padded(version), padded(want)
        if (star and op not in ("==", "!=")) or (op == "~=" and len(want) < 2):
            return False
        same = have[:len(want)] == want if star else have == full
        ok = {"==": same, "!=": not same, "<": have < full, "<=": have <= full, ">": have > full, ">=": have >= full,
              "~=": have >= full and have[:len(want) - 1] == want[:-1]}[op]
        if not ok:
            return False
    return True


# ---------------------------------------------------------------- staging

def _stage(t: _Target, wheel: _Wheel, stage: int) -> dict[str, str]:
    """Write every new file into the staging directory; {path in the venv: staged name}."""
    new: dict[str, str] = {}
    record: list[tuple[str, str, str]] = []

    def add(rel: str, chunks, mode: int) -> str:
        if rel in new:
            raise WheelError(f"the wheel installs {rel} twice")
        staged = new[rel] = f"new{len(new)}"
        digest, size = hashlib.sha256(), 0
        with os.fdopen(os.open(staged, _O_NEW, 0o600, dir_fd=stage), "wb") as f:
            for chunk in chunks:
                digest.update(chunk)
                size += len(chunk)
                f.write(chunk)
            os.fchmod(f.fileno(), mode)
        b64 = base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode()
        record.append((os.path.relpath(rel, t.site), f"sha256={b64}", str(size)))
        return staged

    for i in wheel.members:
        if (placed := wheel.place(i, t)) is None:
            continue
        rel, script = placed
        with wheel.z.open(i) as f:
            chunks = iter(lambda f=f: f.read(1024 * 1024), b"")
            if script:
                first = f.readline()
                chunks = _chain(t.header() if first.startswith(b"#!python") else first, chunks)
            add(rel, chunks, 0o755 if script or i.external_attr >> 16 & 0o111 else 0o644)
    for name, body in wheel.entry_points():
        add(f"bin/{name}", [t.header() + body.encode()], 0o755)
    info = f"{t.site}/{wheel.info}"
    add(f"{info}/INSTALLER", [b"ha-deploy\n"], 0o644)

    if t.version[1] == sys.version_info[1]:     # another version could not read this one's bytecode
        for rel in [r for r in new if r.startswith(f"{t.site}/") and r.endswith(".py")]:
            head, name = os.path.split(rel)
            pyc = f"{head}/__pycache__/{name[:-3]}.{sys.implementation.cache_tag}.pyc"
            if pyc not in new and _compile(stage, new[rel], f"new{len(new)}", f"{t.venv}/{rel}"):
                new[pyc] = f"new{len(new)}"
                record.append((os.path.relpath(pyc, t.site), "", ""))

    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows([*record, (f"{wheel.info}/RECORD", "", "")])
    add(f"{info}/RECORD", [out.getvalue().encode("utf-8", "surrogateescape")], 0o644)
    return new


def _chain(first: bytes, rest):
    yield first
    yield from rest


def _compile(stage: int, source: str, target: str, path: str) -> bool:
    """Compile, never run, a staged source. A file that does not compile is installed as it is."""
    here = f"/proc/self/fd/{stage}"             # the directory itself, whatever its name is now
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            py_compile.compile(f"{here}/{source}", cfile=f"{here}/{target}", dfile=path, doraise=True,
                               invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    except py_compile.PyCompileError:
        return False
    os.chmod(target, 0o644, dir_fd=stage)
    return True


# ---------------------------------------------------------------- the swap

def _swap(t: _Target, stage: int, old: list[str], new: dict[str, str]) -> None:
    undo: list = []                             # callables, run last to first when a step fails

    def rename(src: str, sfd: int, dst: str, dfd: int) -> None:
        os.rename(src, dst, src_dir_fd=sfd, dst_dir_fd=dfd)

    def aside(rel: str) -> bool:
        """Move a file of the venv into the staging directory. False when there is none."""
        head, name = os.path.split(rel)
        try:
            dfd = _descend(t.fd, head)
        except OSError:                         # not there, or behind a link: not a file to remove
            return False
        try:
            st = _lstat(dfd, name)
            if st is None or stat.S_ISDIR(st.st_mode):
                return False
            kept = f"old{len(undo)}"
            rename(name, dfd, kept, stage)
        finally:
            os.close(dfd)
        undo.append(lambda: _in(t.fd, head, lambda d: rename(kept, stage, name, d)))
        return True

    def prune(rel: str) -> None:
        """Remove a directory the old version leaves empty, and then its parents."""
        while rel and rel not in ("bin", "lib", "include", t.lib, t.site):
            head, name = os.path.split(rel)
            try:
                dfd = _descend(t.fd, head)
            except OSError:
                return
            try:
                st = _lstat(dfd, name)
                os.rmdir(name, dir_fd=dfd)
            except OSError:                     # not empty, or gone
                return
            finally:
                os.close(dfd)
            undo.append(lambda head=head, name=name, st=st: _in(t.fd, head, lambda d: _mkdir_as(d, name, st)))
            rel = head

    def parents(head: str) -> None:
        done = ""
        for part in head.split("/") if head else []:
            above, done = done, f"{done}/{part}".lstrip("/")
            dfd = _descend(t.fd, above)
            try:
                if _lstat(dfd, part) is not None:
                    continue                    # _descend refuses it later when it is not a directory
                os.mkdir(part, 0o755, dir_fd=dfd)
            finally:
                os.close(dfd)
            undo.append(lambda above=above, part=part: _in(t.fd, above, lambda d: os.rmdir(part, dir_fd=d)))

    try:
        emptied = set()
        for rel in old:
            if aside(rel):
                head, name = os.path.split(rel)
                emptied.add(head)
                if name.endswith(".py"):
                    for pyc in _bytecode(t.fd, head, name[:-3]):
                        aside(pyc)
                        emptied.add(os.path.dirname(pyc))
        for head in sorted(emptied, key=lambda h: h.count("/"), reverse=True):
            prune(head)
        for rel, staged in new.items():
            head, name = os.path.split(rel)
            parents(head)
            aside(rel)                          # another package's file, or a link: replaced, as pip does
            _in(t.fd, head, lambda d, staged=staged, name=name: rename(staged, stage, name, d))
            undo.append(lambda head=head, name=name: _in(t.fd, head, lambda d: os.unlink(name, dir_fd=d)))
    except BaseException:
        for step in reversed(undo):
            try:
                step()
            except OSError as e:                # put back what can be put back
                print(f"could not undo one step of the install: {e}", file=sys.stderr)
        raise


def _in(fd: int, head: str, fn) -> None:
    dfd = _descend(fd, head)
    try:
        fn(dfd)
    finally:
        os.close(dfd)


def _mkdir_as(dfd: int, name: str, st: os.stat_result) -> None:
    os.mkdir(name, 0o700, dir_fd=dfd)
    fd = os.open(name, _O_DIR, dir_fd=dfd)
    try:
        os.fchown(fd, st.st_uid, st.st_gid)
        os.fchmod(fd, stat.S_IMODE(st.st_mode))
    finally:
        os.close(fd)


def _bytecode(fd: int, head: str, stem: str) -> list[str]:
    """The compiled files of a module, which an installer need not list in RECORD."""
    cache = f"{head}/__pycache__".lstrip("/")
    try:
        dfd = _descend(fd, cache)
    except OSError:
        return []
    try:
        pat = re.compile(re.escape(stem) + r"\.[\w-]+(\.opt-\w+)?\.pyc")
        return [f"{cache}/{n}" for n in os.listdir(dfd) if pat.fullmatch(n)]
    finally:
        os.close(dfd)
