"""The database backup before a promote. The database directory belongs to the app, so its names,
links, and side files are hostile input. Apps run as subprocesses here: SQLite's locks are per
process, so a connection in this process would not conflict with the backup's."""
import datetime as dt
import os
import signal
import sqlite3
import subprocess
import sys
import time

import pytest

from hadeploy import registry, rootctl

SHA = "a" * 40


class World:
    def __init__(self, tmp, monkeypatch):
        self.tmp, self.lib = tmp, tmp / "lib"
        self.db_dir = self.lib / "sample"
        self.db_dir.mkdir(parents=True)
        self.backups = tmp / "backups"
        monkeypatch.setattr(rootctl, "BACKUP_DIR", str(self.backups))
        self.procs = []

    def db(self, name="app.db", rows=3, wal=False, where=None):
        path = str((where or self.db_dir) / name)
        c = sqlite3.connect(path)
        if wal:
            c.execute("PRAGMA journal_mode=WAL")
        c.execute("CREATE TABLE t (x)")
        c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(rows)])
        c.commit()
        c.close()
        return path

    def app(self, code, *args):
        """Start an app that runs `code` and return once it has printed "ready"."""
        p = subprocess.Popen([sys.executable, "-c", "import sqlite3, sys, time\npath = sys.argv[1]\n" + code, *args],
                             stdout=subprocess.PIPE, text=True)
        self.procs.append(p)
        assert p.stdout.readline() == "ready\n"
        return p

    def backup(self, db_dir=None):
        p = registry.Project(id="sample", name="Sample", src="/srv/apps/sample", recipe="copy", services=("sample",),
                             dest="/opt/sample", files=("app.py",), db_dir=str(db_dir or self.db_dir))
        return rootctl.backup_dbs(p, SHA)


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    yield w
    for p in w.procs:
        p.kill()
        p.wait()
        p.stdout.close()


def rows(out, name="app.db"):
    assert not os.path.exists(os.path.join(out, name + "-wal")), "the copy must be complete in one file"
    c = sqlite3.connect(os.path.join(out, name))
    try:
        assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return c.execute("SELECT count(*) FROM t").fetchone()[0]
    finally:
        c.close()


WAL_APP = """
c = sqlite3.connect(path)
c.execute("PRAGMA wal_autocheckpoint=0")
c.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(500)])
c.commit()
print("ready", flush=True)
time.sleep(60)
"""


# ---------------------------------------------------------------- what a backup holds

def test_every_database_is_copied_and_nothing_else(world):
    world.db("a.db", 3)
    world.db("b.db", 5, wal=True)
    (world.db_dir / "notes.txt").write_text("x")
    out = world.backup()
    assert sorted(os.listdir(out)) == ["a.db", "b.db"]
    assert (rows(out, "a.db"), rows(out, "b.db")) == (3, 5)
    assert os.stat(out).st_mode & 0o777 == 0o700
    assert {os.stat(os.path.join(out, n)).st_mode & 0o777 for n in os.listdir(out)} == {0o600}


def test_no_directory_or_no_database_is_no_backup(world):
    assert world.backup() is None
    assert world.backup(world.lib / "missing") is None
    assert not world.backups.exists()


def test_an_empty_database_file_is_copied(world):
    (world.db_dir / "app.db").touch()
    assert os.listdir(world.backup()) == ["app.db"]


@pytest.mark.parametrize("name", ["a?mode=memory&x.db", "a%41#b.db", "a b'c\"d.db", "a\nb.db", "copy.db", "caf\udce9.db"])
def test_an_odd_name_is_only_a_name(world, name):
    world.db(name, 4)
    out = world.backup()
    assert os.listdir(out) == [name] and rows(out, name) == 4


def test_rows_that_are_only_in_the_wal_of_a_running_app_are_copied(world):
    path = world.db(wal=True)
    world.app(WAL_APP, path)
    before = sorted(os.listdir(world.db_dir))
    assert before == ["app.db", "app.db-shm", "app.db-wal"]
    assert rows(world.backup()) == 503
    assert sorted(os.listdir(world.db_dir)) == before


