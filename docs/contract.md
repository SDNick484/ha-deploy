# What a repo must provide for release mode

Release mode deploys every green merge to `main` from cron. A repo is deployable when it has a
`deploy/app.toml` manifest and meets the three rules below. This page is the contract: the
manifest format is read by `ha-deploy` for every app, so a field is never added, renamed, or
dropped without a new `schema` number.

The manifest is public. It holds no addresses, hostnames, or secrets, and the deployer never
reads an app's config file. What is host specific lives in the root-owned registry on the host
(`/etc/ha-deploy/projects.conf`), which maps a project id to a repo and pins what the manifest
may ask for.

## The three rules

1. **Build at a commit, unprivileged.** `build` turns the given SHA into a relocatable release
   tree without root, and without touching config or data. Network access is for package
   indexes only. The deployer adds the `COMMIT` file.
2. **Report it.** `/healthz` on loopback returns the contents of `COMMIT` as `commit`, read per
   request, with no login.
3. **Declare the system side.** Everything that needs root is in the manifest for
   `apply-system` to apply. The repo ships no root-run install code except its init script,
   which OpenRC runs.

Rollback needs nothing extra: it is the previous release directory plus the snapshot taken
before the deploy.

## The manifest: `deploy/app.toml`

```toml
schema = 1
service_user = "sample"
services = ["sample"]
apk_packages = ["python3"]
data_dirs = ["/var/lib/sample"]
snapshot_exclude = ["/var/lib/sample/cache"]
build = ["sh", "deploy/build.sh"]
migrate = ["/opt/sample/current/venv/bin/python", "-m", "sample.migrate"]
health_timeout_s = 60
ignore_paths = ["docs", "README.md"]

[init_scripts]
sample = "deploy/sample.initd"

[[cron]]
name = "backup"
period = "daily"
script = "deploy/backup.sh"
```

Unknown keys are an error, and so is a wrong type. The file is at most 64 KiB.

| Field | Required | Meaning |
|---|---|---|
| `schema` | yes | The integer `1`. Any other value is refused. |
| `service_user` | yes | The unprivileged user the services run as, for example `"sample"`. Matches `^[a-z_][a-z0-9_-]{0,31}$` and is never `root`, `deploy`, `deploy-build`, `deploy-fetch`, or a name that starts with `deploy-build-`. Must equal the registry's `user=`. |
| `services` | yes | Non-empty list of OpenRC service names, for example `["sample", "sample-worker"]`. Each matches `^[a-z0-9][a-z0-9._-]{0,63}$`. Every one must be in the registry's `service=`. |
| `init_scripts` | yes | Table of service name to the script's path in the repo, for example `sample = "deploy/sample.initd"`. Exactly one entry per service, no extras. Installed as `/etc/init.d/<service>`. |
| `apk_packages` | no | Alpine packages to install if missing, for example `["python3", "sqlite"]`. Each matches `^[a-z0-9][a-z0-9+._-]{0,63}$`. Packages are added, never removed, and a rollback never removes them. Default none. |
| `data_dirs` | yes | Absolute, normalised directories under `/var/lib/` that hold the app's state, for example `["/var/lib/sample"]`. Use `[]` for a stateless app. Each must equal or sit under an entry of the registry's `data=`. These are snapshotted before every deploy and restored on a failed one. SQLite copies in them are checked with `PRAGMA quick_check`, and a damaged copy fails the snapshot before the switch. |
| `snapshot_exclude` | no | Paths under `data_dirs` left out of snapshots, for example `["/var/lib/sample/cache"]`. Large, append-only content belongs here and stays covered by the nightly backup jobs. Default none. |
| `build` | yes | The argv of the build command, for example `["sh", "deploy/build.sh"]`. A non-empty list of non-empty strings, never a single shell string. |
| `migrate` | no | The argv of a command run as the service user before restart, for apps that do not migrate at start. Same shape as `build`. Default none. |
| `cron` | no | Array of tables `{name, period, script}`. `name` matches `^[a-z0-9][a-z0-9-]{0,39}$` and is unique in the manifest. `period` is one of `15min`, `hourly`, `daily`, `weekly`, `monthly`. `script` is a path in the repo, run from `/opt/<name>/current` as the service user. Installed as `/etc/periodic/<period>/<project id>-<name>`, so two apps can each have a `backup` job and neither can write the other's file. Cron files the deployer wrote for the project that leave the manifest are removed. A file named `<project id>-*` that something else installed (an app's own installer, a root-run backup) is left alone, unless the manifest claims that exact name. Default none. |
| `health_timeout_s` | no | How long to wait for health after a restart, an integer from 5 to 600. Default 60. The health URL itself is in the registry, not here. |
| `ignore_paths` | no | Repo paths whose changes alone do not need a deploy, for example `["docs", "README.md"]`. Commits that change only these are passed over when the poll picks the commit to judge and deploy, so they need no CI of their own: the newest commit that changes anything else is deployed once its own checks are green, or once a later commit that changes only these paths has passed the checks it lacks. A path counts only when both the head of the branch and the running release list it, so an entry you add takes effect once a release that has it runs. The project's own manifest (`deploy/app.toml`, or the path in the registry's `manifest=`), the init and cron scripts it names, and files named in its `build` or `migrate` always count as a change, whatever the list says. A path belongs here only when the running app does not need its new content from a release. Default none. |

