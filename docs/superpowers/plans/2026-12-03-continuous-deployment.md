# Continuous Deployment (release mode) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** ha-deploy gains a "release" mode that deploys every green merge to `main` from cron, proves the running commit on loopback, rolls back on failure, and reports through MQTT and a state file.

**Architecture:** The unprivileged `deploy` user drives each job and never runs repo code. A fixed root helper, reached through doas with exact arguments, builds as a separate `deploy-build` user, places root-owned release directories under `/opt/<name>/releases/<sha>`, applies the system side of a per-repo manifest inside pins held by the root-owned registry, and snapshots and restores data. A cron-run `ha-deploy poll` decides what to deploy; the existing MQTT listener stays for Home Assistant buttons and gains a hold switch.

**Tech Stack:** Python 3.12 standard library (`tomllib`, `sqlite3`, `urllib`, `fcntl`), paho-mqtt 2.1.0 (already pinned), pytest, Alpine with OpenRC, doas, su-exec.

**Spec:** `docs/superpowers/specs/2026-12-03-continuous-deployment-design.md` in the `SDNick484/workbench` repo (workbench PR #121). Sections 4 and 5 are what this plan implements. Read it with `gh api repos/SDNick484/workbench/contents/docs/superpowers/specs/2026-12-03-continuous-deployment-design.md -H "Accept: application/vnd.github.raw"` (add `?ref=docs/continuous-deployment-design` until that PR merges).

This plan covers the deployer only. The per-app conversions, the Workbench reporting, and the mcp-server-shared changes get their own plans once the manifest format here has merged.

## Global Constraints

- Python 3.12 or newer. No new runtime dependency: standard library plus the pinned paho-mqtt only.
- Alpine and OpenRC only. Services are restarted with `/sbin/rc-service`. No systemd.
- The root helper takes a verb and a registered project id and nothing else. Everything else it needs comes from root-owned files or is validated as hostile input.
- No code from an app repo runs as root. The one exception is the repo's init script, which OpenRC runs. Repo `build` commands run only as `deploy-build`; repo `migrate` commands run only as the app's service user.
- A deploy never creates a tag, a release, or a package upload.
- No secret, config value, or health response body (beyond the validated commit) is written to a state file, a log line, or an MQTT payload.
- Exact values from the spec: poll every 5 minutes; health timeout default 60 seconds; keep 5 snapshots and 2 release directories per app; hold reminder after 3 days; lock considered stale after 30 minutes; GitHub unreachable alarm after 1 hour; CI pending reported after 2 hours; heartbeat on every completed poll; stuck notifications repeat every 24 hours; PR label `hold-deploy`; verdict names `CURRENT`, `MISMATCH`, `NO_COMMIT`, `UNREACHABLE`.
- A commit is "green" only when every check run on it has completed with `success`, `neutral`, or `skipped`, and every name in the project's `checks=` is among them.
- The old recipes (`copy`, `node`, `wheel`), the installer guard, and every existing test keep working unchanged. Release mode is opt-in per registry line.
- Example values in code, tests, and docs use `192.0.2.0/24`, `example.com`, and `example/app`. No real addresses, hostnames, or container ids. Docs use no en dashes or em dashes.
- Editor in any instruction: `vim`.

## Deviations from the spec

1. **The root helper places releases, and they are root-owned.** The spec has `deploy` copy the build output into place. Here the `build` verb builds as `deploy-build` and installs the result itself, so `deploy` can never alter running code and the helper keeps taking only an id. This is stricter and matches the existing trust model.
2. **`apply-system` runs on every deploy.** It is idempotent and prints what it changed, so there is no "did the manifest change" test for `deploy` to get wrong.
3. **A request file carries the SHA.** doas rules match exact arguments, so `deploy` writes `/var/lib/ha-deploy/artifacts/<id>/request.json` and the helper reads it as hostile input, as `promote` reads `manifest.json` today.
4. **An `activate` verb** moves the `current` link, because the release tree is root-owned.

## File Structure

| File | Responsibility |
|---|---|
| `.github/workflows/ci.yml` | pytest on Python 3.12 and 3.13, and the Alpine container test |
| `hadeploy/manifest.py` | Parse and validate a repo's `deploy/app.toml`; check it against a project's pins |
| `hadeploy/registry.py` (modify) | New keys `mode`, `repo`, `user`, `data`, `checks` |
| `hadeploy/rootrel.py` | Root verbs for release mode: `build`, `apply-system`, `snapshot`, `restore`, `activate`, `migrate` |
| `hadeploy/rootctl.py` (modify) | Dispatch the new verbs; generate their doas rules |
| `hadeploy/verify.py` | Read a health URL and return a verdict |
| `hadeploy/status.py` | The public per-app state file and the heartbeat |
| `hadeploy/release.py` | The deploy, rollback, and adopt flows, run as `deploy` |
| `hadeploy/holds.py` | The per-app hold record |
| `hadeploy/github.py` | Check-run verdict and PR labels for a commit |
| `hadeploy/poll.py` | One poll run over every adopted release-mode project |
| `hadeploy/notify.py` | One-shot MQTT events with daily de-duplication |
| `hadeploy/discovery.py`, `hadeploy/listener.py` (modify) | The hold switch |
| `hadeploy/cli.py` (modify) | `manifest-check`, `adopt`, `hold`, `release`, `poll` |
| `install.sh` (modify) | `deploy-build` user, new directories, `su-exec`, the poll crontab |
| `docs/contract.md`, `docs/home-assistant.md` | What a repo must provide; the example automation |
| `tests/test_manifest.py`, `test_rootrel.py`, `test_verify.py`, `test_status.py`, `test_release.py`, `test_holds.py`, `test_github.py`, `test_poll.py`, `test_notify.py` | One test file per module |
| `tests/container/` | A sample app and a script that drives a real deploy and rollback in Alpine |

New fixed paths, added to `hadeploy/__init__.py`: `BUILD_USER = "deploy-build"`, `BUILD_DIR = "/var/lib/ha-deploy-build"` (root-owned 0711; per-job subdirectories owned by `deploy-build`), `STATUS_DIR = "/var/lib/ha-deploy-status"` (deploy-owned 0755, files 0644), `SU_EXEC = "/sbin/su-exec"`, `APK = "/sbin/apk"`.

Tests follow the existing pattern in `tests/test_core.py`: monkeypatch the module constants to `tmp_path` and replace command execution with a recorder. `rootrel` runs every external command through one module-level function, `_run(argv, **kw) -> subprocess.CompletedProcess`, so tests can replace it.

## Review Focus

1. **A hostile or sloppy build output** (absolute symlinks, links out of the tree, setuid files, device nodes, a 5 GB tree): the helper refuses or normalises it and never follows a link out of the release directory. Test in Task 5.
2. **A health endpoint that misbehaves** (HTML, a 10 MB body, valid JSON with `commit` missing, a 7-character commit, a redirect to a login page): `verify` returns a verdict and never raises or reads more than 4 KB. Test in Task 9.
3. **A data directory that is not just SQLite files** (a live WAL, a unix socket, a FIFO, a symlink to `/etc`): `snapshot` takes SQLite with the online backup, skips non-regular files, and never follows links; `restore` never writes outside the pinned prefixes. Test in Task 7.
4. **GitHub answering badly** (403 rate limit, 5xx, timeout, an empty check list): the commit is "unknown, wait", never green and never failed, and the poll carries on with the other projects. Tests in Tasks 15 and 16.
5. **Overlap** (cron fires while a deploy is still running; two merges land during one deploy): the second run exits quietly on the lock, and the next run deploys only the newest green commit. Test in Task 16.

---

# Issue A: manifest format, registry pins, and CI

### Task 1: CI

**Files:**
- Create: `.github/workflows/ci.yml`

**Interfaces:**
- Produces: check names `test (3.12)`, `test (3.13)`. Task 13 adds `container`.

- [ ] **Step 1: Write the workflow.** On `pull_request` and `push` to `main`. Job `test`: matrix `python-version: ["3.12", "3.13"]`, `apt-get install -y mosquitto` (the existing end-to-end test uses it and skips without it), `pip install pytest paho-mqtt==2.1.0`, `python -m pytest tests -q`. `permissions: contents: read`.
- [ ] **Step 2: Verify.** Push the branch; `gh pr checks` shows both jobs passing with the existing tests.
- [ ] **Step 3: Commit** `ci: run the test suite on pull requests`.

### Task 2: Parse `deploy/app.toml`

**Files:**
- Create: `hadeploy/manifest.py`
- Test: `tests/test_manifest.py`

**Interfaces:**
- Produces:
  ```python
  class ManifestError(ValueError): ...
  @dataclass(frozen=True)
  class CronJob: name: str; period: str; script: str        # period: 15min|hourly|daily|weekly|monthly
  @dataclass(frozen=True)
  class Manifest:
      service_user: str
      services: tuple[str, ...]
      init_scripts: dict[str, str]          # service name -> path in the repo
      apk_packages: tuple[str, ...]
      data_dirs: tuple[str, ...]
      snapshot_exclude: tuple[str, ...]
      build: tuple[str, ...]                # argv
      migrate: tuple[str, ...]              # argv, may be empty
      cron: tuple[CronJob, ...]
      health_timeout_s: int                 # default 60, allowed 5..600
      ignore_paths: tuple[str, ...]
  def parse(text: str) -> Manifest
  MANIFEST_PATH = "deploy/app.toml"
  ```

- [ ] **Step 1: Write the failing tests**

```python
GOOD = '''
schema = 1
service_user = "sample"
services = ["sample"]
apk_packages = ["python3"]
data_dirs = ["/var/lib/sample"]
build = ["sh", "deploy/build.sh"]
[init_scripts]
sample = "deploy/sample.initd"
'''

def test_parse_minimal_fills_defaults():
    m = manifest.parse(GOOD)
    assert m.services == ("sample",) and m.health_timeout_s == 60
    assert m.migrate == () and m.cron == () and m.ignore_paths == ()

@pytest.mark.parametrize("change, msg", [
    ('schema = 2', "schema"),
    ('service_user = "root"', "service_user"),
    ('services = ["../x"]', "service"),
    ('apk_packages = ["py3; rm -rf /"]', "apk_packages"),
    ('data_dirs = ["var/lib/x"]', "absolute"),
    ('data_dirs = ["/var/lib/x/../y"]', "normalised"),
    ('build = "make"', "build"),
    ('build = []', "build"),
    ('health_timeout_s = 0', "health_timeout_s"),
    ('surprise = 1', "unknown key"),
])
def test_parse_rejects(change, msg): ...   # replace or append the line in GOOD, expect ManifestError matching msg

def test_init_script_for_every_service_and_no_extras():   # a service with no script, and a script for no service, both fail
def test_repo_paths_must_be_relative_and_inside():        # init script "/etc/x" and "../x" fail
def test_cron_names_and_periods():                        # name must match ^[a-z0-9][a-z0-9-]{0,39}$; period outside the list fails
def test_not_toml_is_a_manifest_error():                  # parse("{{") raises ManifestError, not TOMLDecodeError
```

- [ ] **Step 2: Run** `python -m pytest tests/test_manifest.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement `parse`** with `tomllib`. Service names use `registry.SVC_RE`; `service_user` matches `^[a-z_][a-z0-9_-]{0,31}$` and is not `root`, `deploy`, or `deploy-build`; apk package names match `^[a-z0-9][a-z0-9+._-]{0,63}$`; every argv item is a non-empty string; `snapshot_exclude` entries must sit under one of `data_dirs`.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: parse the per-repo deploy manifest`.

### Task 3: Registry keys for release mode

**Files:**
- Modify: `hadeploy/registry.py`, `conf/projects.conf.example`
- Test: `tests/test_core.py` (registry section)

**Interfaces:**
- Produces, on `Project`: `mode: str` (`"recipe"` default, or `"release"`), `repo: str | None` (`owner/name`), `user: str | None`, `data: tuple[str, ...]`, `checks: tuple[str, ...]`. In release mode: `recipe` and `files` are not required and are rejected if present; `repo`, `user`, and `health` are required; `data` defaults to `("/var/lib/<basename of dest>",)` and every entry must be under `/var/lib/`.

- [ ] **Step 1: Write the failing tests**

```python
REL = ('sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample '
       'service=sample user=sample health=http://127.0.0.1:8900/healthz checks="test (3.12),container"')

def test_release_mode_parses():
    p = registry.parse_line(REL, 1)
    assert (p.mode, p.repo, p.user) == ("release", "example/app", "sample")
    assert p.data == ("/var/lib/sample",) and p.checks == ("test (3.12)", "container")

@pytest.mark.parametrize("edit, msg", [
    (("repo=example/app", ""), "missing repo"),
    (("user=sample", "user=root"), "user"),
    (("mode=release", "mode=release recipe=copy"), "recipe"),
    (("health=http://127.0.0.1:8900/healthz", ""), "missing health"),
    (("dest=/opt/sample", "dest=/opt/sample data=/etc/x"), "/var/lib/"),
])
def test_release_mode_rejects(edit, msg): ...

def test_recipe_lines_are_unchanged(projects):     # every example project still has mode == "recipe"
```

- [ ] **Step 2: Run** `python -m pytest tests/test_core.py -q -k "release_mode or recipe_lines"`. Expected: fail.
- [ ] **Step 3: Implement.** `checks` is comma separated (check names contain spaces). `repo` matches `^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$`. Add one commented release-mode example line to `conf/projects.conf.example`.
- [ ] **Step 4: Run** `python -m pytest tests -q`. Expected: all pass, including the untouched tests.
- [ ] **Step 5: Commit** `feat: registry keys for release mode`.

### Task 4: Pins, `manifest-check`, and the contract document

**Files:**
- Modify: `hadeploy/manifest.py`, `hadeploy/cli.py`
- Create: `docs/contract.md`
- Test: `tests/test_manifest.py`

**Interfaces:**
- Consumes: `Manifest` (Task 2), `Project` (Task 3).
- Produces: `manifest.check_pins(m: Manifest, p: Project) -> list[str]` (empty means inside the pins; each string names one violation). CLI: `ha-deploy manifest-check PATH [--project ID]`, exit 0 when valid and inside pins, 1 otherwise, problems on stderr.

- [ ] **Step 1: Write the failing tests**

```python
def test_pins_ok():
    assert manifest.check_pins(manifest.parse(GOOD), registry.parse_line(REL, 1)) == []

@pytest.mark.parametrize("change, word", [
    ('service_user = "other"', "service_user"),
    ('services = ["sample", "extra"]', "extra"),          # plus its init script
    ('data_dirs = ["/var/lib/elsewhere"]', "/var/lib/elsewhere"),
])
def test_pins_violations_name_the_value(change, word): ...

def test_cron_file_names_are_prefixed_with_the_project_id():   # check_pins accepts any cron name; rootrel installs it as <id>-<name>
def test_cli_manifest_check_exit_codes(tmp_path, capsys): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_manifest.py -q`. Expected: the new tests fail.
- [ ] **Step 3: Implement.** A manifest service must be in `p.services`; `service_user` must equal `p.user`; each of `data_dirs` must equal or sit under an entry of `p.data`.
- [ ] **Step 4: Write `docs/contract.md`:** the three rules from the spec's section 5, every manifest field with one example, the build environment (`HADEPLOY_OUT`, `HADEPLOY_SHA`, working directory is a read-only export of the commit, output must be relocatable, so start Python with `current/venv/bin/python -m <module>` and never through a console script), the release layout (`/opt/<name>/releases/<sha>`, `/opt/<name>/current`, `COMMIT` at the top of the release), the `/healthz` requirement, and the CI rehearsal a repo must run.
- [ ] **Step 5: Run** `python -m pytest tests -q`. Expected: pass.
- [ ] **Step 6: Commit** `feat: manifest pins, manifest-check, and the repo contract`.

---

# Issue B: the root helper's release verbs

All verbs live in `hadeploy/rootrel.py` and share:

```python
class RelError(Exception): ...
def load_request(p: Project, stage: str) -> dict      # copies artifacts/<id>/request.json with rootctl._copy_untrusted (limit 4 KB);
                                                      # requires id == p.id, sha matching ^[0-9a-f]{40}$; optional "snapshot" matching ^[0-9]{8}-[0-9]{6}-[0-9a-f]{7}$
def release_dir(p: Project, sha: str) -> str          # f"{p.dest}/releases/{sha}"
def load_manifest(p: Project, sha: str) -> Manifest   # reads release_dir/.ha-deploy/app.toml (root-owned); raises RelError listing check_pins problems
```

### Task 5: `build`

**Files:**
- Create: `hadeploy/rootrel.py`
- Modify: `hadeploy/__init__.py` (the new constants)
- Test: `tests/test_rootrel.py`

**Interfaces:**
- Consumes: `rootctl._copy_untrusted`, `rootctl._normalise_tree`, `manifest.parse`, `manifest.check_pins`.
- Produces: `rootrel.build(pid: str) -> int`. Input: `artifacts/<id>/request.json` and `artifacts/<id>/source.tar` (a `git archive` of the SHA, written by `deploy`). Result: a root-owned `releases/<sha>/` holding the build output, `COMMIT` (the SHA, a newline, then `p.repo`), and `.ha-deploy/app.toml`. If `releases/<sha>` already exists and has `COMMIT`, it prints `exists` and returns 0.

- [ ] **Step 1: Write the failing tests** (commands recorded through a patched `_run`; the fake runs the build by writing files into the `out` directory)

```python
def test_build_places_release_with_commit_and_manifest(world):
    assert rootrel.build("sample") == 0
    rel = world.dest / "releases" / SHA
    assert (rel / "COMMIT").read_text() == f"{SHA}\nexample/app\n"
    assert (rel / ".ha-deploy" / "app.toml").exists() and (rel / "app.py").exists()

def test_build_runs_the_manifest_command_as_the_build_user(world):
    rootrel.build("sample")
    argv, kw = world.runs[-1]
    assert argv[:3] == [SU_EXEC, "deploy-build", "sh"]
    assert kw["env"].keys() == {"PATH", "HOME", "HADEPLOY_OUT", "HADEPLOY_SHA"} and kw["timeout"] == 900

def test_build_rejects_a_manifest_outside_the_pins(world): ...        # RelError; nothing under releases/
def test_build_failure_leaves_no_release_and_empties_the_scratch(world): ...
def test_build_is_idempotent_for_an_existing_release(world): ...
@pytest.mark.parametrize("kind", ["abs_symlink", "symlink_out", "setuid", "fifo"])
def test_build_output_is_made_safe(world, kind): ...                  # links leaving the tree and non-regular files raise RelError; setuid bits are dropped
def test_build_output_over_the_size_limit_is_refused(world, monkeypatch): ...   # MAX_RELEASE patched small
```

- [ ] **Step 2: Run** `python -m pytest tests/test_rootrel.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement `build`.** Order: load request; stage and extract `source.tar` with the `data` filter into `BUILD_DIR/<id>/src`; parse and pin-check `src/deploy/app.toml` before running anything; `chown -R` the scratch to `deploy-build`; run the build with `cwd=src`; walk `out` refusing links that resolve outside it and non-regular files, with `MAX_RELEASE = 2 * 1024**3`; move `out` to `releases/<sha>.new`, normalise ownership with `_normalise_tree` (keeping the execute bit on files that had it), write `COMMIT` and the manifest copy, rename to `releases/<sha>`; empty the scratch in a `finally`.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: build releases as the build user`.

### Task 6: `apply-system`

**Files:**
- Modify: `hadeploy/rootrel.py`
- Test: `tests/test_rootrel.py`

**Interfaces:**
- Produces: `rootrel.apply_system(pid: str) -> int`. Uses the manifest of the release named by the request. Prints one JSON line `{"changed": [...]}` with any of `"user"`, `"packages"`, `"init_script"`, `"cron"`, `"dirs"`.

- [ ] **Step 1: Write the failing tests**

```python
def test_apply_system_first_time_creates_everything(world):
    rootrel.apply_system("sample")
    assert world.changed() == ["cron", "dirs", "init_script", "packages", "user"]
    assert (world.initd / "sample").read_bytes() == (world.release / "deploy/sample.initd").read_bytes()
    assert (world.periodic / "daily" / "sample-backup").exists()

def test_apply_system_second_time_changes_nothing(world): ...        # changed == [] and no apk or adduser command recorded
def test_apply_system_reports_only_the_init_script(world): ...       # edit the script in the release; changed == ["init_script"]
def test_apply_system_removes_cron_files_it_owns_that_left_the_manifest(world): ...   # only files named <id>-*
def test_apply_system_never_removes_packages(world): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_rootrel.py -q -k apply_system`. Expected: fail.
- [ ] **Step 3: Implement.** User: `addgroup -S` and `adduser -S -D -H -s /sbin/nologin -G`, only when missing. Packages: `apk info -e <name>` per package, then one `apk add --no-cache` for the missing ones. Init scripts: install to `/etc/init.d/<service>` mode 0755 when the bytes differ. Cron: `/etc/periodic/<period>/<id>-<name>` mode 0755. Directories: each of `data_dirs` and `/var/log/<basename of dest>`, owner the service user, mode 0750, created only when missing (never re-owned). It never runs `rc-update`: enabling a service is part of adoption (Task 12).
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: apply the manifest's system side`.

### Task 7: `snapshot` and `restore`

**Files:**
- Modify: `hadeploy/rootrel.py`
- Test: `tests/test_rootrel.py`

**Interfaces:**
- Produces: `rootrel.snapshot(pid) -> int` prints the snapshot name `<YYYYmmdd>-<HHMMSS>-<sha7 of the running release>`, stored at `BACKUP_DIR/<id>/<name>/<n>/` (n is the index in `data_dirs`), keeping the newest `rootctl.KEEP_BACKUPS`. `rootrel.restore(pid) -> int` stops the project's services, makes each data directory match the snapshot named in the request, and leaves the services stopped.

- [ ] **Step 1: Write the failing tests**

```python
def test_snapshot_copies_sqlite_with_the_online_backup(world):     # a database in WAL mode with an open writer; the copy opens and holds the committed rows
def test_snapshot_copies_other_files_with_owner_and_mode(world):
def test_snapshot_skips_sockets_fifos_and_never_follows_links(world):   # a link to a file outside is stored as nothing, and the outside file is unread
def test_snapshot_honours_exclude(world):
def test_snapshot_keeps_five(world):
def test_restore_makes_the_directory_match_exactly(world):
    name = snap(world)
    (world.data / "new.txt").write_text("x"); (world.data / "app.db").write_bytes(b"junk"); (world.data / "app.db-wal").write_text("w")
    request(world, snapshot=name); rootrel.restore("sample")
    assert not (world.data / "new.txt").exists() and not (world.data / "app.db-wal").exists()
    assert rows(world.data / "app.db") == ORIGINAL_ROWS
def test_restore_leaves_excluded_paths_alone(world):
def test_restore_stops_services_first_and_does_not_start_them(world):   # recorded commands: rc-service sample stop, then no start
def test_restore_refuses_an_unknown_snapshot_name(world):
```

- [ ] **Step 2: Run** `python -m pytest tests/test_rootrel.py -q -k "snapshot or restore"`. Expected: fail.
- [ ] **Step 3: Implement.** A file is SQLite when its first 16 bytes are `b"SQLite format 3\x00"`; `-wal`, `-shm`, and `-journal` siblings of a SQLite file are never copied and are deleted on restore. Walk with `os.scandir` and `follow_symlinks=False`. The data directories come from the manifest of the release that `current` points to for `snapshot`, and of the release in the request for `restore`.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: snapshot and restore app data`.

### Task 8: `activate`, `migrate`, dispatch, doas rules, and the installer

**Files:**
- Modify: `hadeploy/rootrel.py`, `hadeploy/rootctl.py`, `install.sh`, `README.md`
- Test: `tests/test_rootrel.py`, `tests/test_core.py` (`test_doas_rules_are_exact`)

**Interfaces:**
- Produces: `rootrel.activate(pid) -> int` (atomically points `<dest>/current` at `releases/<request sha>`, which must exist with a `COMMIT`; prunes release directories other than the new and the previous target). `rootrel.migrate(pid) -> int` (runs the manifest's `migrate` argv as the service user with `cwd` the release directory; returns 0 and prints `no migrate` when empty). `rootctl.main` dispatches `build`, `apply-system`, `snapshot`, `restore`, `activate`, `migrate`, each with exactly one id argument. For a release-mode project `doas_rules` emits one line per verb plus `rc-service <service> restart` and `status`, and no `promote` line.

- [ ] **Step 1: Write the failing tests**

```python
def test_activate_switches_atomically_and_keeps_two(world):     # three releases; after activate, current resolves to the new one and exactly two remain
def test_activate_refuses_a_release_without_commit(world):
def test_migrate_runs_as_the_service_user(world):               # argv[:2] == [SU_EXEC, "sample"]
def test_main_rejects_extra_arguments_and_unknown_ids(world):   # ["build", "sample", "x"] -> 2; ["build", "nope"] -> 1
def test_doas_rules_for_a_release_project_are_exact():
    text = rootctl.doas_rules({"sample": registry.parse_line(REL, 1)})
    assert "args promote sample" not in text
    for verb in ("build", "apply-system", "snapshot", "restore", "activate", "migrate"):
        assert f"cmd /opt/ha-deploy/bin/ha-deploy-root args {verb} sample\n" in text
```

- [ ] **Step 2: Run** `python -m pytest tests -q -k "activate or migrate or main_rejects or doas_rules"`. Expected: the new tests fail.
- [ ] **Step 3: Implement**, with `os.symlink` to a temporary name and `os.replace` for the switch.
- [ ] **Step 4: Update `install.sh`:** add `su-exec` to the packages; create `deploy-build` (system user, no home, no shell, own group); `install -d -m 0711 -o root -g root /var/lib/ha-deploy-build`; `install -d -m 0755 -o deploy -g deploy /var/lib/ha-deploy-status`. Document the six verbs in the README's "Files on the host" and trust-model sections.
- [ ] **Step 5: Run** `python -m pytest tests -q` and `sh -n install.sh`. Expected: pass, and no output.
- [ ] **Step 6: Commit** `feat: root verbs for release mode, with exact doas rules`.

---

# Issue C: the deploy engine

### Task 9: `verify`

**Files:**
- Create: `hadeploy/verify.py`
- Test: `tests/test_verify.py`

**Interfaces:**
- Produces:
  ```python
  @dataclass(frozen=True)
  class Verdict: name: str; commit: str | None; detail: str      # name: CURRENT | MISMATCH | NO_COMMIT | UNREACHABLE
  def read(url: str, expect: str, timeout: float = 5) -> Verdict
  def wait(url: str, expect: str, deadline_s: int, sleep=time.sleep, clock=time.monotonic) -> Verdict   # polls every 2 s; returns the first CURRENT or the last verdict
  ```

- [ ] **Step 1: Write the failing tests** against a local `http.server` fixture

```python
@pytest.mark.parametrize("status, body, name", [
    (200, {"commit": SHA}, "CURRENT"),
    (503, {"status": "degraded", "commit": SHA}, "CURRENT"),
    (200, {"commit": SHA[:7]}, "CURRENT"),
    (200, {"commit": OTHER}, "MISMATCH"),
    (200, {"ok": True}, "NO_COMMIT"),
    (200, "<html>", "NO_COMMIT"),
    (500, {"commit": SHA}, "UNREACHABLE"),
    (302, None, "UNREACHABLE"),
])
def test_read(server, status, body, name): ...

def test_read_never_takes_more_than_4096_bytes(server): ...     # a 10 MB body; NO_COMMIT, and the server saw the connection close early
def test_read_connection_refused_is_unreachable(): ...
def test_detail_never_contains_the_body(server): ...
def test_wait_returns_on_first_current_and_gives_last_verdict_at_deadline(): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_verify.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement.** A reported commit must match `^[0-9a-f]{7,40}$`; it matches `expect` when one is a prefix of the other. Redirects are not followed.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: verify the running commit`.

### Task 10: The public state file and heartbeat

**Files:**
- Create: `hadeploy/status.py`
- Test: `tests/test_status.py`

**Interfaces:**
- Produces: `status.write(p: Project, **fields) -> dict` merges into `STATUS_DIR/<id>.json` (atomic replace, mode 0644) and returns the result; `status.read(p) -> dict`; `status.heartbeat(ok: bool, problems: list[str]) -> None` writes `STATUS_DIR/heartbeat.json`; `status.deploying(p, on: bool)` creates or removes `STATUS_DIR/<id>.deploying`.
- File schema (this is the contract Workbench and logwatch read):
  ```json
  {"schema": 1, "id": "sample", "repo": "example/app",
   "running": "<40 hex or null>", "previous": "<40 hex or null>", "target": "<40 hex or null>",
   "result": "deployed | rolled_back | rollback_failed | failed_before_switch | current | adopted",
   "result_at": "2026-12-03T10:00:00Z", "failed_sha": null, "failed_step": null,
   "bad": ["<40 hex>"], "waiting": null, "hold": null,
   "system_changed": [], "commits": 0, "log": "/var/log/ha-deploy/sample/20261203-100000-deploy.log"}
  ```
  `waiting` is `null` or `{"reason": "ci_pending | ci_missing | ci_failed | needs_registry_edit", "since": "..."}`. `hold` is `null` or `{"reason", "by": "ha | cli | label", "at", "pr"}`. `bad` keeps the last 20. `heartbeat.json` is `{"schema": 1, "at": "...", "ok": true, "problems": []}`.

- [ ] **Step 1: Write the failing tests:** `test_write_merges_and_is_world_readable`, `test_bad_list_is_capped_at_20`, `test_unknown_field_is_rejected` (a `TypeError`, so a secret cannot be added by accident), `test_heartbeat_shape`, `test_deploying_marker_on_and_off`.
- [ ] **Step 2: Run** `python -m pytest tests/test_status.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: public state file and heartbeat`.

### Task 11: Deploy and rollback

**Files:**
- Create: `hadeploy/release.py`
- Test: `tests/test_release.py`

**Interfaces:**
- Consumes: `jobs.Job` (its `log`, `run`, `git`), `verify.wait`, `status.*`, the root verbs through `job.run([DOAS, "-n", ROOT_HELPER, verb, p.id])`.
- Produces:
  ```python
  class Outcome(enum.Enum): DEPLOYED; ROLLED_BACK; ROLLBACK_FAILED; FAILED_BEFORE_SWITCH
  def deploy(job: Job, sha: str) -> Outcome
  def rollback(job: Job, to_sha: str, snapshot: str | None, failed_sha: str, failed_step: str) -> Outcome
  STEPS = ("fetch", "build", "apply_system", "snapshot", "activate", "migrate", "restart", "verify")
  ```

- [ ] **Step 1: Write the failing tests** with a fake root helper (a function that records the verb and can be told to fail one) and a fake `verify.wait`

```python
def test_deploy_happy_path_runs_the_verbs_in_order(world):
    assert release.deploy(world.job, NEW) is Outcome.DEPLOYED
    assert world.verbs == ["build", "apply-system", "snapshot", "activate", "migrate", "restart:sample"]
    s = status.read(world.p)
    assert (s["running"], s["previous"], s["result"]) == (NEW, OLD, "deployed")

@pytest.mark.parametrize("step", ["fetch", "build", "apply_system", "snapshot"])
def test_failure_before_the_switch_changes_nothing_running(world, step):
    world.fail(step)
    assert release.deploy(world.job, NEW) is Outcome.FAILED_BEFORE_SWITCH
    assert "activate" not in world.verbs and status.read(world.p)["running"] == OLD
    assert NEW in status.read(world.p)["bad"] and status.read(world.p)["failed_step"] == step

@pytest.mark.parametrize("step", ["migrate", "restart", "verify"])
def test_failure_after_the_switch_rolls_back_with_the_snapshot(world, step):
    world.fail(step)
    assert release.deploy(world.job, NEW) is Outcome.ROLLED_BACK
    tail = world.verbs[world.verbs.index("activate") + 1:]
    assert [v for v in tail if not v.startswith("migrate")][-4:] == ["activate", "apply-system", "restore", "restart:sample"]
    assert world.requests[-1] == {"id": "sample", "sha": OLD, "snapshot": world.snapshot_name}
    assert status.read(world.p)["result"] == "rolled_back"

def test_rollback_that_fails_verify_reports_rollback_failed(world): ...   # result == "rollback_failed"; running is None
def test_apply_system_failure_reapplies_the_previous_manifest(world): ...
def test_system_changed_is_recorded_from_apply_system_output(world): ...  # {"changed": ["init_script"]} -> status["system_changed"]
def test_deploying_marker_is_removed_on_every_exit_path(world): ...
def test_request_file_is_written_before_each_verb_that_reads_it(world): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_release.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement `deploy` and `rollback`.** `deploy` writes `source.tar` with `git archive` of the exact SHA (not the working tree) and the request file, then runs the steps. Verification uses `p.health` and the release manifest's `health_timeout_s`, read from the world-readable release directory. On `ROLLBACK_FAILED` the function does not set a hold itself: it returns the outcome and the caller (Task 16) does.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: release-mode deploy with automatic rollback`.

### Task 12: `adopt` and the CLI

**Files:**
- Modify: `hadeploy/release.py`, `hadeploy/cli.py`, `hadeploy/jobs.py` (route `deploy` and `rollback` for release-mode projects), `README.md`
- Test: `tests/test_release.py`

**Interfaces:**
- Produces: `release.adopt(job: Job, sha: str | None) -> Outcome`. CLI: `ha-deploy adopt <id> [--sha SHA]`. `ha-deploy run <id> deploy` and the Home Assistant deploy button call `release.deploy` with the head of `origin/main` for a release-mode project; `rollback` calls `release.rollback` to `previous` with the newest snapshot. A release-mode project is skipped by `poll` until its state file has `"result"` set, which `adopt` does.

- [ ] **Step 1: Write the failing tests**

```python
def test_adopt_builds_release_zero_from_the_running_commit(world):     # health reports OLD; adopt(None) builds OLD, snapshots, activates, restarts, verifies
    assert release.adopt(world.job, None) is Outcome.DEPLOYED
    assert status.read(world.p)["result"] == "adopted" and status.read(world.p)["previous"] is None
def test_adopt_without_a_reported_commit_needs_sha(world): ...         # NO_COMMIT and sha None -> StepFailed naming --sha
def test_adopt_failure_after_the_switch_says_how_to_recover(world): ... # no automatic rollback; the log names the snapshot and the old install path
def test_adopt_refuses_a_project_that_is_already_adopted(world): ...
def test_run_deploy_routes_by_mode(world): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_release.py -q -k "adopt or routes"`. Expected: fail.
- [ ] **Step 3: Implement.** `adopt` is attended by design: it prints each step and, before `activate`, moves nothing itself. The app's init script must already point at `<dest>/current`, which arrives through `apply-system` from the manifest. Document the attended procedure in the README, including `rc-update add <service> default`, which stays a hand step.
- [ ] **Step 4: Run** `python -m pytest tests -q`. Expected: pass.
- [ ] **Step 5: Commit** `feat: adopt an installed app into release mode`.

### Task 13: The container rehearsal

**Files:**
- Create: `tests/container/run.sh`, `tests/container/sample-app/` (`app.py`, `deploy/app.toml`, `deploy/build.sh`, `deploy/sample.initd`), `tests/container/rc-service`
- Modify: `.github/workflows/ci.yml`

**Interfaces:**
- Produces: CI check `container`. `sh tests/container/run.sh` exits 0 only when every assertion below holds.

- [ ] **Step 1: Write `sample-app`.** `app.py` is a standard-library HTTP server on `127.0.0.1:8900` whose `/healthz` returns `{"commit": <first line of COMMIT beside it>}`, and which appends a row to a SQLite database in `/var/lib/sample` on start. The stub `rc-service` starts and stops it with a pid file as the service user, since OpenRC is not PID 1 in a plain container.
- [ ] **Step 2: Write `run.sh`**, run as root inside `alpine:3.24` with the checkout mounted read-only. It installs the stub, runs `install.sh`, creates a git repo from `sample-app` under `/srv/apps/app` as `deploy` with three commits (A good, B good, C whose server exits at start), registers the project, and asserts in order:
  1. `ha-deploy adopt sample --sha A` succeeds and health reports A.
  2. `ha-deploy run sample deploy` at B succeeds; health reports B; `/opt/sample/releases` holds A and B; nothing under `/opt/sample` is writable by `deploy` or `deploy-build`.
  3. With a marker row added to the database, a deploy of C ends rolled back: health reports B, the marker row is present, the state file says `rolled_back` with C in `bad`.
  4. The build ran as `deploy-build`: a file the build wrote to record `id -un` says so.
  5. `ha-deploy-root build sample extra` exits 2.
- [ ] **Step 3: Add the `container` job** to `ci.yml`: `docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/tests/container/run.sh`.
- [ ] **Step 4: Verify.** Run the same `docker run` locally. Expected: `ALL OK` as the last line and exit 0. State in the PR what this cannot show: the real init system, the real network, and real data.
- [ ] **Step 5: Commit** `test: drive deploy and rollback in an Alpine container`.

---

# Issue D: poll mode, the CI gate, and holds

### Task 14: Holds

**Files:**
- Create: `hadeploy/holds.py`
- Modify: `hadeploy/cli.py`
- Test: `tests/test_holds.py`

**Interfaces:**
- Produces: `holds.get(p) -> dict | None`, `holds.set(p, reason: str, by: str, pr: int | None = None, now=utcnow) -> dict`, `holds.clear(p) -> bool`. Stored at `STATE_DIR/<id>/hold.json` and mirrored into the state file's `hold`. CLI: `ha-deploy hold <id> --reason TEXT`, `ha-deploy release <id>`.

- [ ] **Step 1: Write the failing tests:** `test_set_get_clear_round_trip`, `test_set_mirrors_into_the_state_file`, `test_by_must_be_ha_cli_or_label`, `test_reason_is_limited_to_200_characters_and_one_line`, `test_setting_again_keeps_the_original_time`, `test_cli_hold_and_release`.
- [ ] **Step 2: Run** `python -m pytest tests/test_holds.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: per-app deploy holds`.

### Task 15: GitHub checks and labels

**Files:**
- Create: `hadeploy/github.py`
- Modify: `conf/ha-deploy.env.example` (a commented `GITHUB_TOKEN=` line: fine-grained, read-only, optional for public repos)
- Test: `tests/test_github.py`

**Interfaces:**
- Produces:
  ```python
  Fetch = Callable[[str, str | None], tuple[int, object]]      # (url, token) -> (status, parsed JSON or None); status 0 means no answer
  def http_fetch(url: str, token: str | None) -> tuple[int, object]
  def ci_state(repo: str, sha: str, required: tuple[str, ...], token: str | None, fetch: Fetch = http_fetch) -> tuple[str, str]
      # ("green" | "pending" | "failed" | "missing" | "unknown", detail). "missing": no check runs, or a required name absent.
  def hold_label_pr(repo: str, sha: str, token: str | None, fetch: Fetch = http_fetch) -> tuple[bool, int | None]
      # (known, pr number carrying the hold-deploy label or None). known is False when GitHub did not answer.
  ```

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("runs, required, state", [
    ([("test", "completed", "success")], (), "green"),
    ([("test", "completed", "success"), ("lint", "completed", "skipped")], ("test",), "green"),
    ([("test", "completed", "success")], ("container",), "missing"),
    ([], (), "missing"),
    ([("test", "in_progress", None)], (), "pending"),
    ([("test", "completed", "failure")], (), "failed"),
    ([("test", "completed", "cancelled")], (), "failed"),
])
def test_ci_state(runs, required, state): ...

@pytest.mark.parametrize("status", [0, 403, 429, 500, 502])
def test_ci_state_is_unknown_when_github_does_not_answer(status): ...
def test_ci_state_uses_the_newest_run_per_check_name(): ...            # a re-run that passed after a failure is green
def test_ci_state_follows_pagination(): ...                            # 101 runs
def test_hold_label_pr(): ...                                          # label present -> (True, 12); absent -> (True, None); 500 -> (False, None)
def test_token_is_sent_as_a_bearer_header_and_never_appears_in_detail(): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_github.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement** with `urllib.request`, a 10 second timeout, endpoints `GET /repos/{repo}/commits/{sha}/check-runs?per_page=100` and `GET /repos/{repo}/commits/{sha}/pulls`.
- [ ] **Step 4: Run** the same command. Expected: pass.
- [ ] **Step 5: Commit** `feat: read CI state and the hold label from GitHub`.

### Task 16: `poll`

**Files:**
- Create: `hadeploy/poll.py`
- Modify: `hadeploy/cli.py` (`ha-deploy poll [--dry-run]`), `install.sh` (crontab), `README.md`
- Test: `tests/test_poll.py`

**Interfaces:**
- Consumes: `release.deploy`, `holds.*`, `github.ci_state`, `github.hold_label_pr`, `status.*`, `jobs.FileLock`, `manifest.parse`.
- Produces: `poll.run_once(projects, env, *, remote_head, deploy, fetch, now) -> list[Event]`, where `Event` is `@dataclass(frozen=True) class Event: kind: str; project: str | None; fields: dict`. Kinds: `deployed`, `rolled_back`, `rollback_failed`, `failed_before_switch`, `held`, `stale_hold`, `stuck`. `poll.decide(p, head, st, hold) -> str` returns one of `skip_current`, `skip_bad`, `skip_held`, `consider`.

- [ ] **Step 1: Write the failing tests** (every collaborator injected)

```python
def test_current_head_does_nothing(world): ...                 # no fetch, no API call, no event
def test_new_green_head_is_deployed(world): ...
def test_bad_sha_is_never_retried(world): ...
def test_held_project_is_checked_and_reported_but_not_deployed(world):
    assert status.read(world.p)["target"] == NEW and world.deploys == []
def test_hold_label_sets_a_hold_naming_the_pr_and_emits_held(world): ...
def test_pending_ci_waits_and_reports_after_two_hours(world): ...     # waiting == None before 2 h, {"reason": "ci_pending", ...} after
def test_missing_ci_reports_waiting_at_once_and_never_deploys(world): ...
def test_failed_ci_is_skipped_quietly(world): ...                     # waiting.reason == "ci_failed"; no event
def test_unknown_ci_is_treated_as_wait(world): ...
def test_ignore_paths_counts_as_current(world):                       # every changed file under an ignored prefix: no deploy, running unchanged, result "current", target None
def test_ignore_paths_does_not_hide_a_mixed_change(world): ...
def test_only_the_newest_head_is_considered(world): ...               # head moved twice between runs: one deploy, of the newest
def test_rollback_failed_sets_a_hold_by_cli_with_the_reason(world): ...
def test_one_project_failing_does_not_stop_the_others(world): ...     # remote_head raises for the first project
def test_second_run_exits_quietly_while_the_first_holds_the_lock(world): ...
def test_lock_older_than_thirty_minutes_emits_stuck(world): ...
def test_dirty_checkout_emits_stuck_and_skips(world): ...
def test_rejected_token_emits_stuck_naming_the_token_not_its_value(world): ...   # a 401 from GitHub
def test_manifest_outside_pins_sets_waiting_and_emits_stuck(world): ...               # waiting.reason == "needs_registry_edit"; nothing built
def test_github_unreachable_for_over_an_hour_emits_stuck_once_per_day(world): ...
def test_stale_hold_event_after_three_days_only_when_behind(world): ...
def test_heartbeat_is_written_at_the_end_of_every_run(world): ...
def test_unadopted_release_project_is_skipped(world): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_poll.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement `run_once`.** `remote_head` is `git ls-remote <origin url> refs/heads/<branch>` run in the checkout with the project's `git_env`. The manifest used for `ignore_paths` is `git show <sha>:deploy/app.toml` after the fetch; an invalid manifest is `waiting: needs_registry_edit`. Changed files come from `git diff --name-only <running>..<sha>`. "First seen" times for a target (for the two-hour rule) live in `STATE_DIR/<id>/state.json`. The lock is the existing global build lock, taken once for the whole run without waiting; write the pid and start time into it for the stale test.
- [ ] **Step 4: Crontab.** `install.sh` writes `/etc/crontabs/deploy` with `*/5 * * * * /usr/local/bin/ha-deploy poll >>/var/log/ha-deploy/poll.log 2>&1` only when the file is absent, and adds `poll.log` to the logrotate stanza. The README says how to pause all polling (comment the line out).
- [ ] **Step 5: Run** `python -m pytest tests -q`. Expected: pass.
- [ ] **Step 6: Commit** `feat: poll for green merges and deploy them`.

---

# Issue E: MQTT state, notifications, and the hold switch

### Task 17: Events over MQTT

**Files:**
- Create: `hadeploy/notify.py`, `docs/home-assistant.md`
- Modify: `hadeploy/poll.py` (the CLI entry publishes the events `run_once` returns)
- Test: `tests/test_notify.py`

**Interfaces:**
- Consumes: `poll.Event`, `listener.load_env`.
- Produces: `notify.payload(e: Event) -> dict`, `notify.topic(base: str, e: Event) -> str` (`<base>/<id>/event`, or `<base>/deployer/event` when the event has no project), `notify.due(key: str, now: float, every: float = 86400) -> bool` (de-duplication record in `STATE_DIR/notified.json`), `notify.publish(env, events, client_factory=...) -> int`. Events are never retained. After each event the project's retained `<base>/<id>/state` is republished from the state file so the existing sensors stay right.
- Payload: `{"kind", "project", "name", "sha7", "previous7", "step", "reason", "log", "priority": "normal | high", "at"}`. `priority` is `high` only for `rollback_failed`. Kinds published: `rolled_back`, `rollback_failed`, `failed_before_switch`, `stale_hold`, `stuck`. `deployed` and `held` are not published as events.

- [ ] **Step 1: Write the failing tests:** `test_payload_has_only_the_listed_keys`, `test_rollback_failed_is_high_priority`, `test_deployed_and_held_are_not_published`, `test_stuck_is_due_once_per_24_hours_per_reason`, `test_events_are_published_unretained_qos_1`, `test_publish_failure_does_not_raise_and_is_logged` (the broker being down must not fail the poll; the heartbeat records `mqtt` in `problems`), and an extension of `tests/test_e2e.py` that publishes one event through the real mosquitto.
- [ ] **Step 2: Run** `python -m pytest tests/test_notify.py -q`. Expected: fails on import.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Write `docs/home-assistant.md`:** one automation, as YAML, triggered by MQTT on `homelab/deploy/+/event`, that calls a `notify.` service with a title and message built from the payload and a high-priority variant for `priority == "high"`. Use `notify.mobile_app_phone` as the placeholder service name.
- [ ] **Step 5: Run** `python -m pytest tests -q`. Expected: pass.
- [ ] **Step 6: Commit** `feat: publish deploy failures and deployer problems over MQTT`.

### Task 18: The hold switch

**Files:**
- Modify: `hadeploy/discovery.py`, `hadeploy/listener.py`, `hadeploy/validate.py`, `conf/mosquitto/accesscontrollist.example`, `README.md`
- Test: `tests/test_core.py` (discovery and validation sections), `tests/test_e2e.py`

**Interfaces:**
- Consumes: `holds.set`, `holds.clear`, `holds.get`.
- Produces: for each release-mode project, a `switch` discovery component `deploy_<oid>_hold` with command topic `<base>/<id>/hold/set` (payloads `ON`, `OFF`) and retained state topic `<base>/<id>/hold/state`; a `sensor` `deploy_<oid>_result` reading `result` from the state topic, with the whole state file as attributes. The listener sets a hold with `by="ha"` and reason `"Home Assistant switch"`, clears it on `OFF`, and republishes hold state on connect and after any change. `ha-deploy hold` and `release`, and a hold set by the poll, publish the same retained state through `notify`.

- [ ] **Step 1: Write the failing tests**

```python
def test_discovery_adds_hold_switch_only_for_release_projects(projects): ...
def test_hold_command_validation():      # retained message dropped; payload other than ON/OFF rejected; unknown project rejected
def test_listener_hold_round_trip(world):   # in test_e2e: publish ON -> hold.json exists with by == "ha" and state topic is ON; publish OFF -> cleared
```

- [ ] **Step 2: Run** `python -m pytest tests -q -k "hold_switch or hold_command or hold_round_trip"`. Expected: fail.
- [ ] **Step 3: Implement.** The hold topic has no `ts` field, so replay protection is the retained-message drop plus idempotence: setting a hold twice or clearing a missing one changes nothing.
- [ ] **Step 4: Run** `python -m pytest tests -q`. Expected: pass.
- [ ] **Step 5: Commit** `feat: hold switch in Home Assistant`.

---

## Not in this plan

- Retiring the `copy`, `node`, and `wheel` recipes and the installer guard. That waits until every project is in release mode.
- Converting any app, the Workbench sweep reading `STATUS_DIR`, and logwatch honouring the `.deploying` marker. Each consumes the formats fixed here: the manifest (Tasks 2 and 4), the state file (Task 10), and the marker (Task 10).
- Bumping `hadeploy.VERSION`: once per issue, in that issue's last commit, as a minor version step.
