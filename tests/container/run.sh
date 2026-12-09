#!/bin/sh
# Container rehearsal: install ha-deploy in a throwaway Alpine container and drive a real
# release-mode adopt, deploy, and failed deploy with rollback against a sample app.
#
#   docker run --rm -v "$PWD":/src:ro alpine:3.24 sh /src/tests/container/run.sh
#
# Runs as root with the checkout mounted read-only at /src. Prints "ALL OK" last and exits 0
# only when every assertion holds. What it cannot show: OpenRC as PID 1 (tests/container/
# rc-service stands in for /sbin/rc-service), the real network, and real data.
set -eu

SRC=/src
HERE=$SRC/tests/container
ORIGIN=/srv/origin/app.git
WORK=/srv/origin/work
CHECKOUT=/srv/apps/app
HEALTH=http://127.0.0.1:8900/healthz
STATE=/var/lib/ha-deploy-status/sample.json

step() { printf '\n==== %s\n' "$*"; }
dump() {
	# The log names are fixed by the deployer (timestamps), so ls is safe here.
	# shellcheck disable=SC2012
	for f in $(ls -t /var/log/ha-deploy/sample/*.log 2>/dev/null | head -n 2); do
		printf '\n---- %s\n' "$f"; tail -n 60 "$f"
	done
	[ -f /var/log/sample/sample.log ] && { printf '\n---- app log\n'; tail -n 20 /var/log/sample/sample.log; }
	[ -f "$STATE" ] && { printf '\n---- %s\n' "$STATE"; cat "$STATE"; }
	return 0
}
fail() { printf '\nFAIL: %s\n' "$*" >&2; dump; exit 1; }
ok() { printf 'ok: %s\n' "$*"; }
as_deploy() { su -s /bin/sh deploy -c "cd / && $*"; }
git_deploy() { as_deploy "git -c user.name=Rehearsal -c user.email=rehearsal@example.com $*"; }
health_commit() {
	wget -q -T 5 -O - "$HEALTH" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit", ""))' 2>/dev/null || true
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
sql() { su-exec sample python3 -c 'import sqlite3, sys; c = sqlite3.connect("/var/lib/sample/app.db"); r = c.execute(sys.argv[1]).fetchall(); c.commit(); print(r[0][0] if r else "")' "$1"; }

step "OpenRC stand-in and what a full Alpine host already has"
apk add --no-cache su-exec >/dev/null
install -m 0755 "$HERE/rc-service" /sbin/rc-service
mkdir -p /etc/init.d /etc/logrotate.d /etc/periodic/15min /etc/periodic/hourly /etc/periodic/daily \
	/etc/periodic/weekly /etc/periodic/monthly

step "install.sh"
sh "$SRC/install.sh"
apk info -e logrotate >/dev/null || fail "install.sh did not install logrotate"
logrotate -d /etc/logrotate.d/ha-deploy >/dev/null 2>&1 || fail "logrotate -d /etc/logrotate.d/ha-deploy does not parse"
ok "logrotate is installed and the ha-deploy config parses"

step "Registry: one release-mode project"
cat >/etc/ha-deploy/projects.conf <<'EOF'
sample name="Sample" mode=release repo=example/app src=/srv/apps/app dest=/opt/sample service=sample user=sample health=http://127.0.0.1:8900/healthz
EOF
/opt/ha-deploy/bin/ha-deploy-root sync-doas

step "Sample repo: A good, B good, C exits at start"
install -d -o deploy -g deploy /srv/origin "$WORK"
git_deploy "init -q --bare -b main $ORIGIN"
git_deploy "init -q -b main $WORK"
cp -r "$HERE/sample-app/." "$WORK/"
chown -R deploy:deploy "$WORK"
git_deploy "-C $WORK add -A"
git_deploy "-C $WORK commit -q -m A"
A=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "sed -i 's/^description=.*/description=\"Sample app, release B\"/' $WORK/deploy/sample.initd"
git_deploy "-C $WORK commit -q -am B"
B=$(as_deploy "git -C $WORK rev-parse HEAD")
as_deploy "sed -i 's/^BROKEN = False/BROKEN = True/' $WORK/app.py"
git_deploy "-C $WORK commit -q -am C"
C=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q $ORIGIN $A:refs/heads/main"
git_deploy "clone -q $ORIGIN $CHECKOUT"
echo "A=$A B=$B C=$C"

step "1. adopt sample --sha A"
as_deploy "ha-deploy adopt sample --sha $A" || fail "adopt failed"
[ "$(health_commit)" = "$A" ] || fail "health reports '$(health_commit)', expected A"
[ "$(state 's["result"]')" = adopted ] || fail "state file result is not adopted"
ok "adopted; health reports A"

step "1b. poll with nothing new: the real git, lock, and heartbeat, and no GitHub call"
grep -q 'ha-deploy poll' /etc/crontabs/deploy || fail "install.sh wrote no poll line to /etc/crontabs/deploy"
[ "$(stat -c '%U %a' /etc/crontabs/deploy)" = "root 600" ] || fail "crontab is $(stat -c '%U %a' /etc/crontabs/deploy)"
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out; fail "poll printed events with nothing to do"; }
[ "$(python3 -c 'import json; print(json.load(open("/var/lib/ha-deploy-status/heartbeat.json"))["ok"])')" = True ] ||
	fail "heartbeat is not ok"
[ "$(health_commit)" = "$A" ] || fail "poll changed what runs"
as_deploy "ha-deploy hold sample --reason rehearsal" >/dev/null || fail "hold failed"
[ "$(state 's["hold"]["by"]')" = cli ] || fail "state file has no cli hold"
as_deploy "ha-deploy release sample" >/dev/null || fail "release failed"
[ "$(state 's["hold"]')" = None ] || fail "hold is still in the state file"
ok "poll found nothing to do and wrote a heartbeat; hold and release round-trip"

step "2. deploy B"
git_deploy "-C $WORK push -q $ORIGIN $B:refs/heads/main"
as_deploy "ha-deploy run sample deploy" >/dev/null || fail "deploy of B failed"
[ "$(health_commit)" = "$B" ] || fail "health reports '$(health_commit)', expected B"
# Release names are commit SHAs, so ls is safe here.
# shellcheck disable=SC2012
[ "$(ls /opt/sample/releases | sort | tr '\n' ' ')" = "$(printf '%s\n%s\n' "$A" "$B" | sort | tr '\n' ' ')" ] ||
	fail "releases holds $(ls /opt/sample/releases), expected A and B"
[ "$(state '(s["result"], s["running"], s["previous"])')" = "('deployed', '$B', '$A')" ] ||
	fail "state file after B: $(state 's')"
loose=$(find /opt/sample ! -type l \( ! -user root -o ! -group root -o -perm -0020 -o -perm -0002 \))
[ -z "$loose" ] || fail "writable by someone other than root under /opt/sample: $loose"
for u in deploy deploy-build; do
	for d in /opt/sample /opt/sample/releases "/opt/sample/releases/$B"; do
		if su-exec "$u" touch "$d/.probe" 2>/dev/null; then fail "$u can write in $d"; fi
	done
	if su-exec "$u" sh -c "echo x >>/opt/sample/releases/$B/app.py" 2>/dev/null; then fail "$u can change app.py"; fi
done
ok "deployed B; releases holds A and B; nothing under /opt/sample is writable by deploy or deploy-build"

step "3. deploy C, which exits at start, with a marker row in the data"
sql "INSERT INTO starts VALUES (0, 'marker', 'marker')" >/dev/null
[ "$(sql "SELECT count(*) FROM starts WHERE note = 'marker'")" = 1 ] || fail "marker row not written"
git_deploy "-C $WORK push -q $ORIGIN $C:refs/heads/main"
if as_deploy "ha-deploy run sample deploy" >/dev/null; then fail "deploy of C reported success"; fi
[ "$(health_commit)" = "$B" ] || fail "health reports '$(health_commit)' after the rollback, expected B"
[ "$(sql "SELECT count(*) FROM starts WHERE note = 'marker'")" = 1 ] || fail "the marker row is gone"
[ "$(sql "SELECT count(*) FROM starts WHERE note = 'broken'")" = 0 ] || fail "C's write survived the restore"
[ "$(state 's["result"]')" = rolled_back ] || fail "state file result is $(state 's["result"]')"
[ "$(state '"'"$C"'" in s["bad"]')" = True ] || fail "C is not in the state file's bad list"
[ "$(state '(s["running"], s["failed_sha"])')" = "('$B', '$C')" ] || fail "state file after C: $(state 's')"
[ ! -e /var/lib/ha-deploy-status/sample.deploying ] || fail "the deploying marker was left behind"
ok "C rolled back; health reports B; the marker row is back and C's row is gone"

step "3b. poll after the rollback: C is on the bad list, so it is not retried and GitHub is not asked"
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out; fail "poll printed events for a bad head"; }
[ "$(health_commit)" = "$B" ] || fail "poll changed what runs after the rollback"
ok "the bad head was left alone"

