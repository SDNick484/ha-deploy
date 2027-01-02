# Changelog

All notable changes to ha-deploy are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow the
`VERSION` constant in `hadeploy/__init__.py`. Tagged versions (`v<version>`) start with the
first tag; until then, `main` is the only version to install.

Each change adds one line under `[Unreleased]`, in the Added, Changed, or Fixed group. See
[CONTRIBUTING.md](CONTRIBUTING.md#releasing) for how a version is cut.

## [Unreleased]

### Added

- A second service from the same repository, such as an MCP sidecar, can be a release-mode project of its own: `manifest=` on its registry line names its manifest, the registry refuses it when it shares a destination, checkout, user, service, data directory, or health URL with another project, and `ha-deploy manifest-check --project <id>` without a path checks the manifest that line names (#46).
- `ha-deploy poll --fresh` asks the registries about the images of compose projects now, instead of using an answer of the last hour; a registry that is in a wait after a failure or a 429 is still not asked, and `auto=yes` still takes two sightings an hour apart (#51).
- A registry line with `mode=compose` watches a Docker Compose installation: `update.deploy_<oid>`, `sensor.deploy_<oid>_status`, an `image_available` event, `ha-deploy status <id>`, and `doctor` show what its containers run and whether an image's tag points at a newer image on Docker Hub or GHCR, and without a request nothing is pulled or restarted (#47).
- Compose projects can be upgraded: the Install button of `update.deploy_<oid>`, `ha-deploy run <id> upgrade`, or the poll with `auto=yes` pull newer images, recreate what changed, and wait until it is healthy; when it is not, the previous images are put back by digest, and `ha-deploy run <id> rollback` does that by hand. Holds, events, and the result sensor work as in release mode, and `install.sh` writes the new doas rules (#48).
- `ha-deploy doctor` asks GitHub whether it accepts `GITHUB_TOKEN` and how many requests are left, where it only said that a token was set.
- An `update.deploy_self` entity and `status/self.json` show when ha-deploy itself is behind a green `main`; `install.sh` records the installed commit in `/opt/ha-deploy/COMMIT`, and nothing ever installs ha-deploy for you (#30).
- `ha-deploy doctor` reports whether the deployer itself is healthy, and `ha-deploy list` shows release-mode state, with `--json` (#26).
- CI lint job: ruff on the Python and shellcheck on the shell scripts, with ruff settings in `pyproject.toml` (#25).
- `ha-deploy reset <id>` clears a release-mode project's `running`, `target`, and `waiting` so it can be adopted again, and `docs/runbook.md` covers the recovery cases (#22).
- SQLite copies in a snapshot are checked with `PRAGMA quick_check`; a damaged copy fails the deploy before the switch (#27).
- Builds and snapshots are refused before they start when their filesystem is short of space, and builds run at lowered CPU and idle I/O priority (#28).
- Dashboard card examples for a recipe-mode project and a release-mode project in `docs/home-assistant.md` (#21).

### Changed

- CI: every GitHub Action is pinned to the commit of its release, and Dependabot's weekly updates to them arrive as one grouped pull request.
- A deploy that waits because GitHub does not answer, or rejects `GITHUB_TOKEN`, says so in `waiting` (`github_unreachable` or `token_rejected`), which `ha-deploy list` and the Home Assistant card show, and the poll log names the request limit.
- In recipe mode, `npm ci`, `pip wheel`, and `test=` run as the project's own `deploy-build-<id>` user in a scratch copy of the commit, through the new root verb `build`, instead of as `deploy`, which holds the broker password, the GitHub token, and the deploy keys; a `test=` that needs `.git` or an untracked file of the checkout has to change, and `install.sh` writes the new doas rules.
- The last lines a job printed are no longer published in the retained state, which every broker login can read; `PUBLISH_LOG=1` in the env file brings back the `log` attribute.
- In release mode, the Home Assistant deploy button deploys only what the poll would: it is refused while the project is held or the commit is marked bad or not green, and the hold switch no longer lifts a hold set by `ha-deploy hold`, a label, or a failed rollback; use `ha-deploy run <id> deploy` and `ha-deploy release <id>` on the host.
- The init scripts an adoption replaces are saved by the root helper under `/var/backups/ha-deploy/<id>/init.d/`, not where `deploy` could change them before root copies one back.
- The first backup or snapshot of each day is kept for 7 days beside the newest 5, so repeated commands cannot rotate out every copy from before them; a project now keeps at most 12.
- A project keeps its newest 200 job logs, and the newest 20 of `status`, so repeated commands cannot fill the disk with logs.
- The `wheel` recipe unpacks the wheel into the venv with the deployer's own code instead of running the venv's `pip` as root.
- The release-mode `build` verb fetches the commit itself from the pinned `repo=` and `branch=`, as the new user `deploy-fetch`, and refuses a commit that is not on that branch, so an init script or a manifest can no longer come from the deploy user; run `install.sh` to create the user, and set `ssh_key=` for a private repository.
- Each release-mode project's build runs as a user of its own, `deploy-build-<id>`, which the root helper creates, so a process or crontab one build leaves behind cannot reach another project's build.
- The listener refuses to repeat an action on a project within 60 seconds of its end, and takes at most 20 commands an hour for each project, so a broker login cannot keep an app restarting; `status` and `ha-deploy run` are not limited.
- A path counts as ignored only when the running release's `ignore_paths` lists it too, and never when it is `deploy/app.toml` or a file that manifest runs or installs, so a commit cannot get an untested earlier one deployed.
- `install.sh` runs only from a checkout that belongs to root (`/usr/local/src/ha-deploy` in the README) and refuses one the deploy user could change, such as the `/srv/ops/ha-deploy` the README used to describe.
- The poll judges and deploys the newest commit that changes something outside `ignore_paths`, so data commits on top of a code change no longer block its deploy (#32).
- `binary_sensor.deploy_<oid>_update` of a release-mode project is off when the poll found that only `ignore_paths` changed, instead of on until the next deploy (#32).
- Every MQTT client is built in one place (`hadeploy/mqttclient.py`), so `ha-deploy pub` honours `MQTT_TLS`, and a new `MQTT_CA` setting names a private CA file (#23).
- CI tests Python 3.14 as well as 3.12 and 3.13, moves `actions/checkout` to v7, and adds Dependabot for GitHub Actions (#25).
- Comments and docstrings no longer describe one particular host; no behaviour change (#18).

### Fixed

- While an upgrade waits for a container without a health check, the log says how long it has been up instead of `it did not stay up for 30 s`, which now only names a failure (#51).
- The wait after an image registry failed or answered 429 is no longer dropped when another image of the same registry is answered out of the cache (#51).
- The slow-answer tests no longer fail now and then because the server of an earlier test answers; nothing in ha-deploy itself changes.
- `update.deploy_self` turns off once the update is installed: its state always carries a valid `release_url`, where a null one made Home Assistant reject the whole message and go on offering the old update.
- The example phone alert in `docs/home-assistant.md` accepts only the known event kinds and never uses a field as the whole message, because any broker login can publish an event; paste it again if you use it.
- The daily clean-up of old job logs runs as `deploy` instead of root, so a link in the log directory cannot make root delete files elsewhere.
- The alert for an hour without an answer from GitHub is also sent when only the question about the `hold-deploy` label stays unanswered.
- `deploy` checks GitHub's published SSH host keys, which now ship with ha-deploy, instead of trusting whatever key the first connection offers; another git host is still trusted on first use, and must offer an ed25519, ECDSA P-256, or RSA key.
- The scratch of a build that left a very deep directory tree is removed, where the clean-up used to fail each time and leave the disk space in use.
- A release-mode snapshot stops before it fills the disk, however large or sparse the app's files are, and the SQLite backup writes to a pipe, so the app's user never holds the snapshot file.
- `promote` opens the artifact directory without following a link, stops copying a file that grows past its limit, and no longer repeats what it read in an error, so `deploy` cannot use root to read or fill what it may not.
- A full disk no longer ends the poll at the first project: the event is sent, and the other projects are judged.
- A hold set from Home Assistant while a job or the poll records a result no longer erases that result or a bad mark: every change to a state file takes a lock.
- A job that fails while it records its result, for example on a full disk or a file name git cannot decode, releases its project's lock, so the project no longer stays blocked until the listener restarts.
- Control characters in the output of a build, a test, or a migration are written as `\x1b` in the job log, the state, and on the terminal, so a repository cannot send escape sequences to whoever reads them.
- A value that ends in a newline, such as a commit in `request.json`, no longer passes the checks, which would have left a `current` link that blocks every later deploy.
- A health check ends at its time limit even when the app keeps sending its answer a byte at a time, so one app can no longer hold the build lock and stop every other deploy.
- The database backup before a recipe-mode deploy copies each file without following links and without SQLite opening the app's directory as root, and it removes an unfinished backup.
- `apply-system` no longer follows a link when it creates a data or log directory, so an app cannot have root create or re-own a directory elsewhere.
- An `MQTT_TLS` other than `0` or `1`, such as `true` or the shipped line with its comment, stops the listener instead of connecting in plain text, and `ha-deploy check` warns when the broker is on another machine and TLS is off.
- Rejected MQTT messages write at most 30 short lines a minute to `listener.log`, and the log rotates at 10 MB as well as weekly, so a broker client cannot fill the disk.
- A manual rollback in release mode snapshots the current data before it restores the older snapshot, so the writes made since the last deploy are no longer gone for good.
- The check for a newer ha-deploy asks GitHub by URL and no longer runs git in the checkout `install.sh` ran from, which anyone could recreate when it was under `/tmp`.
- `install.sh` runs its check as `deploy` in a session without root's terminal, and `ha-deploy doctor` warns when the kernel lets a program type into the terminal it runs in.
- A code change whose CI run was cancelled by a newer push is deployed once a later commit that changes only `ignore_paths` has passed the checks it lacks, instead of waiting as `ci_failed` or `ci_missing` until someone re-runs it.
- `install.sh` installs logrotate, checks the rotation config with `logrotate -d`, and warns when crond is not running, so the configured rotation runs (#20).
- Every command a job runs stops at its time limit even when it prints nothing, a timed-out build's whole process group is killed, and processes a build leaves behind are killed when it ends (#24).
- A damaged private `state.json` no longer stops the listener, a job, or the poll; it is kept as `state.json.damaged`, and state files are fsynced before the rename (#19).
- An oversized `deploy/app.toml` is reported as too large, not as missing (#4).

## [0.7.3] - 2026-12-08

### Added

- A registry summary at `/var/lib/ha-deploy-status/registry.json` lists every registered project's id, name, mode, recipe, repo, checkout, and adoption state. It is written when the listener starts or reloads, and on each poll run (#3).

### Changed

- The project ids `heartbeat` and `registry` are reserved, so no project's state file can clash with the status files (#3).

## [0.7.2] - 2026-12-04

### Fixed

- `apply-system` removes only the `/etc/periodic` cron files it wrote for a project, not a root-run job that shares the project-id prefix (#2).

## [0.7.1] - 2026-12-03

### Changed

- The example registry is all commented out, so a new host starts with no projects. The registry that the tests read moved to `tests/fixtures` (#1).
- `install.sh` no longer reads the broker address or a password from another service's files. Set `MQTT_HOST` and `MQTT_PASSWORD` in `/etc/ha-deploy/ha-deploy.env` by hand. An existing install is unaffected (#1).
- Removed `scripts/onboard-mcp.sh` and the implementation plan under `docs/superpowers`, which only applied to the original host (#1).

## [0.7.0] - 2026-12-03

### Added

- Initial public release: an MQTT deploy control plane for self-hosted apps on one Alpine host, driven from Home Assistant buttons.
- Release mode: deploys from green merges to `main`, with verification, rollback, and holds.

[Unreleased]: https://github.com/SDNick484/ha-deploy/compare/v0.7.3...HEAD
[0.7.3]: https://github.com/SDNick484/ha-deploy/compare/v0.7.2...v0.7.3
[0.7.2]: https://github.com/SDNick484/ha-deploy/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/SDNick484/ha-deploy/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/SDNick484/ha-deploy/tree/v0.7.0
