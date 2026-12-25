# Release-mode runbook

What to do when a release-mode app is stuck, one section per situation. Every example uses the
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