def test_rows_in_the_wal_of_an_app_that_was_killed_are_copied(world):
    path = world.db(wal=True)
    world.app(WAL_APP, path).kill()
    world.procs[0].wait()
    os.unlink(path + "-shm")
    assert rows(world.backup()) == 503
    assert not os.path.exists(path + "-shm")


def test_an_open_transaction_is_left_out(world):
    path = world.db()
    world.app("c = sqlite3.connect(path)\nc.execute('INSERT INTO t VALUES (9)')\nprint('ready', flush=True)\n"
              "time.sleep(60)", path)
    assert os.path.exists(path + "-journal")
    assert rows(world.backup()) == 3


@pytest.mark.parametrize("mode", ["DELETE", "TRUNCATE", "PERSIST", "WAL"])
def test_a_copy_taken_while_the_app_writes_is_consistent(world, mode):
    path = world.db(rows=0)
    writer = world.app(f"""
c = sqlite3.connect(path, timeout=30, isolation_level=None)
c.execute("PRAGMA journal_mode={mode}")
c.execute("PRAGMA synchronous=OFF")
c.execute("PRAGMA wal_autocheckpoint=20")
c.execute("CREATE TABLE pair (id INTEGER PRIMARY KEY, a, pad)")
c.executemany("INSERT INTO pair VALUES (?, 0, ?)", [(i, "x" * 900) for i in range(400)])
print("ready", flush=True)
n = 0
while True:
    n += 1
    c.execute("BEGIN IMMEDIATE")
    c.execute("UPDATE pair SET a = ?", (n,))
    c.execute("COMMIT")
""", path)
    seen, end = [], time.monotonic() + 3
    while time.monotonic() < end:
        out = world.backup()
        c = sqlite3.connect(os.path.join(out, "app.db"))
        assert c.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        values = c.execute("SELECT DISTINCT a FROM pair").fetchall()
        c.close()
        assert len(values) == 1, "half of a transaction is in the copy"
        seen.append(values[0][0])
        subprocess.run(["rm", "-rf", out], check=True)
    assert writer.poll() is None and seen == sorted(seen) and len(set(seen)) > 3


def test_only_the_newest_backups_are_kept(world):
    world.db()
    for n in range(7):
        (world.backups / "sample" / f"2020010{n}-000000-aaaaaaa").mkdir(parents=True)
    out = world.backup()
    kept = sorted(os.listdir(world.backups / "sample"))
    assert len(kept) == rootctl.KEEP_BACKUPS and kept[-1] == os.path.basename(out)


# ---------------------------------------------------------------- a hostile database directory

def _secret(world):
    away = world.tmp / "away"
    away.mkdir()
    world.db("secret.db", 7, where=away)
    return away


def test_a_link_is_skipped_even_when_it_appears_after_the_check(world, monkeypatch):
    world.db("a.db")
    (world.db_dir / "evil.db").symlink_to(_secret(world) / "secret.db")
    monkeypatch.setattr(os.path, "islink", lambda p: False)
    assert os.listdir(world.backup()) == ["a.db"]


def test_only_links_is_no_backup(world):
    (world.db_dir / "evil.db").symlink_to(_secret(world) / "secret.db")
    assert world.backup() is None


@pytest.mark.parametrize("side", ["-wal", "-shm"])
def test_a_planted_side_file_link_creates_and_changes_nothing(world, side):
    path = world.db(wal=True)
    victim, missing = world.tmp / "victim", world.tmp / "missing"
    victim.write_text("precious")
    for target in (missing, victim):
        os.symlink(target, path + side)
        with pytest.raises(rootctl.PromoteError, match=f"app.db{side}"):
            world.backup()
        os.unlink(path + side)
    assert not missing.exists() and victim.read_text() == "precious"
    assert os.listdir(world.db_dir) == ["app.db"]


