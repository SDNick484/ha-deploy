# Release-mode runbook

What to do when a release-mode app is stuck, one section per situation. The last two sections are about
[compose projects](#a-compose-upgrade-that-rolled-back). Every example uses the
project id `sample` (destination `/opt/sample`, service `sample`); use your own. Commands that start
with `ha-deploy` run as the `deploy` user: `su -s /bin/sh deploy -c 'ha-deploy ...'`. Commands that
need root say so. The state file is `/var/lib/ha-deploy-status/sample.json`, readable by anyone;
the schema is in `hadeploy/status.py`.

Two rules hold throughout. `ha-deploy reset` and `ha-deploy adopt` are attended: run them at a
terminal and read what they print. Nothing here is automatic, because each situation means the
deployer no longer knows what is running.

## `rollback_failed`

A deploy failed after the switch, and putting the previous release back did not end healthy.

**What the state shows**
- `result` is `rollback_failed`, and `running` is `null`.
- `previous` is the release the rollback was trying to restore. `failed_sha` and `failed_step` name
  the commit that failed and the step it failed at. `failed_sha` is on the `bad` list.
- The poll set a hold (`by` is `cli`, reason "rollback failed on ... fix it by hand"), so nothing
  deploys. The heartbeat of the run that did the deploy has `sample:rollback_failed` in `problems`,
  and a `rollback_failed` event went out.
- The last lines of the log named in `log` start with `== ROLLBACK FAILED`.

**What to check**
- Which release `current` points at: `ls -l /opt/sample/current`, and what is in
  `ls /opt/sample/releases`.
- Whether the service is up and what the app's health URL reports:
  `rc-service sample status`, then fetch the `health=` URL from the registry line.
- The log's failure line for the step that broke the rollback, and the newest snapshot under
  `/var/backups/ha-deploy/sample/` (root only; `ls -l` it as root).

**Commands, in order**
1. Fix the cause the log names. If `current` is wrong, as root put it on the release you want to
   run (normally `previous`): `ln -sfn releases/<previous-sha> /opt/sample/current`. If the data
   was damaged, restore the snapshot into the data directories by hand, as root.
2. As root, restart and watch: `rc-service sample restart`, then check that the health URL reports
   the commit you expect.
3. `ha-deploy adopt sample --sha <that-commit>` (leave out `--sha` when the app reports its
   commit). `running` is already `null`, so `reset` is not needed. A successful adopt records
   `adopted`.
4. `ha-deploy release sample` to lift the hold the poll set. Check that `bad` still holds
   `failed_sha`: the poll will not retry it (see the `bad` list section below).

## `deploy_refused` because `current` does not match

The poll sends a `stuck` event with reason `deploy_refused`, and `ha-deploy run sample deploy`
fails with "`/opt/sample/current` points at ..., but the state file says ... is running". A deploy
was killed (power loss, an OOM kill, a stopped `crond`) after `activate` and before its rollback
finished, so the link and the state file disagree. The deployer refuses to go on, because
`activate` keeps only two releases and deploying on top could remove the one to go back to.

**What the state shows**
- `running` is a commit, and `target` is usually a commit too: the one that was being deployed
  when the job died.
- `ls -l /opt/sample/current` points at a different `releases/<sha>` than `running`.
- `/var/lib/ha-deploy-status/sample.deploying` may still exist. `adopt` removes it.

**What to check**
- Which release the app is really running: the health URL's commit, and `ls -l /opt/sample/current`.
  They normally agree with each other and disagree with `running`.
- That the data is in a state you trust. A deploy that died after `migrate` may have changed it.
  The newest snapshot is in `/var/backups/ha-deploy/sample/` (root only).
- That no job is still alive: `ps | grep ha-deploy`. `reset` refuses with "busy" while one is.

**Commands, in order**
1. Decide which release should run. To keep what `current` points at, do nothing more here. To
   go back, as root: `ln -sfn releases/<sha> /opt/sample/current`, then `rc-service sample restart`.
2. Check the app: the health URL reports a commit and the app works.
3. `ha-deploy reset sample`. It prints what the state file and `current` say, asks you to confirm,
   then sets `running`, `target`, and `waiting` to `null`. It keeps `previous`, `bad`, `result`,
   and the hold, and changes nothing under `/opt`, `/var/backups`, or `/etc`.
4. `ha-deploy adopt sample --sha <commit>` with the commit that is now running (leave out `--sha`
   when the app reports its commit). It rebuilds that commit as a release, snapshots, switches,
   restarts, and verifies.
5. The next poll run, or `ha-deploy run sample deploy`, deploys the newest green commit as usual.

## A commit on the `bad` list that should be retried

A deploy failed for a reason that was not the commit's fault (the package index was down during
the build, the broker was restarting during verify), so the commit is on `bad` and the poll skips
it for good.