Repo paths (`init_scripts` values, `cron` scripts, `ignore_paths`) are relative, normalised, and
stay inside the repo: no leading `/`, no `..`, no `//`, no trailing `/`.

Anything in `data_dirs`, `snapshot_exclude`, or the manifest's services or user that falls
outside the registry's pins fails the deploy before anything changes, with the notification
"needs a registry edit". Adding a service to an app is therefore one hand edit of the registry.

### Registry pins

The host registry holds the pins, one line per project. The release-mode keys are:

```
sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample service=sample user=sample health=http://127.0.0.1:8900/healthz checks="test (3.12),container"
```

| Key | Meaning |
|---|---|
| `mode=release` | Opt in. The default, `mode=recipe`, keeps the older `copy`, `node`, and `wheel` recipes. |
| `repo` | `owner/name` on GitHub. Root fetches it itself and builds only commits on `branch`. |
| `manifest` | The manifest's path in the repo, by the same rules as the repo paths above. Default `deploy/app.toml`. For [a second project from the same repository](#two-projects-from-one-repository). |
| `ssh_key` | A read-only deploy key under `/etc/ha-deploy/keys/`. Required for a private repository. |
| `user` | The one service user the manifest may name. |
| `service` | Comma separated service names the manifest may use. |
| `health` | The loopback health URL. |
| `data` | Comma separated directories under `/var/lib/`. Default `/var/lib/<basename of dest>`. |
| `checks` | Comma separated CI check names that must all have passed on a commit, in addition to every check that ran. Names may contain spaces. |

`recipe=`, `files=`, `noship=`, `venv=`, `guard=`, and `db_dir=` are not allowed in release mode.

### Checking a manifest

```
ha-deploy manifest-check deploy/app.toml
ha-deploy manifest-check deploy/app.toml --project sample
ha-deploy manifest-check --project sample
```

The first form checks the file alone and needs no registry, so a repo's own CI can run it. The
second also checks it against the pins of that project on the host. The third does the same with the
file that the project's registry line names, in the project's checkout. Exit status is 0 when the
manifest is valid and inside the pins, and 1 otherwise, with each problem on stderr.

## Two projects from one repository

A repository may ship a second service beside its app, such as an MCP sidecar, that runs as a user of its
own because it holds a narrower credential. A manifest has one `service_user`, so the sidecar is a second
project: the same `repo=`, and a manifest of its own that `manifest=` names.

`deploy/app.toml`, the app:

```toml
schema = 1
service_user = "sample"
services = ["sample"]
data_dirs = ["/var/lib/sample"]
build = ["sh", "deploy/build.sh"]
ignore_paths = ["mcp", "deploy/mcp"]

[init_scripts]
sample = "deploy/sample.initd"
```

`deploy/mcp/app.toml`, the sidecar:

```toml
schema = 1
service_user = "sample-mcp"
services = ["sample-mcp"]
data_dirs = ["/var/lib/sample-mcp"]
build = ["sh", "deploy/mcp/build.sh"]
ignore_paths = ["app.py", "templates", "static", "deploy"]

[init_scripts]
sample-mcp = "deploy/mcp/sample-mcp.initd"
```

The registry, one line each:

```
sample     name="Sample"     mode=release repo=example/app src=/srv/apps/app dest=/opt/sample service=sample user=sample health=http://127.0.0.1:8900/healthz
sample-mcp name="Sample MCP" mode=release repo=example/app manifest=deploy/mcp/app.toml src=/srv/apps/app-mcp dest=/opt/sample-mcp service=sample-mcp user=sample-mcp health=http://127.0.0.1:8905/healthz
```

- **Nothing else is shared.** The registry is refused, by the root helper too, when two projects of one
  repository have the same `dest`, `src`, `user`, or `health`, a `service` or a `data` directory in common, or
  a `src` or `data` directory inside the other's. Services that differ only after the first dot, such as
  `sample` and `sample.mcp`, count as the same, because OpenRC reads `/etc/conf.d/sample` for both. A line
  whose `manifest=` is not the default is held to this against every project in the registry, whatever its
  repository or mode. `ssh_key` may be the same, because GitHub takes a deploy key for one repository only.
- **Each is deployed by itself.** It has its own checkout, root's own copy of the repository, build user,
  releases, snapshots, state, bad list, and hold. `ignore_paths` is per manifest, so list in each what only the
  other one uses: a commit that changes only the app then does not deploy the sidecar, and the reverse. A
  manifest, and the scripts it names, always count for the project they belong to, and only for it, so the
  sidecar above may ignore all of `deploy`. A file there that the sidecar's build uses but its manifest does not
  name would be ignored too: then list the app's files one by one. A commit that changes both deploys both, one
  after the other, and one can fail and go back while the other stays. They must work with each other's
  previous release.
- **The sidecar's `/healthz` reports its own commit**, from the `COMMIT` of its own release
  (`/opt/sample-mcp/current/COMMIT`), on its own port. It never passes on the app's answer or reads the app's
  `COMMIT`: the two releases are often at different commits, and a borrowed answer would call a broken
  sidecar healthy, or a good one broken.
- **The sidecar must not import or execute code from the app's release**, nor use its venv. A deploy of the
  app would change the sidecar's code without its dependencies, its health check, or its rollback. What both
  need goes into both builds from the repo. To reach the app's data, it asks the app over its API.
- **The id decides who owns a cron file.** With the ids `sample` and `sample-mcp`, the file `sample-mcp-backup`
  belongs to `sample-mcp`. If the app has a job named `mcp-backup`, give the sidecar an id that does not start
  that way, or every deploy and rollback of the app fails at `apply_system`.
- A changed `manifest=` counts from the next commit that is built. A release that exists is not built again.

## The build

`build` runs as an unprivileged user that belongs to this project alone, `deploy-build-<project id>`,
never as root, never as the deployer, and never as the user another project's build runs as. The
deployer creates the user.

- The working directory is a read-only export of the commit (the equivalent of `git archive`),
  in a scratch directory that is emptied before and after the build.
- The environment holds only `PATH`, `HOME`, `HADEPLOY_OUT`, and `HADEPLOY_SHA`. No credentials
  are available to it.
- `HADEPLOY_OUT` is an empty directory. Everything the app needs to run goes there. It is the
  whole release: nothing outside it is shipped.
- `HADEPLOY_SHA` is the full 40 character commit being built.
- Before the source is unpacked, the filesystems holding the releases and the build scratch
  directory must each have 1 GiB free. If not, the build is refused with the path, what is free,
  and what is needed; like any failed build, that marks the commit bad, so it is deployed by hand
  once space is freed.