@pytest.mark.parametrize("kind", ["fifo", "dir"])
def test_an_entry_that_is_not_a_file_is_skipped_without_waiting(world, kind):
    world.db("a.db")
    path = world.db_dir / "b.db"
    os.mkfifo(path) if kind == "fifo" else path.mkdir()
    assert os.listdir(world.backup()) == ["a.db"]


def test_a_directory_link_the_app_could_plant_is_not_followed(world):
    away = _secret(world)
    owned = world.lib / "app"
    owned.mkdir()
    owned.chmod(0o777)                          # as good as the app's own directory
    (owned / "data").symlink_to(away)
    with pytest.raises(rootctl.PromoteError, match="link"):
        world.backup(owned / "data")
    assert not world.backups.exists()


@pytest.mark.parametrize("target", ["../elsewhere/sample", None])
def test_a_directory_link_root_made_is_followed(world, target):
    real = world.tmp / "elsewhere" / "sample"
    real.mkdir(parents=True)
    world.db(rows=6, where=real)
    (world.lib / "moved").symlink_to(target or real)
    assert rows(world.backup(world.lib / "moved")) == 6


def test_a_database_larger_than_the_free_space_is_refused(world):
    world.db()
    os.truncate(world.db_dir / "app.db", 1 << 43)       # sparse: it takes no space itself
    with pytest.raises(rootctl.PromoteError, match="free space"):
        world.backup()
    assert os.listdir(world.backups / "sample") == []


# ---------------------------------------------------------------- a database that cannot be copied

def _fails(world, match, exc=rootctl.PromoteError):
    with pytest.raises(exc, match=match):
        world.backup()
    assert os.listdir(world.backups / "sample") == [], "an unfinished backup was left behind"


def test_a_damaged_database_fails_the_promote(world):
    world.db("a.db")
    (world.db_dir / "b.db").write_bytes(b"this is not a database, but it is long enough" * 100)
    _fails(world, "b.db")


def test_a_database_that_stays_locked_fails_after_a_while(world, monkeypatch):
    from hadeploy import dbcopy
    monkeypatch.setattr(dbcopy, "LOCK_TIMEOUT", 0.3)
    world.app("c = sqlite3.connect(path)\nc.execute('BEGIN EXCLUSIVE')\nprint('ready', flush=True)\ntime.sleep(60)",
              world.db())
    _fails(world, "app.db is locked")


def test_a_database_left_half_written_by_a_crash_is_refused(world, monkeypatch):
    from hadeploy import dbcopy
    monkeypatch.setattr(dbcopy, "LOCK_TIMEOUT", 0.3)
    path = world.db()
    p = world.app("""
c = sqlite3.connect(path)
c.execute("PRAGMA cache_size=5")
c.executemany("INSERT INTO t VALUES (?)", [("x" * 500,) for i in range(2000)])
print("ready", flush=True)
time.sleep(60)
""", path)
    p.send_signal(signal.SIGKILL)
    p.wait()
    assert os.path.getsize(path + "-journal") > 0
    _fails(world, "app.db.*start the app")


def test_repeated_deploys_do_not_rotate_out_the_backup_from_before_them(world):
    world.db()
    now = dt.datetime.now()
    old = [f"{now - dt.timedelta(days=n):%Y%m%d}-{h}0000-aaaaaaa" for n in range(12, 0, -1) for h in ("01", "02")]
    for name in old:
        (world.backups / "sample" / name).mkdir(parents=True)
    for n in range(8):                  # what repeated commands leave today
        (world.backups / "sample" / f"{now:%Y%m%d}-00000{n}-bbbbbbb").mkdir()
    world.backup()
    kept = sorted(os.listdir(world.backups / "sample"))
    firsts = [f"{now - dt.timedelta(days=n):%Y%m%d}-010000-aaaaaaa" for n in range(rootctl.KEEP_DAYS - 1, 0, -1)]
    assert kept[:len(firsts)] == firsts
    assert kept[len(firsts)] == f"{now:%Y%m%d}-000000-bbbbbbb"
    assert len(kept) == len(firsts) + 1 + rootctl.KEEP_BACKUPS