step "4. the build ran as deploy-build"
[ "$(cat /opt/sample/current/built-by)" = deploy-build ] || fail "built-by says $(cat /opt/sample/current/built-by)"
ok "built-by says deploy-build"

step "5. the root helper takes one id and nothing else"
rc=0
/opt/ha-deploy/bin/ha-deploy-root build sample extra 2>/dev/null || rc=$?
[ "$rc" = 2 ] || fail "ha-deploy-root build sample extra exited $rc, expected 2"
if as_deploy "doas -n /opt/ha-deploy/bin/ha-deploy-root build sample extra" 2>/dev/null; then
	fail "doas let deploy run the helper with an extra argument"
fi
ok "ha-deploy-root build sample extra exits 2, and doas refuses it to deploy"

step "6. install.sh: a fresh install has the generic identity, and an upgrade keeps an older one"
ENVF=/etc/ha-deploy/ha-deploy.env
envval() { /opt/ha-deploy/venv/bin/python3 -I -c 'import sys; from hadeploy.listener import load_env; print(load_env(sys.argv[1]).get(sys.argv[2], ""))' "$ENVF" "$1"; }
[ "$(envval DEVICE_ID)" = ha_deploy ] || fail "fresh install: DEVICE_ID is '$(envval DEVICE_ID)'"
[ "$(envval DEVICE_NAME)" = "HA Deploy" ] || fail "fresh install: DEVICE_NAME is '$(envval DEVICE_NAME)'"
# What a release before 0.7.0 left behind: the identity fixed in the code, none in the env file.
sed -i '/^DEVICE_ID=/d; /^DEVICE_NAME=/d' "$ENVF"
echo 'KEEP_ME=1' >> "$ENVF"
cat >/opt/ha-deploy/lib/hadeploy/discovery.py <<'OLDCODE'
def device_payload(projects, base, previous=None):
    return {
        "dev": {"ids": ["rack2_deploy"], "name": "Rack 2 Deploy", "mf": "x",
                "mdl": "ha-deploy", "sw": "0"},
    }
OLDCODE
sh "$SRC/install.sh" >/tmp/upgrade.out 2>&1 || { cat /tmp/upgrade.out; fail "the upgrade run of install.sh failed"; }
[ "$(envval DEVICE_ID)" = rack2_deploy ] || fail "upgrade: DEVICE_ID is '$(envval DEVICE_ID)', expected the installed one"
[ "$(envval DEVICE_NAME)" = "Rack 2 Deploy" ] || fail "upgrade: DEVICE_NAME is '$(envval DEVICE_NAME)'"
[ "$(envval KEEP_ME)" = 1 ] || fail "upgrade: install.sh dropped a line from the env file"
grep -q '^DEVICE_ID = ' /opt/ha-deploy/lib/hadeploy/discovery.py || fail "upgrade: the code was not replaced"
sum1=$(md5sum < "$ENVF")
sh "$SRC/install.sh" >/tmp/upgrade.out 2>&1 || { cat /tmp/upgrade.out; fail "the third run of install.sh failed"; }
[ "$(md5sum < "$ENVF")" = "$sum1" ] || fail "re-running install.sh changed the env file"
ok "fresh: ha_deploy; upgrade: the installed id and name are kept, once, and nothing else changes"

printf '\nALL OK\n'