**What the state shows**
- `bad` contains the commit, `failed_sha` is that commit (until the next result), and `failed_step`
  names the step. `result` is `failed_before_switch` or `rolled_back`, and `running` is a commit.
- `ha-deploy poll --dry-run` shows nothing to do for it, and the poll log says "marked bad; not
  retried".

**What to check**
- The log named in `log`: the failure really was transient. A commit that fails the same way twice
  is a bad commit.
- That the commit is still the head of the branch, or that only `ignore_paths` changed after it:
  `git -C <src> fetch` as `deploy`, then `git -C <src> log --oneline origin/main`, where `<src>` is
  the registry line's `src=`. If a newer code commit has landed, the poll deploys that one by itself once CI is green, and nothing here is
  needed.
- That the app is not held (`hold` in the state file); the poll does not deploy a held app, but a
  deploy with `ha-deploy run` does not look at holds either.

**Commands**
1. `ha-deploy run sample deploy`. It deploys the head of `origin/<branch>` and does not consult
   the `bad` list, so this is the supported way to retry. It prints each step and the log path.
2. On success the state is `deployed` and `running` is the commit. The commit stays on `bad`, which
   is harmless while it runs. It only means the poll will not redeploy it after a later rollback or
   manual `rollback` moves the app off it.
3. On another failure the commit is marked bad again and the app is rolled back to what ran before.

## A failed `adopt`

`adopt` stops at the first failure and undoes nothing. Its last lines name the step, and the
saved init scripts and snapshot it made.

**What the state shows**
- `running` is still `null`, and `result` is unchanged (`null` for a first adoption).
- The log named in `log`, or the terminal output, ends `adoption of sample stopped at <step>`.
- After `activate` has run, `/opt/sample/current` points at the new release; before it, `current`
  does not exist or still points at what was there.

**What to check**
- The step and its error. A failure before `snapshot` has changed no data. A failure from `activate`
  on has switched `current` and may have restarted the service.
- The init scripts `adopt` replaced, kept under `/var/backups/ha-deploy/sample/init.d/`, and the snapshot
  taken before the switch under `/var/backups/ha-deploy/sample/`.
- The old install under `/opt/<name>` (beside `releases/` and `current`) is untouched.

**Commands, in order**
1. Fix the cause the log names (a missing package, a wrong `health=` URL, a manifest that does not
   build).
2. If the app is not working: as root, copy the saved init script you want back to
   `/etc/init.d/sample`, restore the snapshot into the data directories if the data changed, and
   `rc-service sample restart`.
3. `ha-deploy adopt sample` again, or with `--sha <commit>` when the app does not report one. A
   second attempt is allowed because `running` is still `null`.

## The poll is silent

No `deployed` event, no `stuck` event, and a new commit is not going out. A healthy poll writes
`heartbeat.json` every 5 minutes even when it has nothing to do.

**What the state shows**
- `/var/lib/ha-deploy-status/heartbeat.json` has an `at` older than 30 minutes (Workbench flags it
  at that age), or `ok` is `false` with `problems` that name the cause.