- The build runs at lowered CPU priority (nice 10) and in the idle I/O class, inherited by
  everything it starts, so the apps on a small host keep answering. A host that cannot set the I/O
  class builds without it. `migrate` and the SQLite backup keep normal priority.
- The build has a 15 minute limit. It runs in its own session, and at the limit its whole process
  group is killed.
- Nothing the build starts outlives it. When the build ends, whether it passed, failed, or ran out
  of time, every process still running as the build user is killed, before the output is read. A
  build that starts a server or daemon to test against must stop it before it exits, and must not
  expect it to be there afterwards.
- The output must be **relocatable**: it is built in one place and run from
  `/opt/<name>/releases/<sha>`. A Python app builds a venv inside `HADEPLOY_OUT` and starts with
  `/opt/<name>/current/venv/bin/python -m <module>`, never through a console script, because a
  console script's first line records the build-time path of the interpreter. Create the venv
  with `python3 -m venv --copies`: a default venv links `bin/python3` to `/usr/bin/python3`,
  which leaves the tree and is refused.
- The output is checked before it is installed. Links that leave the tree, device nodes, FIFOs,
  and sockets are refused, setuid and setgid bits are dropped, and the size is capped at 2 GiB.
  An absolute link into `HADEPLOY_OUT` is rewritten as a relative one. The output must not
  contain a top-level `COMMIT` or `.ha-deploy`: the deployer writes those.
- The init and cron scripts the manifest names are copied into the release from the commit, at
  their repo paths, whatever the build wrote there. Cron scripts must be executable in git.

## The release layout

```
/opt/<name>/releases/<sha>/      one directory per release, root-owned, read-only to the app
    COMMIT                       the SHA, a newline, then owner/name, and a newline
    .ha-deploy/app.toml          the manifest this release was built and applied with
    ...                          the build output
/opt/<name>/current              a link to the running release
```

The deployer keeps the current and the previous release directories, and the last 5 snapshots.
Before a snapshot, the backup filesystem must have free the size of the project's newest snapshot
plus 128 MiB, or 256 MiB when there is none yet; if not, the deploy fails before the switch.
The init script runs the app from `/opt/<name>/current`.

An init script that follows this layout:

```sh
#!/sbin/openrc-run
description="Sample"
command=/opt/sample/current/venv/bin/python
command_args="-m sample"
command_user="sample:sample"
command_background=true
pidfile=/run/sample.pid
directory=/opt/sample/current
```

## `/healthz`

`GET` on the registry's health URL, on loopback, must answer without a login:

```json
{"status": "ok", "commit": "0123456789abcdef0123456789abcdef01234567"}
```

- The status is 200, or 503 when the app is degraded for a reason a rollback cannot fix (an
  upstream device that is off). A 503 with the right `commit` still counts as deployed.
- `commit` is the full 40 character SHA, the first line of `COMMIT`, read on every request and
  never cached or baked in at build time.
- The deployer reads at most 4 KB of the response and keeps nothing from it except that commit.

The deployer compares `commit` with the SHA it deployed and reports one verdict: `CURRENT`
(match), `MISMATCH` (a different commit), `NO_COMMIT` (an answer with no usable commit), or
`UNREACHABLE` (no answer within `health_timeout_s`).

## Rehearsing an installer change in CI

The deployer only deploys green commits, so a repo's CI is what keeps an untested change to the
install path off the host. The repo's CI runs, on an Alpine image of the host's release:

1. **Fresh:** build and install with the new code. It must finish and answer `/healthz` with the
   commit.
2. **Over the previous release:** install the previous `main`, write a marker into the config
   and into the data directory, then install the new commit. It must finish, and both markers
   must survive.

Name the job in the registry's `checks=` so a deploy waits for it. What CI cannot show (the real
init system as PID 1, the real network, real data) is covered by the automatic rollback.
