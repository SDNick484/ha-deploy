# ha-deploy

Deploy control plane for the self-hosted apps on one Alpine host, driven from a
Home Assistant dashboard over MQTT. No SSH from HA, no `shell_command`.

```
HA button ──MQTT──▶ homelab/deploy/<id>/set ──▶ ha-deploy listener (user deploy)
                                                  │ git fetch/pull, build (unprivileged)
                                                  │ doas ha-deploy-root promote <id>   (root, fixed code)
                                                  │ doas rc-service <svc> restart
HA sensors ◀──MQTT── homelab/deploy/<id>/state (retained JSON) ◀┘
```

## Actions

| action   | what it does |
|----------|--------------|
| status   | `git fetch` (refs only), HEAD / behind / dirty, `rc-service status`, health probe |
| pull     | refuses on a dirty tree or wrong branch; `fetch` + `merge --ff-only origin/main` |
| build    | installer guard, then builds the artifact, as the project's build user (no install) |
| restart  | `rc-service <svc> restart` for each service, then the health check |
| deploy   | pull → guard → build → DB snapshot + promote → restart → health; stops at the first failure (release mode: [below](#release-mode-deploy-rollback-and-adopt)) |
| rollback | back to the SHA that was live before the last successful deploy, then build → promote → restart |

One job per project at a time: a second command while one runs is **rejected** (and shown
in the state's `rejected` field), never queued. Across projects, jobs other than `status`
take a global lock, so only one build runs at a time on the 2-core container.

**Installer guard.** HA only ships application code. If the diff from the deployed commit
touches `installer/`, `deploy/`, `install/`, `ops/`, Python requirements, `pyproject.toml`
dependencies (wheel/copy) or Node dependencies (copy), or adds a new top-level module that
isn't in `files=`, the job fails and tells you to run the repo's own installer once by hand, from a
clone that belongs to root and not from the checkout `deploy` owns, then
`ha-deploy baseline <id> --sha HEAD`.

For `copy` and `node` the guard also checks the registry, because only the entries in
`files=` are archived. A shippable top-level entry that `files=` doesn't list (a `.py`,
`.js`, `.mjs`, `.html` or `.sh` file, or `templates/`, `static/`, `src/`, `public/`) is left
behind, so the job fails when one is **new** in the diff or **changed** in it:
`<name>: changed but not in files= for <id>; add it to the registry`. The fix is a registry
edit (add it to `files=`, `rc-service ha-deploy reload`, run the action again), not an
installer run. `tests/`, `docs/`, `.github/`, README and LICENSE never count, and entries
the diff deletes are ignored (a deleted path can't go in `files=`). A name that is
deliberately not deployed goes in `noship="a.py b.py"` on the project's registry line; that
silences both this check and the lint below.

`ha-deploy check` runs the same test as a **registry lint**: for each copy/node project with
a checkout, it warns about shippable top-level entries tracked at HEAD that neither `files=`
nor `noship=` covers, so a forgotten module shows up before a deploy trips over it. The
warnings never change its exit status.

**Recipes.** `copy`: `git archive` of `files=` overlaid into `/opt/<dest>` (other entries,
such as a venv, are left alone). `node`: `npm ci --omit=dev`, then the same overlay
plus `node_modules`. `wheel`: `pip wheel --no-deps`, then the root helper unpacks the wheel into the existing venv itself
(`hadeploy/wheel.py`, with the result `pip install --no-deps --no-index` would give). It never
runs the venv's `pip` or `python`, whose `.pth` files and packages come from earlier builds. No
app-repo code runs as root.

`npm ci`, `pip wheel`, and the project's `test=` run code from the repository and its dependencies, so
they do not run as `deploy`, which holds the broker password, the GitHub token, and the deploy keys. The
root verb `build <id>` runs them as the project's own user `deploy-build-<id>`, created when missing, in
a scratch copy of the commit (no `.git`, and nothing untracked) with only `PATH`, `HOME`, `LANG`, and
`PIP_DISABLE_PIP_VERSION_CHECK` set. Each may take 15 minutes, and all of them 30. When they end, every
process of that user is killed and the scratch is removed. Only `node_modules` or the wheel comes back;
the files in `files=` come from the commit, not from what the build made of them. `npm` starts without a
cache each time.

A wheel deploy stops and asks you to recreate the venv with the repo's installer when the venv
no longer fits: its Python is gone or was upgraded to another version, or the app was installed
there by an old setuptools (`.egg-info`, `.egg-link`).

## Security note: broker ACLs

The HA Mosquitto app currently treats every login as a superuser, so a broker ACL cannot
stop other MQTT clients from publishing to `homelab/deploy/+/set`. See
`conf/mosquitto/README.md`. The listener's own checks are what bound the impact: over MQTT, a
release-mode deploy takes only a commit the poll itself would deploy, and the hold switch lifts only a
hold that it set. `ha-deploy run` and `ha-deploy release` on the host are not limited. A broker login can
still restart an app, roll it back to the previous release, and hold it, and install the image that waits
for a compose project, or hold one that has `auto=yes`. A recipe-mode project has no
holds, no bad list, and no CI check, so a deploy over MQTT takes the head of its branch there.
A least-privilege ACL for when that changes ships as `conf/mosquitto/accesscontrollist.example`
(plus `acl.conf.example`): copy each to the name without `.example` (gitignored), edit the
users, then install it as described there.

## Topics

| topic | retained | who publishes |
|---|---|---|
| `homelab/deploy/<id>/set` | never | HA (buttons, and Install of a compose project) |
| `homelab/deploy/<id>/state` | yes | listener, poll |
| `homelab/deploy/self/state` | yes | listener, poll (the update entity for ha-deploy itself) |
| `homelab/deploy/availability` | yes (LWT `offline`) | listener |
| `homeassistant/device/<DEVICE_ID>/config` | yes | listener (discovery), and poll when a compose project changed |

Command payload: `{"action": "deploy", "request_id": "ha-…", "ts": 1794…}`. Dropped and
logged: retained messages, `ts` older than 30 s (or >5 s in the future), unknown project or
action, malformed JSON, the action that ended on this project less than 60 s ago, and a project's
21st command within an hour. The last two do not count `status`, and do not apply to `ha-deploy run`
on the host. A compose project takes only `upgrade`, and there `offer` may stand in for `ts` (see
[Compose projects](#who-starts-an-upgrade)).

The state never carries what a job printed, because every login of the broker can read the message and
it is retained: `log` is an empty list, and `logfile` names the job log on the host. `PUBLISH_LOG=1` in
`/etc/ha-deploy/ha-deploy.env` puts the last 20 lines in `log`, for a broker whose every login you would
show them to; restart the listener after changing it. `error`, one line on why the job failed, is always
there, and can quote git's own message.

## Entities (per project `<oid>` = id with `-` → `_`)

`button.deploy_<oid>_{status,pull,build,restart,deploy,rollback}`,
`sensor.deploy_<oid>_status` (attributes = state JSON), `sensor.deploy_<oid>_commit`,
`sensor.deploy_<oid>_last_run`, `binary_sensor.deploy_<oid>_update` (on while `origin/<branch>` is
not what is deployed; for a release-mode project it is off when the poll found that only
`ignore_paths` changed).

A compose project has none of these and no buttons: `sensor.deploy_<oid>_status` is the state of its
containers, and `update.deploy_<oid>` shows when a newer image is available and installs it (see
[Compose projects](#compose-projects)). It also has the hold switch and the result sensor of a release-mode
project.

One more entity belongs to the device, not to a project: `update.deploy_self`, which shows when
ha-deploy itself is behind a green `main` (see [Knowing when ha-deploy is behind](#knowing-when-ha-deploy-is-behind)).

## Files on the host

| path | owner | what |
|---|---|---|
| `/usr/local/src/ha-deploy` | root | this repo, the checkout `install.sh` runs from; it refuses one that another user could change |
| `/opt/ha-deploy/{lib,bin,venv}` | root | installed code |
| `/opt/ha-deploy/COMMIT` | root 0644 | written by `install.sh`: the commit it installed from (SHA, checkout path, and `owner/name`, one per line); absent when the checkout was dirty or not a GitHub clone |
| `/etc/ha-deploy/projects.conf` | root 0644 | registry |
| `/etc/ha-deploy/ha-deploy.env` | root:deploy 0640 | MQTT settings (broker, login, `MQTT_TLS`, `MQTT_CA`, `PUBLISH_LOG`) |
| `/etc/ha-deploy/keys/` | deploy 0600 | read-only GitHub deploy keys (private repos) |
| `/etc/doas.d/ha-deploy.conf` | root 0400 | generated: per project either `promote <id>`, with `build <id>` when the project has something to run (recipe mode), or the six release verbs below (release mode), plus `rc-service <svc> restart` and `status`; or `compose-inspect`, `compose-upgrade`, `compose-rollback`, and `compose-confirm <id>` (compose mode) |
| `/etc/init.d/ha-deploy` | root | OpenRC service |
| `/var/lib/ha-deploy/<id>/state.json` | deploy | deployed SHA, previous SHA, last job; release mode: the names of the last 5 snapshots, and what the poll remembers about the head it saw last (`target_seen`, `held_notified`, `ignored_head`, `candidate`); compose mode: which new image digests were already reported (`image_told`), when each was first seen (`image_seen`), and which failed here (`image_bad`) |
| `/var/lib/ha-deploy/<id>/state.json.damaged` | deploy | the last `state.json` that was empty, cut short, or not a JSON object; kept when it is found so the deployed SHA can be recovered by hand (a newer one replaces it) |
| `/var/lib/ha-deploy/<id>/state.lock`, `/var/lib/ha-deploy/<id>/status.lock` | deploy 0600 | locks held while `state.json` and the public state file are changed |
| `/var/lib/ha-deploy/<id>/hold.json` | deploy | release and compose mode: the hold, when there is one |
| `/var/lib/ha-deploy/poll.json` | deploy | when each `stuck` and `stale_hold` event was last sent, and what the image registries answered in the last hour (`compose`) |
| `/var/lib/ha-deploy/outbox.json` | deploy | events the broker did not acknowledge, resent by the next poll run |
| `/etc/crontabs/deploy` | root 0600 | the poll's cron line; created once by `install.sh`, never overwritten |
| `/etc/logrotate.d/ha-deploy` | root | rotation of `listener.log` and `poll.log`, weekly or once one passes 10 MB at the daily run; written by `install.sh`, checked with `logrotate -d` |
| `/var/lib/ha-deploy/artifacts/<id>/` | deploy | recipe mode: the built artifact; release mode: `request.json` for the root verbs |
| `/var/lib/ha-deploy-root/` | root 0700 | staging for what the root helper copies out of `artifacts/` |
| `/var/lib/ha-deploy-build/<id>/` | root 0711, job dir root:deploy-build-`<id>` 0750 | build scratch: `src/` (release mode: root, read-only; recipe mode: `deploy-build-<id>` 0700), `out/` and `home/` (`deploy-build-<id>` 0700); removed after every build |
| `/var/lib/ha-deploy-fetch/<id>.git` | root 0711, repo deploy-fetch 0700 | release mode: root's own copy of the pinned repository, which the `build` verb fetches and builds from; safe to delete, the next build fetches it again |
| `/var/lib/ha-deploy-status/` | deploy 0755 | public state: `<id>.json` (release and compose mode, files 0644), `<id>.deploying` while a deploy runs, `heartbeat.json`, `self.json` (whether ha-deploy is behind a green `main`; see [Knowing when ha-deploy is behind](#knowing-when-ha-deploy-is-behind)), and `registry.json` (every project's mode; see [Registry summary](#registry-summary)) |
| `/opt/<name>/releases/<sha>/` | root 0755 | release mode: one built release, with `COMMIT` and `.ha-deploy/app.toml`; the current and previous ones are kept |
| `/opt/<name>/current` | root | release mode: link to `releases/<sha>`, switched atomically |
| `/var/backups/ha-deploy/<id>/` | root 0700 | pre-deploy snapshots (the last 5, and the first of each day for 7 days): SQLite files in recipe mode, whole data directories in release mode |
| `/var/backups/ha-deploy/<id>/init.d/` | root 0700 | release mode: the init scripts `adopt` replaced, kept for a hand recovery |
| `/var/lib/ha-deploy-compose/<id>/` | root 0700 | compose mode: `state.json` (what the last upgrade replaced, the images kept for a way back, and the ones pulled here), `override.yaml` (after a rollback: the images that were put back, by digest), `last.log` (what the docker commands of the last upgrade and the containers it replaced printed; can hold secrets), and `lock`; made by the first upgrade |
| the file a registry line's `compose=` names, its directory, and a `.env` in it | root, not writable by group or others | compose mode: yours; ha-deploy reads it as root and never writes it |
| `/var/log/ha-deploy/listener.log`, `/var/log/ha-deploy/<id>/` | deploy | listener and per-job logs; per project, the newest 200 job logs and the newest 20 of `status`, for at most 90 days |

## Trust model

`deploy` runs the jobs and is never root. Its only root access is the doas rules generated from
the root-owned registry, each with exact arguments: `ha-deploy-root <verb> <id>` and
`rc-service <svc> restart|status`. The helper takes a verb and a registered id and nothing else.
In recipe mode the verbs are `build`, which runs what the repository brings as the project's build user
(see [Recipes](#actions)), and `promote`. Everything `deploy` can write (`/var/lib/ha-deploy/artifacts/<id>/`) is hostile input: it is
opened without following links, size-capped, and copied into root-only staging first. No code
from an app repository runs as root, except a release-mode app's init script, which OpenRC runs.
That script is why root does not take a release's source from `deploy`: the helper fetches the
repository and branch that the registry pins, and builds only a commit that is on that branch. Who
can push to that branch can therefore run code as root on this host. `deploy` cannot.

The helper's fetch goes over https, or over ssh with the project's `ssh_key=`, which a private
repository needs. It checks GitHub's host keys against the ones built into ha-deploy. A proxy goes
in `/etc/gitconfig`. After a force push, a commit that left the branch can be rolled back to only
while its release directory is still there.

Release mode adds six verbs. `deploy` names the commit in `artifacts/<id>/request.json`
(`{"id", "sha", "snapshot"}`), because a doas rule cannot carry it.

| verb | what it does |
|---|---|
| `build` | Refuses to start with less than 1 GiB free on the filesystem of the releases or of the build scratch directory. Fetches the registry's `repo=` and `branch=` from GitHub as `deploy-fetch`, refuses a SHA that is not on that branch, unpacks it read-only, checks the manifest (`deploy/app.toml`, or the path in `manifest=`) against the registry's pins before running anything, then runs the manifest's `build` as the project's own build user, `deploy-build-<id>` (created when missing; an id over 19 characters is hashed in the name), with only `PATH`, `HOME`, `HADEPLOY_OUT`, and `HADEPLOY_SHA` set, for at most 15 minutes at lowered CPU priority and idle I/O priority, then kills every process still running as that user and removes a crontab it left. The output is copied, never moved, into a new root-owned `releases/<sha>`: links that leave the tree, anything that is not a file, directory, or link, files the build user did not write, and more than 2 GiB are refused, and setuid bits are dropped. Prints `exists` when that release is already built. |
| `apply-system` | From the requested release's manifest: creates the service user and group when missing, adds missing apk packages (never removes one), installs init scripts as `/etc/init.d/<service>`, writes `/etc/periodic/<period>/<id>-<name>` cron files that run the script from `current` as the service user, removes cron files it wrote for this project that left the manifest (never a file someone else installed, whatever its name), and creates missing data and log directories (never re-owning one). Prints `{"changed": [...]}`. Never runs `rc-update`. |
| `snapshot` | Refuses to start unless the backup filesystem has the newest snapshot's size plus 128 MiB free (256 MiB when there is none). Copies each data directory of the running release to `/var/backups/ha-deploy/<id>/<name>/<n>/`, stopping when less than 64 MiB would be left free, and keeping 5, the first of each of the last 7 days, and the one the request names, if any. SQLite files go through the online backup API, run as the service user, so a link planted under a database name reaches nothing the app cannot already read. Other files keep owner and mode; links, sockets, FIFOs, and devices are never followed or copied. Prints the name, `<YYYYmmdd>-<HHMMSS>-<sha7>`. |
| `restore` | Stops the project's services, then makes each data directory match the requested snapshot (except `snapshot_exclude`) through directory descriptors, writing each file under a fresh name and renaming it into place, so it never writes through a link. Leaves the services stopped. |
| `activate` | Points `/opt/<name>/current` at the requested release with a rename, and removes release directories other than the new and the previous one. |
| `migrate` | Runs the manifest's `migrate` as the service user in the requested release, or prints `no migrate`. |

`ha-deploy-root <verb> <id> <anything else>` exits 2; an unknown or recipe-mode id exits 1.

A compose project has four verbs. `deploy` is not in the `docker` group and cannot reach the Docker socket,
because either is as good as root. Each verb takes a registered id and nothing else, checks who can write the
compose file before anything runs, and runs fixed `docker` commands without a shell, each with a time limit
that kills it. Nothing `deploy` can write decides what they do: that is the registry line, the compose file, and
root's own record in `/var/lib/ha-deploy-compose/<id>/`. What the compose file, the engine, or a container says
beyond names, digests, and states can hold secrets, so it goes to a log only root can read and not into an
error.

| verb | what it does |
|---|---|
| `compose-inspect` | Only reads, within a minute. Prints image references, digests, and container states, why an upgrade would be refused, and whether one was left unfinished. |
| `compose-upgrade` | Refuses what [An upgrade](#an-upgrade) lists. Keeps a hold of the images that run, pulls the images of the registered services within 15 minutes and only with enough free disk space, and recreates the services whose image changed. Prints a JSON line per service. |
| `compose-rollback` | Recreates what the last upgrade changed from the images that ran before it, by digest. Called twice, it goes back one more upgrade when there is one on record, and never further than what is still on record. |
| `compose-confirm` | Closes an upgrade that is healthy, and removes images that ha-deploy pulled or replaced and that are not needed any more: one by one, never by force, and never with a `prune`. |

So whoever takes over `deploy` can pull the newest image of a registered project and switch between it and the
one before, which it may do anyway, and cannot choose another image, project, file, or option.

What an upgrade trusts is another matter. **The image behind a floating tag is its publisher's code, and it runs
with whatever the compose file grants it**: the host's network, its files, or, with a mounted Docker socket, root
on this host. Pressing Install runs whatever the tag points at then. With `auto=yes` a push to that tag reaches
this host without anybody looking, an hour later. Signatures are not verified; that the image is healthy is all
that is checked, and a malicious one would be. Leave `auto=no` for a project with host networking, a mounted
Docker socket, or privileges, unless its publisher is as trusted as root here. An upgrade never changes the
compose file, so an image cannot grant itself more than the file does.

## Release mode: deploy, rollback, and adopt

A release-mode project (`mode=release` in the registry; see `docs/contract.md`) is deployed from
`deploy/app.toml` in its repo, or the manifest that `manifest=` names, instead of a recipe. `ha-deploy run <id> deploy` deploys the head of
`origin/<branch>`, whatever its CI, the bad list, or a hold says. The Home Assistant deploy button takes
what the poll would deploy now (see [the poll](#release-mode-continuous-deploys-poll)), without waiting
for the next run: it is refused while the project is held, or while that commit is marked bad, not
green, or on a pull request with the `hold-deploy` label. The state's `error` says which. Both do this:

| step | as | what |
|---|---|---|
| fetch | deploy | `git fetch`, to see what is new |
| build | root verb | fetch that SHA from the pinned repository again, as `deploy-fetch`, and build it as `deploy-build-<id>` into `/opt/<name>/releases/<sha>` |
| apply_system | root verb | the manifest's user, packages, init scripts, cron files, and directories |
| snapshot | root verb | the data directories, while the old release still serves |
| activate | root verb | `current` now points at the new release |
| migrate | root verb | the manifest's `migrate`, as the service user |
| restart | doas | `rc-service <service> restart` for each service in the manifest |
| verify | deploy | the health URL must report the SHA within the manifest's `health_timeout_s` |

A failure up to `snapshot` changes nothing that is running (the old release's system side is
applied again if `apply_system` had started). A failure from `activate` on rolls back: `current`
goes back, the old release's system side is applied again, the snapshot is restored, the services
restart, and health must report the old SHA. Either way the new SHA is marked bad and is never
deployed automatically again. A rollback that does not end healthy is `rollback_failed`: the app
is left for a person, and the state file says so.

`ha-deploy run <id> rollback` (or the rollback button) goes back to the previous release with the
newest snapshot taken while that release was running, so the app no longer has the writes made since
the last deploy; the release it leaves is marked bad. The data as it was is snapshotted first, and the
log names that snapshot. The button, unlike the command, refuses a previous release that is marked bad;
a hold does not stop a rollback. If the snapshot fails, as it does for a damaged database, the log says so and the
rollback goes on. `build` builds the head of `origin/<branch>` without
switching to it.

Every result lands in `/var/lib/ha-deploy-status/<id>.json` (the schema is in
`hadeploy/status.py`; Workbench and logwatch read it), and the private `state.json` keeps the
fields the Home Assistant sensors show.

### Adopting an installed app (attended)

The first release-mode deploy has nothing to roll back to, so it is done by hand, once per app:

1. In the repo: add `deploy/app.toml` and an init script that runs the app from
   `/opt/<name>/current`, and make `/healthz` report the commit (see `docs/contract.md`). Merge.
2. As root, change the app's line in `/etc/ha-deploy/projects.conf` to release mode, check it,
   and reload: `vim /etc/ha-deploy/projects.conf`, then
   `su -s /bin/sh deploy -c 'ha-deploy manifest-check /srv/<group>/<repo>/deploy/app.toml --project <id>'`
   (after a `git -C /srv/<group>/<repo> pull --ff-only` as deploy), then `rc-service ha-deploy reload`.
3. `su -s /bin/sh deploy -c 'ha-deploy adopt <id>'`. It reads the commit the running app reports
   on its health URL; when the old install reports none, pass the installed commit with
   `--sha <sha>`. It prints each step: fetch, build, apply_system (which installs the new init
   script, after saving the old one under `/var/backups/ha-deploy/<id>/init.d/`), snapshot, activate,
   migrate, restart, verify.
4. On success the state file says `adopted` and automatic deploys can start. Make sure the
   service starts at boot, which stays a hand step: `rc-update add <service> default`.
5. The old install's files are still in `/opt/<name>` beside `releases/` and `current`. Remove
   them by hand once the app has run from `current` for a while.

On a failure `adopt` stops and undoes nothing. Its last lines say what to put back: the saved
init scripts (copy each to `/etc/init.d/<service>` as root), the snapshot of
the data taken before the switch (`/var/backups/ha-deploy/<id>/<name>/`), and the services to
restart. Fix the cause and run `adopt` again; it is refused only once a release is running.

### When a release-mode app is stuck

`rollback_failed`, a `current` link that disagrees with the state file, a commit on the `bad`
list that should be retried, a failed `adopt`, and a silent poll each have a short section in
[docs/runbook.md](docs/runbook.md). `ha-deploy reset <id>` is the supported way to clear the state
file's `running`, `target`, and `waiting` so `adopt` is accepted again: it takes the project's job
lock (exit 3 when a job is running), prints what the state file and `<dest>/current` say, asks
for confirmation (`--yes` skips it, and without a terminal `--yes` is required), and keeps
`previous`, `bad`, `result`, and the hold. It touches nothing under the destination, the backups,
or `/etc`.

## Release mode: continuous deploys (poll)

Once a release-mode app is adopted, `ha-deploy poll` deploys every green merge to its branch.
`install.sh` creates `/etc/crontabs/deploy` (only when it is absent) with one line that runs it
every 5 minutes as `deploy` and appends to `/var/log/ha-deploy/poll.log` (rotated weekly, or at 10 MB). It
needs busybox `crond` running: `rc-update add crond default && rc-service crond start`. The
weekly log rotation (`logrotate`, installed by `install.sh`) also depends on `crond`, as does the
daily cleanup of per-job logs. `install.sh` prints a note when `crond` is not running.

For each adopted release-mode project one run asks the remote for the branch head
(`git ls-remote`) and then:

| situation | what happens |
|---|---|
| head is what is running | nothing, with no fetch and no GitHub call |
| head is on the state file's `bad` list | nothing; a failed SHA is never retried by the poll |
| the project's manifest at the head is missing or invalid (or, in a project with `ignore_paths`, outside the registry pins) | `waiting` is `needs_registry_edit` and a `stuck` event, without waiting for CI; nothing is built |
| every changed file is under the manifest's `ignore_paths` | `running` is kept, `result` becomes `current`, nothing deploys, with no GitHub call |

Otherwise the run picks the **candidate**, the one commit it judges and may deploy, and then:

| situation | what happens |
|---|---|
| candidate is on the `bad` list | nothing, and no older commit is tried in its place |
| the project is held | the target is recorded and reported once; nothing deploys |
| CI is `failed` | `waiting` is `ci_failed`, quietly |
| CI is `pending` | `waiting` is `ci_pending` and a `stuck` event is sent once it has been pending for 2 hours |
| CI is `missing` (no check runs, or a name in `checks=` never ran) | `waiting` is `ci_missing` at once, and a `stuck` event after 2 hours |
| GitHub did not answer usefully (403, 429, 5xx, timeout, bad body) | treated as "wait", never as green or failed; `waiting` is `github_unreachable` from the second run in a row, and a `stuck` event after 1 hour of it |
| GitHub rejects `GITHUB_TOKEN` (401) | `waiting` is `token_rejected` and a `stuck` event; nothing deploys until the token is replaced or removed |
| the merged pull request carries the `hold-deploy` label | a hold is set (by `label`, naming the PR) and nothing deploys |
| the project's manifest at the candidate is outside the registry pins | `waiting` is `needs_registry_edit` and a `stuck` event; nothing is built |
| otherwise | `release.deploy` of the candidate, then an event for what came back |

The candidate is the newest commit that changes something outside `ignore_paths`, looking only at
the branch's own line of commits (the first parent of each merge, so a merge counts as what it
brought in). Without `ignore_paths` it is the head. With them, an app that commits its own data to
the branch does not block its own deploys: the data commits, which usually have no CI at all, are
passed over, and `target`, the CI state, the `hold-deploy` label, and the 2 hour clock all belong to
the code commit below them. The head is judged instead, by its own CI, when the history gives no
clear answer: the running commit is not part of the branch or of the candidate, git cannot read the
history, or none of the newest 1000 commits is a candidate (`poll.log` says which). Three things are
never deployed by the poll:

- an older commit in place of a failed candidate;
- a candidate whose code already failed or was rolled back as part of a later commit, for example a
  data commit that was deployed with the button;
- in a project with `ignore_paths`, a head that is older than what is running (a `deploy_refused`
  event says so).

Finding the candidate takes one `git fetch` per new head, held projects included; the answer is
remembered, so an unchanged head costs one `git ls-remote` and the GitHub calls for the candidate.

Only the newest candidate is considered: two merges during one deploy cost one deploy. A commit is
green only when every check run on it (the newest per name) has completed with `success`,
`neutral`, or `skipped`, and every name in the project's `checks=` is among them.

A candidate that is not green itself also counts as green when a commit after it tested the same code.
Many workflows cancel a run when the next commit is pushed, so a code change followed at once by a
change to the docs may never get a finished run of its own. The commits after the candidate change
only `ignore_paths`, so the poll asks about the newest 5 of them (up to 5 more GitHub calls per run,
only while the candidate is not green). One of them has to be green itself, and to have passed, with
`success`, every check that failed, was cancelled, has not finished, or is absent although `checks=`
names it. The candidate is still what is deployed. A candidate with no check runs at all needs a
`checks=` in the registry for this: without it, nothing says which checks matter.

Two projects from one repository are judged one by one, each by its own manifest, `checks=`, bad list, and hold,
and each asks GitHub for itself. A pull request with the `hold-deploy` label holds each project it changes.

A run holds the global build lock without waiting, so a run that starts while another (or a
button deploy) is going exits quietly. The lock file carries the pid and start time of a poll
run; a later run that finds it held for more than 30 minutes sends a `stuck` event. A completed
run writes `heartbeat.json` (`ok` is false while anything is stuck). `stuck` events are sent at
most once per 24 hours per reason: `lock_held`, `token_rejected`, `github_unreachable`,
`ci_pending`, `ci_missing`, `needs_registry_edit`, `dirty_checkout` (the checkout has local
changes), `deploy_refused` (for example the `current` link does not match the state file, or the head
is older than what is running), and
`internal_error`. Events are returned by `run_once`, printed by `ha-deploy poll`, and then
published over MQTT (next section).

### Events over MQTT

After a run, `ha-deploy poll` connects to the broker once and publishes an event, never retained,
at QoS 1, on `<base>/<id>/event` (or `<base>/deployer/event` when the problem is the deployer's own)
for `rolled_back`, `rollback_failed` (priority `high`), `failed_before_switch`, `stale_hold`,
`stuck`, and `image_available` (a compose project's tag points at a newer image; sent once for each image
and digest). An upgrade of a compose project ends in the same `rolled_back`, `rollback_failed`, and
`failed_before_switch`, with what failed in `reason`; those also go out when the Install button or `ha-deploy
run` started it. A successful deploy stays silent. It also republishes the retained
`<base>/<id>/state` of every project it sent an event for, and of every project whose state file
changed during the run, so the Home Assistant sensors do not lag behind a deploy the poll made.
`docs/home-assistant.md` has the payload keys and the example automation that sends them to a phone.

Whether an event is sent again is decided only by the poll (its once per 24 hours per reason rule
in `poll.json`, and the digests it already reported in a compose project's `state.json`); the publisher sends every event it is given. A broker that cannot be reached never
fails a run: the failure is logged, and an event that could not be delivered (no connection, or no
acknowledgement) is queued in `/var/lib/ha-deploy/outbox.json` with its original `at`. Every poll
run, even an idle one, sends the outbox first, oldest first, and removes an entry only once the
broker acknowledged it; an idle run with an empty outbox does not connect. The outbox keeps at most
50 events (the oldest are dropped) and nothing older than 7 days, and logs each drop. While it is
not empty the heartbeat has `mqtt` in its `problems`. It holds only the topic and the payload keys
listed in `docs/home-assistant.md`. The `ha-deploy` login needs write access to `<base>/+/event`;
see `conf/mosquitto/accesscontrollist.example`.

Setting it up on the host (the owner's step):

1. Make a read-only fine-grained GitHub token for the deployed repositories (Metadata, Checks,
   and Pull requests: read) and put it in `/etc/ha-deploy/ha-deploy.env` as `GITHUB_TOKEN=`
   (`vim /etc/ha-deploy/ha-deploy.env`; the file is `root:deploy 0640`). A public repository
   also works without a token, at GitHub's lower rate limit. A rejected token is reported as a
   `stuck` event that names `GITHUB_TOKEN`; its value is never logged or sent anywhere.
2. Check what a run would do without doing it:
   `su -s /bin/sh deploy -c 'ha-deploy poll --dry-run'`. It reads git and GitHub, prints
   `would_deploy`, `held`, and `stuck` events, and writes and deploys nothing. The `sha` of
   `would_deploy` is the candidate. When the candidate is not the head, a `candidate` line comes
   first with both SHAs, whatever its CI says.
3. Make sure `crond` runs, as above. The first real run is the next 5 minute mark.

To pause all polling, comment the line out of `/etc/crontabs/deploy` (`vim /etc/crontabs/deploy`);
`install.sh` will not put it back. To stop one app, hold it.

### Holds

`ha-deploy hold <id> --reason TEXT` stops automatic deploys of one release-mode app, or upgrades of one
compose project (a reason is one line of at most 200 characters); `ha-deploy release <id>` lifts it. A hold is `/var/lib/ha-deploy/<id>/hold.json`,
mirrored into the state file's `hold` as `{reason, by, at, pr}` with `by` one of `cli`, `ha`, or
`label`. A hold is only ever lifted by `release`, or by the Home Assistant switch when `by` is `ha`:
removing a label or merging a newer commit does not lift it. A hold file that cannot be read still
holds. The poll sets one itself in two cases: the merged pull request has the `hold-deploy` label,
and a rollback that did not end healthy (`rollback_failed`, by `cli`, so nothing deploys on top
of a broken app). A hold that has lasted 3 days while the branch has a newer commit sends a
`stale_hold` event, repeated every 24 hours. A held app still gets its target and CI state
recorded, so the state file shows what is waiting. Holds stop the Home Assistant deploy button too, but
not `ha-deploy run <id> deploy` by hand.

A held compose project is still looked at and its newer images are still reported, but neither `auto=yes` nor
the Install button installs them; `ha-deploy run <id> upgrade` does. An upgrade that was cut off is finished
in spite of a hold, because it left the project in between. A rollback that failed holds the project. The
`stale_hold` event comes after 3 days with a newer image waiting.

#### The hold switch in Home Assistant

Each release-mode and each compose project gets these two entities in discovery: `switch.deploy_<oid>_hold` and
`sensor.deploy_<oid>_result` (the state file's `result`, with the whole state as attributes). The
switch sends `ON` or `OFF` to `<base>/<id>/hold/set` and shows the retained `<base>/<id>/hold/state`.
The listener sets a hold with `by` `ha` and the reason `Home Assistant switch`, clears that hold on
`OFF`, and republishes the hold state on connect, when Home Assistant restarts, on `reload`, and after any
change. `ON` on a project that is already held leaves that hold alone, so a label's reason and PR
survive. `OFF` does not lift a hold that `ha-deploy hold`, a label, or a failed rollback set, because
any broker login can send it: the switch goes back to on, the state's `rejected` says why, and
`ha-deploy release <id>` on the host lifts it. Commands are dropped when retained, when the payload is anything but exactly `ON` or `OFF`,
and for a project that is unknown or in recipe mode. The topic has no `ts`, so repeating a
command is harmless rather than rejected: setting a hold twice, or clearing a missing one, changes
nothing. `ha-deploy hold` and `release`, and a hold the poll sets, publish the same retained state
(through the same code the events use), so the switch follows no matter who changed the hold. If the
broker cannot be reached at that moment the hold is still in place, and the switch catches up the
next time the listener republishes. The `ha-deploy` login needs `read` on `<base>/+/hold/set` and
`write` on `<base>/+/hold/state` (see `conf/mosquitto/accesscontrollist.example`). Label the new
entities `deploy` like the others.

## Compose projects

Some services on a host are containers that Docker Compose runs from released images. An image on a floating
tag such as `latest` stays at what was pulled on the day it was installed. A compose project tells Home
Assistant when the tag points at a newer image. Installing it is an Install button, a command, or, with
`auto=yes`, the poll. When the new image is not healthy, the one that ran before is put back, without anybody
having to reach the host. The compose file is never written.

The registry line (`/etc/ha-deploy/projects.conf`):

```
sample name="Sample" mode=compose compose=/opt/sample/compose.yaml health=http://127.0.0.1:8900/healthz
```

| key | |
|---|---|
| `compose=` | required: the absolute path of the compose file (`.yml` or `.yaml`); one project per file |
| `name=` | required: the display name |
| `health=` | optional: a URL on the loopback, asked on every poll run |
| `services=` | optional: comma separated Compose service names; default every service in the file. Leave out what is meant to exit, and images from a registry that is not supported. An upgrade touches only these |
| `auto=` | optional: `yes` lets the poll install a newer image by itself; default `no` (see [Trust model](#trust-model) before you set it) |

Every key of the other two modes is refused.

**The compose file must be root's.** Its content decides what the container engine runs as root, so the file,
its directory, and a `.env` in that directory must belong to root and not be writable by group or others, no
directory above them may be writable by anyone else, and none of them may be a link. That is checked when the
registry loads and again on every read. A file that fails is refused with its path and mode, in `ha-deploy
check`, `ha-deploy doctor`, and the project's `error`; the other projects carry on. A file that uses `include:`
or `extends:` is reported on but not upgraded, because who can write the files it pulls in is not checked.
Files that it only names, such as an `env_file:` or a mounted configuration, are not checked either: keep those
root's own.

Once per poll run, after everything else, ha-deploy asks the root verb `compose-inspect` what runs. The verb
reads the file through `docker compose config`, so its `.env`, interpolation, and profiles apply. Then it asks
each image's registry what the tag points at now, with a `HEAD` request that downloads nothing:

- Docker Hub and GHCR, public images only. No credential is read, sent, or stored. An image from any other
  registry is `unknown`.
- An answer is used for an hour. After pushing a release, `ha-deploy poll --fresh` asks again at once; it does
  not ask a registry that is in one of the waits below. A registry that gives none is asked again after 5 minutes, then 10, up to an
  hour; one that answers 429 after an hour or when it says, then after twice that, up to a day.
- The digest compared is the one the tag points at, which Docker recorded when it pulled the image. When it
  differs, the new image index is resolved to the platform the container runs, and compared by manifest and
  config digest, so a change for another platform only is not an update.

| `image_state` | meaning |
|---|---|
| `behind` | the tag of at least one service points at a newer image |
| `unknown` | none is known to be behind, and at least one could not be compared; its `reason` says why (no answer from the registry, a private image, one built on the host, no container). It is never shown as current |
| `pinned` | every reference names a digest (`image: name@sha256:...`), so nothing is asked |
| `current` | every tag points at what runs |

A version tag such as `1.2.3` is checked for a change of that tag like any other. That a higher version exists
is not looked for, and the service's `note` says so.

In Home Assistant, `update.deploy_<oid>` shows the installed and the available digest, shortened to `sha256:`
and 12 digits, of the first service that is behind. It is unavailable while the state is `unknown`, because
an MQTT update entity cannot forget a version it was told. `sensor.deploy_<oid>_status` is `running`,
`unhealthy` (a health check fails, or a container keeps restarting), or `stopped` (a container is not running,
or missing), and unknown when the project could not be inspected. Both have as attributes the result of
`health=` (`health` and `healthy`), `image_state`, `error`, and `services`: for each its image, state,
installed, local, and available digest, container state, and container health. `sensor.deploy_<oid>_result` is
how the last upgrade ended, and `switch.deploy_<oid>_hold` holds the project.

The same is in the `compose` section of `/var/lib/ha-deploy-status/<id>.json`. Of the fields around it,
`result`, `result_at`, `failed_step`, `log`, and `hold` are about the last upgrade, and the others stay empty:

```json
{"schema": 1, "checked_at": "2026-12-03T10:00:00Z", "status": "running", "image_state": "behind",
 "error": null, "health": 200, "healthy": true, "blocked": null, "unfinished": null,
 "services": [{"name": "app", "image": "ghcr.io/example/app:latest", "state": "behind",
   "reason": null, "note": null, "installed": "sha256:<64 hex>", "local": "sha256:<64 hex>",
   "available": "sha256:<64 hex>", "container": "running", "health": "healthy", "edited": false}]}
```

`local` is what the tag points at on the host: it differs from `installed` after a pull without a recreate.
`blocked` says why an upgrade would be refused, `unfinished` is `upgrade` or `rollback` while one was begun and
not finished, and `edited` is true when the compose file changed for the service since its container was
created (null when Compose cannot tell).
To see a project as it is now, run `ha-deploy status <id>`.

To add one, as root:

1. `ls -ld /opt/sample /opt/sample/compose.yaml /opt/sample/.env`, and where needed
   `chown root:root` and `chmod go-w` them.
2. `vim /etc/ha-deploy/projects.conf`, add the line, then `rc-service ha-deploy reload`, which writes the doas
   rule and publishes the entities. A project whose file is refused is named there.
3. `su -s /bin/sh deploy -c 'ha-deploy status sample'`. The next poll run fills in Home Assistant. When it says
   that an upgrade would be refused, it also says what to do about that.

### An upgrade

`ha-deploy run <id> upgrade`, the Install button, and the poll all do the same:

1. **Check.** Refused, before anything is pulled, when
   - the compose file is not root's alone, or uses `include:` or `extends:`;
   - a container was created from other compose files than the registered one, for example with a
     `compose.override.yaml` that `docker compose up` loads by itself. Recreating it from the one file would
     quietly drop the rest, such as a memory limit. Merge the files, then run
     `docker compose -f <file> up -d` once by hand;
   - a service shares the network, PID, or IPC namespace of another one (`network_mode: service:<name>`),
     which it would lose;
   - the image that runs has no digest from its registry, so it could not be put back.

   A service that is built on this host, pinned to a digest, or not running is left alone.
2. **Pull.** The image that runs first gets a second tag, `ha-deploy-<id>-<12 digits of its digest>`, so that
   nothing removes it. The pull starts only when the engine's disk has twice the size of the installed image
   plus 512 MiB free: the size of the new one is not known beforehand, and while it is unpacked its compressed
   layers are there as well. It is stopped when less than 256 MiB are left, or after 15 minutes.
3. **Recreate** the services whose image changed, and no others: `docker compose up -d --no-deps <service>`,
   **from the compose file as it is on disk. An edit that was made and never applied takes effect now**; the log
   names the service, and `edited` shows it beforehand.
4. **Verify.** Every recreated container must be `healthy`, or, without a health check, run for 30 seconds
   without a restart; for all of them there are 5 minutes. Then `health=` must answer, within a minute.
5. **Roll back** when one is not: the images that ran before are put back by digest and verified in the same
   way. That needs no network. `result` is then `rolled_back`, or `rollback_failed` when they are not healthy
   either; the project is then held (see `docs/runbook.md`).

| `result` | |
|---|---|
| `deployed` | the new images run and are healthy |
| `current` | the pull brought nothing new |
| `failed_before_switch` | the check or the pull failed; nothing was recreated |
| `rolled_back`, `rollback_failed` | as above; `failed_step` is `recreate`, `verify`, or `manual` (somebody asked for it) |

An image that failed in any of these ways is remembered by its digest. The poll leaves it alone until the tag
points at another one; Install and `ha-deploy run` try it again. The image before the last successful upgrade
stays on disk until the next successful one, for `ha-deploy run <id> rollback`. ha-deploy removes only images that
it pulled or replaced.

A rollback leaves the containers pinned by `/var/lib/ha-deploy-compose/<id>/override.yaml`, and the next successful
upgrade removes it. Until then a plain `docker compose up -d` brings back whatever the tag points at.

An upgrade that was cut off, by a reboot for example, is finished by the next poll run: healthy as it is, or rolled
back. Only one job runs on the host at a time, so there is no pull during a build.

### Who starts an upgrade

- **You**, with `ha-deploy run <id> upgrade` on the host. A hold does not stop it.
- **The Install button** of `update.deploy_<oid>`. Home Assistant sends a fixed text for it and cannot add the time, so
  there is no `ts` to check. Instead the text carries an `offer`, which names the images that are waiting and is
  published again whenever they change. The listener accepts it only while exactly those are waiting, and once:
  every upgrade changes it. Everything else is as for any command (never retained, registered id, the limits
  under [Topics](#topics)). A command with a `ts` works as well. `rollback` is not accepted over MQTT.
- **The poll**, with `auto=yes`: once two runs at least an hour apart saw the same new image, and the registry,
  asked again, still says so. It does not start when the project is held, one of its new images failed here before,
  the compose file was edited since (a `stuck` event, `compose_edited`), an upgrade would be refused (`upgrade_refused`),
  or the project is not healthy as it is, because then nothing could be said about the new image.

## Device identity

All entities belong to one Home Assistant device. Two settings in `/etc/ha-deploy/ha-deploy.env`
name it:

| key | default | what it is |
|---|---|---|
| `DEVICE_ID` | `ha_deploy` | the discovery topic (`<DISCOVERY_PREFIX>/device/<DEVICE_ID>/config`) and the prefix of every entity `unique_id`; letters, digits, `_`, and `-` |
| `DEVICE_NAME` | `HA Deploy` | the device's display name |

Home Assistant knows the entities by `DEVICE_ID`, so choose it before the first start and leave
it: a changed id is a new device with a second set of entities, and the old set stays until its
retained discovery topic is cleared. Entity ids (`button.deploy_<oid>_deploy` and the rest) do
not depend on it. Two hosts on one broker each need their own `DEVICE_ID`, `BASE_TOPIC`, and
`MQTT_CLIENT_ID`. The broker ACL names the discovery topic, so it has to match.

Releases before 0.7.0 had the identity fixed in the code. On the upgrade, `install.sh` reads it
from the installed copy and appends it to the env file before replacing the code, so an
existing install keeps its entities without any step in Home Assistant.

## Broker TLS

Two optional keys in `/etc/ha-deploy/ha-deploy.env` set up a TLS broker. The listener, the poll's
one-shot publisher, and `ha-deploy pub` all build their client the same way, so both keys apply to
all three.

| key | default | what it is |
|---|---|---|
| `MQTT_TLS` | `0` | exactly `0` or `1`; `1` connects with TLS (use the broker's TLS port, usually `8883`) and always verifies the broker's certificate against the system trust store |
| `MQTT_CA` | unset | the absolute path of a PEM file of CA certificates to trust, for a broker whose certificate comes from a private or self-signed authority; read only when `MQTT_TLS=1` |

There is no setting that turns certificate verification off. An `MQTT_TLS` that is not `0` or `1`
(`true`, or a comment on the same line), and an `MQTT_CA` that is not an absolute path, does not
exist, or cannot be read by the `deploy` user, is an error: the listener does not
start, `ha-deploy pub` refuses to connect, the poll's publisher logs it as a failed publish, and
`ha-deploy check` names it and exits 1. `ha-deploy check` also warns about `MQTT_TLS=1` with port `1883`,
the plain-text port, and about a broker on another machine without TLS: the broker password and every
command then cross the network in plain text.

## Install / upgrade

```sh
# first install, as root, from a checkout that belongs to root (creates the deploy user and
# /srv/{apps,mcp,steam,ops}); keep the checkout for upgrades
git clone https://github.com/SDNick484/ha-deploy /usr/local/src/ha-deploy
sh /usr/local/src/ha-deploy/install.sh
su -s /bin/sh deploy -c 'ha-deploy list'
su -s /bin/sh deploy -c 'ha-deploy baseline <id>'   # per project, once
```

Upgrading ha-deploy itself, as root: `git -C /usr/local/src/ha-deploy pull --ff-only`, then
`sh /usr/local/src/ha-deploy/install.sh`. (ha-deploy never deploys itself from HA.)

The checkout belongs to root because root runs what is in it. `deploy` runs code from app
repositories, so a checkout it owns could be changed by one of them, and `install.sh` refuses it.
Earlier versions of this page kept the checkout in `/srv/ops/ha-deploy`, owned by `deploy`: do not
run `install.sh` from there again, clone it as root as above, and delete the old one.

A first install copies `conf/projects.conf.example` to `/etc/ha-deploy/projects.conf`: every line
in it is a commented-out example, so a new host starts with no projects. `install.sh` never
overwrites that file afterwards. Set `MQTT_HOST` and `MQTT_PASSWORD` in
`/etc/ha-deploy/ha-deploy.env` by hand; the service is not started until both are there.
Upgrade first, then use a newer registry key such as `noship=`: the older code rejects an
unknown key, which breaks `reload` and the doas-rule sync.

Versions are tagged `v<version>` from the first tag on, and [CHANGELOG.md](CHANGELOG.md) lists what
changed in each one. Until a tag exists, `main` is the only version to install. To install a tagged
version, check it out in the checkout before running `install.sh`:

```sh
git -C /usr/local/src/ha-deploy fetch --tags && git -C /usr/local/src/ha-deploy checkout v<version>
sh /usr/local/src/ha-deploy/install.sh
```

A checkout of a tag is detached, so `git pull --ff-only` stops working there. To go back to `main`,
run `git checkout main` in the same checkout, then pull.

### Knowing when ha-deploy is behind

The device has one `update` entity, `update.deploy_self`. It shows the installed commit and, when
`main` has a newer commit whose checks all passed, that commit as the available version, with a link
to the GitHub compare view. It never installs anything: it has no Install button, no command topic,
and nothing in ha-deploy runs `git pull` or `install.sh` for you. Its root helper is the code `doas`
trusts, so upgrading it stays your decision: `git pull --ff-only`, then `sh install.sh`, both as root, as
above.

How it knows:

- `install.sh` writes `/opt/ha-deploy/COMMIT` (root-owned, 0644): the full SHA it installed from, the
  checkout's path, and `owner/name` from that checkout's `origin` URL (a plain `github.com` URL).
  A checkout with local changes, or one that is not a git clone of a GitHub repository, writes no
  file and removes an older one, and the entity then shows unknown instead of guessing. A file the
  deploy user could write is never read.
- Once per poll run (not per project) the poll runs a read-only `git ls-remote` on
  `https://github.com/<owner>/<name>`, without a login and never in that checkout, and, when the head is not what is installed, asks GitHub whether its checks all
  passed (with `GITHUB_TOKEN` when one is set). A green head is asked about once; any other answer
  at most once an hour per head, so a rate limit costs nothing. An unreachable remote or GitHub is
  "unknown", never "update available", and a failure here never stops the apps' deploys or the
  heartbeat; it is only logged in `poll.log`.
- A head you have installed makes the entity read "up to date" at once after `install.sh` and a
  listener restart, before the next poll run looks again. The listener also publishes the entity's
  state at start, so it is never empty after a restart.

The first run of `install.sh` after upgrading to this version records the commit; until then the
entity shows unknown. The retained state is `homelab/deploy/self/state` (JSON with
`installed_version`, `latest_version`, `title`, `release_url`, and `in_progress`, both versions
being the first seven characters of a SHA; the link is the comparison when an update is available,
and the installed commit otherwise), and the same answer is written for other tools to
`/var/lib/ha-deploy-status/self.json`:

```json
{"schema": 1, "installed": "<40 hex or null>", "latest_green": "<40 hex or null>",
 "checked_at": "2026-12-03T10:00:00Z"}
```

`latest_green` is the head of `main` when it is green and not what is installed, and null when the
install is current or nothing is known; `checked_at` is when the poll last looked. The file is
world-readable on purpose and carries no tokens or paths. The id `self` is reserved for it.

## Add a project

1. Clone it as deploy: `su -s /bin/sh deploy -c 'git clone https://github.com/<owner>/<repo> /srv/<group>/<repo>'`
2. Install it once with its own installer, so `/opt/<name>`, its user and its OpenRC service exist. If
   that installer needs root, run it from a second clone that belongs to root (for example in
   `/usr/local/src/<repo>`), never from the one `deploy` owns: whatever runs as `deploy` can change that.
3. Add one line to `/etc/ha-deploy/projects.conf` (see `conf/projects.conf.example`). For
   `copy`/`node`, `files=` must list every top-level module and asset the repo ships; anything
   deliberately not deployed goes in `noship=`.
4. `su -s /bin/sh deploy -c 'ha-deploy baseline <id>'` then `rc-service ha-deploy reload`
   (validates the registry, regenerates the doas rules, republishes discovery). The new
   device entities appear in HA; label them `deploy` and add a card (examples are in
   `docs/home-assistant.md`, section "Home Assistant: a dashboard card").
5. `su -s /bin/sh deploy -c 'ha-deploy check'`: its registry lint warns about any shippable
   top-level file in the checkout that `files=` misses. Add it to `files=` (or `noship=`),
   reload again, and the warning goes away.

A second service from the same repository, such as an app's MCP sidecar, is a project of its own in release mode,
with its own line beside the app's:

```
sample     name="Sample"     mode=release repo=example/app src=/srv/apps/app dest=/opt/sample service=sample user=sample health=http://127.0.0.1:8900/healthz
sample-mcp name="Sample MCP" mode=release repo=example/app manifest=deploy/mcp/app.toml src=/srv/apps/app-mcp dest=/opt/sample-mcp service=sample-mcp user=sample-mcp health=http://127.0.0.1:8905/healthz
```

The two lines may share `repo=`, `branch=`, `checks=`, and `ssh_key=`, and nothing else. Clone the repository a second
time for it, check its manifest with `ha-deploy manifest-check --project sample-mcp`, and adopt it like any other app
(see [Adopting an installed app](#adopting-an-installed-app-attended)). What the sidecar has to provide is in
`docs/contract.md`, section "Two projects from one repository".

The ids `heartbeat`, `registry`, and `self` are reserved: their state files would clash with the status
directory's own files.

### Registry summary

`/var/lib/ha-deploy-status/registry.json` lists every registered project, so anyone who can read
the status directory can see which apps are still in recipe mode and which release-mode apps are
not adopted yet, without reading `/etc/ha-deploy/projects.conf`. The listener writes it when it
starts and on every reload, and each poll run writes it again.

```json
{"schema": 1, "projects": [
 {"id": "notes", "name": "Notes", "mode": "recipe", "recipe": "copy", "repo": null,
  "src": "/srv/apps/notes", "adopted": null},
 {"id": "sample", "name": "Sample", "mode": "release", "recipe": "release",
  "repo": "example/app", "src": "/srv/apps/app", "adopted": true},
 {"id": "box", "name": "Box", "mode": "compose", "recipe": "compose", "repo": null,
  "src": null, "adopted": null}]}
```

`adopted` is null in recipe and compose mode, and a compose project has no `src`. The file never carries health URLs, destinations, services, or
key paths. To list what is left to migrate:
`jq -r '.projects[] | select(.mode == "recipe") | .id' /var/lib/ha-deploy-status/registry.json`.

## Revoke the listener

- Broker: HA → Settings → Apps → Mosquitto broker → Configuration → remove the `ha-deploy`
  login → Save → Restart. The listener can no longer connect; its entities go unavailable.
- Container: `rc-service ha-deploy stop && rc-update del ha-deploy` and
  `rm /etc/doas.d/ha-deploy.conf` removes all of deploy's root access.
- GitHub: delete the host's deploy keys on private repos.

## Local commands (as deploy)

```
ha-deploy check | list                 # check also lints files= against each checkout
ha-deploy list --json                  # every mode; release mode adds running, target, waiting, hold, bad
ha-deploy doctor                       # is the deployer healthy? OK/WARN/FAIL per line, exit 1 on a FAIL (asks GitHub about the token)
ha-deploy run <id> <action>            # same locks as the listener
ha-deploy run <id> upgrade | rollback  # compose mode: install newer images, or put the ones before back
ha-deploy status <id>                  # run <id> status; for a compose project, its containers and images as they are now
ha-deploy baseline <id> [--sha SHA]
ha-deploy adopt <id> [--sha SHA]       # release mode, once per app (see above)
ha-deploy manifest-check [PATH] [--project ID]   # is a manifest valid, and inside the project's pins? without PATH, the one its registry line names
ha-deploy hold <id> [--reason TEXT]    # release mode: stop automatic deploys of one app; compose mode: stop upgrades
ha-deploy release <id>                 # ... and lift that
ha-deploy reset <id> [--yes]           # release mode: clear running, target, and waiting so adopt is accepted
ha-deploy poll [--dry-run | --fresh]   # one poll run; cron does this every 5 minutes (also notes whether ha-deploy is behind main, and newer images of compose projects, which auto=yes installs); --fresh asks the image registries again
ha-deploy pub <id> <action> [--age S] [--retain] [--raw JSON]   # test publishes
```

## Tests

`python3 -m pytest tests` — unit tests plus an end-to-end test against a real mosquitto
(skipped if not installed) that drives deploy, the guard, rollback and rejections.

The CI check `lint` runs `ruff check .` (settings in `pyproject.toml`, which configures the linter
only) and shellcheck on the shell scripts:

```sh
ruff check .
shellcheck install.sh tests/container/run.sh tests/container/rc-service bin/ha-deploy
shellcheck -s sh --exclude=SC2034 openrc/ha-deploy.initd   # openrc-run sets the variables it assigns
```

`docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/tests/container/run.sh` is the release-mode
rehearsal (the CI check `container`): it runs `install.sh` in a throwaway Alpine container, adopts
a sample app, deploys a good commit, then deploys one that exits at start and checks that it was
rolled back with its data restored. It adopts, deploys, and rolls back the app's sidecar, a second project from the
same repository, and checks that nothing of the app moves. It also upgrades a compose project, and rolls it back from an image that is
not healthy, with the real `docker compose` reading the files and `tests/container/engine.py` in place of a container
engine, which cannot run there. It prints `ALL OK` last. OpenRC is not PID 1 there, so
`tests/container/rc-service` stands in for `/sbin/rc-service`, inside that container only.