**What to check, in order**
1. Is `crond` running? `rc-service crond status`. If not, as root: `rc-update add crond default`
   and `rc-service crond start`. Check that `/etc/crontabs/deploy` still has the poll line.
2. Is the global lock held? `cat /var/lib/ha-deploy/build.lock` shows the `pid` and `started` of a
   poll run; `ps | grep ha-deploy` shows whether it is alive. A run holding the lock more than 30
   minutes sends a `stuck` event with reason `lock_held`. A button deploy or `ha-deploy run`
   holds it too, and a second run then exits quietly. If the holder is a dead process the kernel
   has released the lock already, so a stale file is not the cause.
3. Read the end of `/var/log/ha-deploy/poll.log` for errors.
4. See what a run would do: `ha-deploy poll --dry-run`. It prints `would_deploy`, `held`, and
   `stuck` events and writes nothing. A `candidate` line names the commit it judges when that is not
   the head, because the commits after it change only `ignore_paths`. For `sample` look for these reasons:
   - held: `hold` is set. Lift it with `ha-deploy release sample`.
   - not adopted yet: `running` is `null`. Follow the sections above.
   - head, or the candidate below it, on the `bad` list: see the section above.
   - CI pending, failed, or missing, or GitHub not answering: `waiting` in the state file says
     which. A run that GitHub cancelled because of a newer push counts as failed, or as missing when it
     had not started. It clears by itself when a later commit that changes only `ignore_paths` passes
     the same checks; otherwise re-run the cancelled run on GitHub. `github_unreachable` clears by itself.
     When it comes back every hour, the request limit is used up: set `GITHUB_TOKEN`. `token_rejected`
     needs a new token, or none.
5. Is the poll paused on purpose? The line in `/etc/crontabs/deploy` may be commented out
   (README, "continuous deploys").

**Commands**
- `ha-deploy poll` runs one real poll at a terminal and prints its events, which shows whether the
  cause is gone.

## I pushed a release and the poll still says current

The image of a compose project was pushed, the registry has the new digest, and `ha-deploy status sample` and
Home Assistant still say `current`.

A registry's answer about a tag is used for an hour, so a poll that looked just before the push goes on with
the old digest. As root:

```sh
su -s /bin/sh deploy -c 'ha-deploy poll --fresh'
```

It asks about the images of every compose project now. It is otherwise a normal poll run: it also deploys what is
due, and publishes to Home Assistant. It prints to the terminal, not to `poll.log`.

- `another run holds the lock; exiting`: nothing was asked. Run it again when the other run is over.
- `fresh look: ghcr.io limits the number of requests (HTTP 429); not asked before <time>`, or a line like it: the
  registry failed or refused more requests earlier, and is left alone until then. Wait; the flag does not get
  around that.
- `images unknown`: the registry gave no usable answer. The log line above it says why.
- Still `current`: the tag does not point at another image for this platform. Check the tag in the compose file,
  and that the push moved that tag.

With `auto=yes` the new image is not installed sooner: that still takes two runs at least an hour apart that saw
it. To install it now: `su -s /bin/sh deploy -c 'ha-deploy run sample upgrade'`.

## A compose upgrade that rolled back

A new image of a compose project was not healthy, and the one before runs again. Nothing is broken now.
The examples use the project `sample` with `/opt/sample/compose.yaml` and its service `app`; everything that
starts with `docker`, and everything in `/var/lib/ha-deploy-compose`, needs root.

**What the state shows**
- `result` is `rolled_back`, `failed_step` is `recreate` or `verify`, and a `rolled_back` event says in `reason`
  which service failed and how. The service's `note` says that this image failed here before.
- The poll does not try that image again. It does when the tag points at another one.

**What to check**
- `ha-deploy status sample`: what runs, and what waits.
- Why it failed, as root: `less /var/lib/ha-deploy-compose/sample/last.log`. It ends with the last 200 lines
  that the failed container printed, which is gone by now. It can hold secrets.

**Commands**
- What runs, by image and by the files it was created from:
  `docker ps -a --filter label=com.docker.compose.project=sample --format '{{.Names}} {{.Status}}'`, then
  `docker inspect -f '{{.Config.Image}} {{index .Config.Labels "com.docker.compose.project.config_files"}}' <name>`.
  After a rollback the image is `repository@sha256:...` and the files are the compose file and
  `/var/lib/ha-deploy-compose/sample/override.yaml`.
- To try the same image again, for example after a fix in the compose file: `ha-deploy run sample upgrade`, or Install.
  The upgrade recreates the service from the compose file as it is then, with every edit in it.
- To wait for the next image, do nothing.
- **Do not run a plain `docker compose up -d`** in `/opt/sample` while the override is there: it pulls the tag again
  and starts the image that failed. To apply an edit without it, use both files:
  `docker compose -f /opt/sample/compose.yaml -f /var/lib/ha-deploy-compose/sample/override.yaml up -d --pull never`.

`failed_before_switch` is less than this: the pull failed or the upgrade was refused, and no container was touched.
The event's `reason` says why. For a container that was created from more than one compose file, merge
the files into the registered one and run `docker compose -f /opt/sample/compose.yaml up -d` once by hand. For a
full disk, look at `docker system df` and decide yourself what may go: ha-deploy removes only what it pulled or
replaced.

## A compose rollback that failed

The new image was not healthy, and the one before is not healthy either, or could not be started. The project
is held, and nothing touches it until you have looked. When it carries your remote access, do this at the console
or over another way in.

**What the state shows**
- `result` is `rollback_failed`, `hold` has `by` `cli` and both reasons, and a `rollback_failed` event of priority
  `high` went out. `unfinished` is `rollback` when the previous image could not even be started; it is null when that one
  runs and is not healthy.
- `ha-deploy doctor` has a FAIL line for the project.

**What to check, as root**
1. What runs: `docker ps -a --filter label=com.docker.compose.project=sample`, and
   `docker logs --tail 100 <name>` for what it says.
2. What docker answered: `less /var/lib/ha-deploy-compose/sample/last.log`.
3. Which images there are to go back to: `cat /var/lib/ha-deploy-compose/sample/state.json`. While something is
   `unfinished`, `last` has for each service the image that ran before the upgrade (`previous`, as
   `repository@sha256:...`); otherwise it is about the upgrade before that one. `kept` lists the tags that hold such
   images on this host. `docker image ls --digests` shows the same images.

**Putting a digest back by hand, as root**
1. Write the image you want into the override, which keeps the compose file as it is
   (`vim /var/lib/ha-deploy-compose/sample/override.yaml`):

   ```yaml
   services:
     app:
       image: ghcr.io/example/app@sha256:<64 hex>
   ```
2. `docker compose -f /opt/sample/compose.yaml -f /var/lib/ha-deploy-compose/sample/override.yaml up -d --no-deps --pull never app`.
   Without `--pull never` it is downloaded when it is not on this host.
3. When that image does not work either, the cause is not the image: look at the compose file, the disk (`df -h`),
   and the data the container uses, which the newer image may have changed. An upgrade does not back up data.
4. When all is well: `ha-deploy run sample upgrade` finishes what is `unfinished`. It looks at what runs, and closes
   the matter when that is healthy. When nothing is `unfinished`, it installs whatever the tag points at, so leave it out.
5. `ha-deploy release sample` lifts the hold. With `auto=yes` the poll goes on from there; the image that failed stays
   on the list of failed ones until the tag moves.

When `state.json` itself is damaged, every verb refuses with its path. Put the containers right as above, then
move the file away (`mv /var/lib/ha-deploy-compose/sample/state.json /root/`): the next upgrade starts a new one. The
tags in it are not known any more then; `docker image ls | grep ha-deploy-sample` finds them, and
`docker image rm <repository:tag>` removes one.
