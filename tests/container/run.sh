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

SRC=/usr/local/src/ha-deploy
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
health_commit() {	# [<url>], the app's without one
	wget -q -T 5 -O - "${1:-$HEALTH}" 2>/dev/null |
		python3 -c 'import json, sys; print(json.load(sys.stdin).get("commit", ""))' 2>/dev/null || true
}
state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$STATE" "$1"; }
sql() { su-exec sample python3 -c 'import sqlite3, sys; c = sqlite3.connect("/var/lib/sample/app.db"); r = c.execute(sys.argv[1]).fetchall(); c.commit(); print(r[0][0] if r else "")' "$1"; }

step "OpenRC stand-in and what a full Alpine host already has"
# /src belongs to whoever runs the rehearsal; root installs from a copy of its own.
mkdir -p /usr/local/src
cp -r /src "$SRC"
chown -R root:root "$SRC"
chmod -R go-w "$SRC"
apk add --no-cache su-exec >/dev/null
install -m 0755 "$HERE/rc-service" /sbin/rc-service
mkdir -p /etc/init.d /etc/logrotate.d /etc/periodic/15min /etc/periodic/hourly /etc/periodic/daily \
	/etc/periodic/weekly /etc/periodic/monthly

step "install.sh refuses a checkout that someone other than root can change"
refused() {
	if sh "$SRC/install.sh" >/tmp/refused.out 2>&1; then fail "install.sh ran from a checkout with $1"; fi
	grep -q "can be changed by a user other than root" /tmp/refused.out || { cat /tmp/refused.out; fail "wrong refusal for $1"; }
	[ ! -e /opt/ha-deploy ] || fail "install.sh installed something from a checkout with $1"
}
chown 1234 "$SRC/hadeploy/cli.py"; refused "a file of another user"; chown root "$SRC/hadeploy/cli.py"
chmod g+w "$SRC/bin"; refused "a directory its group can write"; chmod g-w "$SRC/bin"
chown 1234 /usr/local/src; refused "a parent directory of another user"; chown root /usr/local/src
chmod o+w /usr/local/src; refused "a parent directory anyone can write"; chmod o-w /usr/local/src
ok "refused each time, with nothing installed"

step "install.sh"
sh "$SRC/install.sh"
apk info -e logrotate >/dev/null || fail "install.sh did not install logrotate"
logrotate -d /etc/logrotate.d/ha-deploy >/dev/null 2>&1 || fail "logrotate -d /etc/logrotate.d/ha-deploy does not parse"
ok "logrotate is installed and the ha-deploy config parses"

step "install.sh records the commit it installed from"
# /src is a checkout only when it is a clean clone with a GitHub origin (CI); a local worktree
# mounted here has a .git file that points outside the container, so nothing is recorded.
if [ -f /opt/ha-deploy/COMMIT ]; then
	[ "$(sed -n 1p /opt/ha-deploy/COMMIT)" = "$(git -C "$SRC" rev-parse HEAD)" ] ||
		fail "COMMIT line 1 is not the checkout's HEAD"
	[ "$(sed -n 2p /opt/ha-deploy/COMMIT)" = "$SRC" ] || fail "COMMIT line 2 is $(sed -n 2p /opt/ha-deploy/COMMIT)"
	[ "$(stat -c '%U:%G %a' /opt/ha-deploy/COMMIT)" = "root:root 644" ] || fail "COMMIT is $(stat -c '%U:%G %a' /opt/ha-deploy/COMMIT)"
	ok "COMMIT records the checkout's HEAD (step 7 checks the file in full)"
else
	echo "note: /src is not a clean GitHub clone here, so install.sh recorded nothing (step 7 covers the file)"
fi
# Every poll below must stay off the real GitHub, so it runs without a record, as a dirty install would.
rm -f /opt/ha-deploy/COMMIT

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
# The root helper fetches the pinned repository from GitHub. Root's own git configuration, which
# deploy cannot write, serves that URL from the local bare repository.
git config --system "url.file://$ORIGIN.insteadOf" https://github.com/example/app.git
git config --system --add safe.directory "$ORIGIN"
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
SELF=/var/lib/ha-deploy-status/self.json
[ "$(python3 -c 'import json; s = json.load(open("'$SELF'")); print(s["schema"], s["installed"], s["latest_green"])')" = "1 None None" ] ||
	fail "self.json without a COMMIT file is: $(cat $SELF)"
[ "$(stat -c '%a' $SELF)" = 644 ] || fail "self.json is mode $(stat -c '%a' $SELF)"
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
for u in deploy deploy-build-sample; do
	for d in /opt/sample /opt/sample/releases "/opt/sample/releases/$B"; do
		if su-exec "$u" touch "$d/.probe" 2>/dev/null; then fail "$u can write in $d"; fi
	done
	if su-exec "$u" sh -c "echo x >>/opt/sample/releases/$B/app.py" 2>/dev/null; then fail "$u can change app.py"; fi
done
ok "deployed B; releases holds A and B; nothing under /opt/sample is writable by deploy or the build user"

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

step "4. the build ran as the project's own build user"
[ "$(cat /opt/sample/current/built-by)" = deploy-build-sample ] || fail "built-by says $(cat /opt/sample/current/built-by)"
ok "built-by says deploy-build-sample"

step "5. the root helper takes one id and nothing else"
rc=0
/opt/ha-deploy/bin/ha-deploy-root build sample extra 2>/dev/null || rc=$?
[ "$rc" = 2 ] || fail "ha-deploy-root build sample extra exited $rc, expected 2"
if as_deploy "doas -n /opt/ha-deploy/bin/ha-deploy-root build sample extra" 2>/dev/null; then
	fail "doas let deploy run the helper with an extra argument"
fi
ok "ha-deploy-root build sample extra exits 2, and doas refuses it to deploy"

step "5b. deploy cannot get root to install anything that was not merged"
as_deploy "sed -i 's/^description=.*/description=\"FORGED\"/' $CHECKOUT/deploy/sample.initd"
git_deploy "-C $CHECKOUT commit -q -am forged"
FORGED=$(as_deploy "git -C $CHECKOUT rev-parse HEAD")
ART=/var/lib/ha-deploy/artifacts/sample
for sha in "$FORGED" "$(echo "$FORGED" | tr 0-9a-f 1-9a-f0)"; do
	# the forged tree under its own commit, and under one that does not exist
	as_deploy "git -C $CHECKOUT archive --format=tar -o $ART/source.tar $FORGED"
	as_deploy "echo '{\"id\": \"sample\", \"sha\": \"$sha\"}' >$ART/request.json"
	if as_deploy "doas -n /opt/ha-deploy/bin/ha-deploy-root build sample" >/tmp/forged.out 2>&1; then
		cat /tmp/forged.out; fail "the root helper built a commit that is not on the branch"
	fi
	grep -q 'is not on main of example/app' /tmp/forged.out || { cat /tmp/forged.out; fail "refused for another reason"; }
	[ ! -e "/opt/sample/releases/$sha" ] || fail "the forged release exists"
done
for u in deploy deploy-build-sample; do
	if su-exec "$u" ls /var/lib/ha-deploy-fetch/sample.git >/dev/null 2>&1; then fail "$u can read the mirror"; fi
	if su-exec "$u" touch /var/lib/ha-deploy-fetch/x 2>/dev/null; then fail "$u can write beside the mirror"; fi
done
as_deploy "rm -f $ART/source.tar"
git_deploy "-C $CHECKOUT reset -q --hard origin/main"
[ "$(health_commit)" = "$B" ] || fail "the refused builds changed what runs"
ok "a commit that is not on the pinned branch is refused, whatever deploy hands over"

step "5c. a sidecar from the same repository: a project of its own, deployed and rolled back without the app"
REGISTRY=/etc/ha-deploy/projects.conf
MCPCHECKOUT=/srv/apps/app-mcp
MCPHEALTH=http://127.0.0.1:8905/healthz
MCPSTATE=/var/lib/ha-deploy-status/sample-mcp.json
MCP="sample-mcp name=\"Sample MCP\" mode=release repo=example/app manifest=deploy/mcp/app.toml src=$MCPCHECKOUT dest=/opt/sample-mcp service=sample-mcp user=sample-mcp health=$MCPHEALTH"
mcp_state() { python3 -c 'import json, sys; print(eval(sys.argv[2], {"s": json.load(open(sys.argv[1]))}))' "$MCPSTATE" "$1"; }
app_facts() {	# everything of the app that a job of its sidecar must leave alone
	cat /run/sample.pid "$STATE"; readlink /opt/sample/current
	find /opt/sample /var/lib/sample /var/backups/ha-deploy/sample /var/lib/ha-deploy/sample /var/lib/ha-deploy/artifacts/sample \
		-type f -exec md5sum {} + | sort
}
cp "$REGISTRY" /tmp/projects.conf
rules=$(md5sum </etc/doas.d/ha-deploy.conf)
for bad in "user=sample-mcp user=sample" "service=sample-mcp service=sample" "src=$MCPCHECKOUT src=$CHECKOUT/" \
	"dest=/opt/sample-mcp dest=/opt/sample" "user=sample-mcp data=/var/lib/sample/mcp@user=sample-mcp"; do
	{ cat /tmp/projects.conf; echo "$MCP" | sed "s|${bad%% *}|${bad#* }|" | tr @ ' '; } >"$REGISTRY"
	if /opt/ha-deploy/bin/ha-deploy-root sync-doas >/tmp/shared.out 2>&1; then fail "the helper took a sidecar with $bad"; fi
	grep -q "sample-mcp and sample must be separate projects" /tmp/shared.out || { cat /tmp/shared.out; fail "refused for another reason: $bad"; }
done
[ "$(md5sum </etc/doas.d/ha-deploy.conf)" = "$rules" ] || fail "a refused registry changed the doas rules"
{ cat /tmp/projects.conf; echo "$MCP"; } >"$REGISTRY"
/opt/ha-deploy/bin/ha-deploy-root sync-doas >/dev/null
ok "a sidecar that shares the app's user, service, checkout, destination, or data is refused"

git_deploy "clone -q $ORIGIN $MCPCHECKOUT"
as_deploy "ha-deploy manifest-check --project sample-mcp" | grep -q "^$MCPCHECKOUT/deploy/mcp/app.toml: manifest OK" ||
	fail "manifest-check did not read the sidecar's manifest"
before=$(app_facts)
as_deploy "ha-deploy adopt sample-mcp --sha $B" >/tmp/mcp.out 2>&1 || { cat /tmp/mcp.out; fail "adopting the sidecar failed"; }
[ "$(health_commit $MCPHEALTH)" = "$B" ] || fail "the sidecar reports '$(health_commit $MCPHEALTH)', expected B"
[ "$(cat /opt/sample-mcp/current/built-by)" = deploy-build-sample-mcp ] || fail "the sidecar was built by $(cat /opt/sample-mcp/current/built-by)"
[ "$(stat -c %U "/proc/$(cat /run/sample-mcp.pid)")" = sample-mcp ] || fail "the sidecar does not run as its own user"
cmp -s /opt/sample-mcp/current/.ha-deploy/app.toml "$MCPCHECKOUT/deploy/mcp/app.toml" || fail "the release holds another manifest"
if su-exec sample-mcp ls /var/lib/sample >/dev/null 2>&1; then fail "the sidecar can read the app's data"; fi
[ "$(app_facts)" = "$before" ] || fail "adopting the sidecar changed the app"
ok "adopted beside the app, with its own user, build user, release tree, and manifest"

# C, the head, changed only app.py, which the sidecar ignores: nothing to deploy, and GitHub is not asked.
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out /tmp/poll.err; fail "poll printed events for the app's own commit"; }
[ "$(mcp_state '(s["result"], s["running"])')" = "('current', '$B')" ] || fail "the sidecar after a commit to the app: $(mcp_state s)"
ok "a commit that changes only the app leaves the sidecar where it is"

as_deploy "sed -i 's/^import json/import json  # release D/' $WORK/mcp/server.py"
git_deploy "-C $WORK commit -q -am D"
D=$(as_deploy "git -C $WORK rev-parse HEAD")
git_deploy "-C $WORK push -q $ORIGIN $D:refs/heads/main"
before=$(app_facts)
as_deploy "ha-deploy run sample-mcp deploy" >/tmp/mcp.out 2>&1 || { cat /tmp/mcp.out; fail "deploying the sidecar failed"; }
[ "$(health_commit $MCPHEALTH)" = "$D" ] || fail "the sidecar reports '$(health_commit $MCPHEALTH)', expected D"
[ "$(app_facts)" = "$before" ] || fail "deploying the sidecar changed the app"
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out /tmp/poll.err; fail "poll printed events for the sidecar's own commit"; }
[ "$(health_commit)" = "$B" ] || fail "the sidecar's commit moved the app"
ok "a commit that changes only the sidecar deploys the sidecar, and the app stays on B"

before=$(app_facts)
su-exec sample-mcp sh -c 'echo marker >>/var/lib/sample-mcp/starts'
as_deploy "ha-deploy run sample-mcp rollback" >/tmp/mcp.out 2>&1 || { cat /tmp/mcp.out; fail "rolling the sidecar back failed"; }
[ "$(health_commit $MCPHEALTH)" = "$B" ] || fail "the sidecar reports '$(health_commit $MCPHEALTH)' after the rollback, expected B"
if grep -q marker /var/lib/sample-mcp/starts; then fail "the sidecar's data was not restored"; fi
[ "$(mcp_state '(s["running"], s["bad"])')" = "('$B', ['$D'])" ] || fail "the sidecar after the rollback: $(mcp_state s)"
[ "$(app_facts)" = "$before" ] || fail "rolling the sidecar back changed the app"
ok "the sidecar went back to B with its data, and nothing of the app moved"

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

step "7. install.sh records the commit, and nothing when the checkout is dirty; the poll reports without installing"
SELFSRC=/usr/local/src/ha-deploy-self
SELFORIGIN=/srv/origin/ha-deploy-self.git
install -d -o deploy -g deploy "$SELFSRC"
for f in hadeploy bin conf openrc install.sh .gitignore; do cp -r "$SRC/$f" "$SELFSRC/"; done
find "$SELFSRC" -name __pycache__ -prune -exec rm -rf {} +
chown -R deploy:deploy "$SELFSRC"
git_deploy "init -q -b main $SELFSRC"
git_deploy "init -q --bare -b main $SELFORIGIN"
# A GitHub URL, served from the local bare repository by the system git config: the poll stays off the
# network. The checkout's own config names a program, which must not run: the poll never uses it.
git_deploy "-C $SELFSRC remote add origin https://github.com/example/ha-deploy.git"
git config --system "url.$SELFORIGIN.insteadOf" https://github.com/example/ha-deploy
git_deploy "-C $SELFSRC config core.sshCommand 'touch /tmp/checkout-config-ran; false'"
git_deploy "-C $SELFSRC config url.ssh://git@checkout.example.com/.insteadOf https://github.com/"
git_deploy "-C $SELFSRC add -A"
git_deploy "-C $SELFSRC commit -q -m self"
git_deploy "-C $SELFSRC push -q $SELFORIGIN main"
SELFSHA=$(as_deploy "git -C $SELFSRC rev-parse HEAD")
chown -R root:root "$SELFSRC"
projsum=$(md5sum < /etc/ha-deploy/projects.conf)
sum1=$(md5sum < "$ENVF")
statesum=$(md5sum < "$STATE")
# As root would run it, from a terminal. A stand-in for doas, which the check at the end calls, reports
# whether what runs as deploy can open that terminal: if it can, it can type into it.
cat >/usr/local/bin/doas <<'EOF'
#!/bin/sh
if [ "$(id -un)" = deploy ]; then
	if (: </dev/tty) 2>/dev/null; then echo reached; else echo none; fi >/tmp/tty-probe
fi
exec /usr/bin/doas "$@"
EOF
chmod 0755 /usr/local/bin/doas
python3 -c 'import os, pty, sys; sys.exit(os.waitstatus_to_exitcode(pty.spawn(sys.argv[1:])))' \
	sh "$SELFSRC/install.sh" </dev/null >/tmp/self-install.out 2>&1 ||
	{ cat /tmp/self-install.out; fail "install.sh from the checkout failed"; }
rm /usr/local/bin/doas
[ "$(cat /tmp/tty-probe)" = none ] || fail "what install.sh runs as deploy can open root's terminal"
grep -q "registry OK" /tmp/self-install.out || fail "install.sh did not show what the check printed"
ok "install.sh runs the check as deploy, away from root's terminal"
[ "$(cat /opt/ha-deploy/COMMIT)" = "$(printf '%s\n%s\n%s' "$SELFSHA" "$SELFSRC" example/ha-deploy)" ] ||
	fail "COMMIT is: $(cat /opt/ha-deploy/COMMIT)"
[ "$(stat -c '%U:%G %a' /opt/ha-deploy/COMMIT)" = "root:root 644" ] || fail "COMMIT is $(stat -c '%U:%G %a' /opt/ha-deploy/COMMIT)"
if su-exec deploy sh -c 'echo x >> /opt/ha-deploy/COMMIT' 2>/dev/null; then fail "deploy can write COMMIT"; fi
[ "$(md5sum < "$ENVF")" = "$sum1" ] || fail "install.sh changed the env file"
[ "$(md5sum < /etc/ha-deploy/projects.conf)" = "$projsum" ] || fail "install.sh changed projects.conf"
[ "$(md5sum < "$STATE")" = "$statesum" ] || fail "install.sh changed a project's state file"
ok "COMMIT holds the SHA, the checkout, and the repo, root-owned 0644; config and state are untouched"
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out; fail "poll printed events"; }
[ "$(python3 -c 'import json; s = json.load(open("'$SELF'")); print(s["installed"], s["latest_green"])')" = "$SELFSHA None" ] ||
	fail "self.json after the poll is: $(cat $SELF)"
if grep "the remote gave no head commit" /tmp/poll.err; then fail "the poll could not read the remote head"; fi
[ ! -e /tmp/checkout-config-ran ] || fail "the poll ran a program that the checkout's git config names"
[ "$(git -C "$SELFSRC" rev-parse HEAD)" = "$SELFSHA" ] || fail "the poll moved the checkout"
ok "the poll read COMMIT and the remote head: installed, nothing newer, and the checkout was not touched"
echo '# local edit' >> "$SELFSRC/hadeploy/__init__.py"
sh "$SELFSRC/install.sh" >/tmp/self-install.out 2>&1 || { cat /tmp/self-install.out; fail "install.sh from a dirty checkout failed"; }
[ ! -e /opt/ha-deploy/COMMIT ] || fail "a dirty checkout left a COMMIT file"
as_deploy "ha-deploy poll" >/dev/null 2>&1 || fail "poll exited non-zero with no COMMIT"
[ "$(python3 -c 'import json; s = json.load(open("'$SELF'")); print(s["installed"], s["latest_green"])')" = "None None" ] ||
	fail "self.json with no COMMIT is: $(cat $SELF)"
ok "a dirty checkout removes the record, and the poll then reports unknown"

step "8. the daily cleanup deletes as deploy, so it cannot be led outside deploy's directories"
su-exec deploy mkdir -p /var/log/ha-deploy/sample
mkdir -p /var/log/ha-deploy/roots
touch -d 2020-01-01 /var/log/ha-deploy/sample/old.log /var/log/ha-deploy/roots/old.log
su-exec deploy touch /var/log/ha-deploy/sample/new.log
sh /etc/periodic/daily/ha-deploy-cleanup || true
[ ! -e /var/log/ha-deploy/sample/old.log ] || fail "the cleanup left an old job log"
[ -e /var/log/ha-deploy/sample/new.log ] || fail "the cleanup deleted a new job log"
[ -e /var/log/ha-deploy/roots/old.log ] || fail "the cleanup runs as root"
rm -rf /var/log/ha-deploy/roots
ok "old job logs are deleted, and only where deploy may"

step "9. recipe mode: what the repository runs is not deploy, and finds none of its secrets"
apk add --no-cache nodejs npm >/dev/null
# Runs as npm's install script, as test=, and as the wheel's build backend: says who it is, and fails
# when it can read what deploy can.
cat >/tmp/probe.sh <<'EOF'
#!/bin/sh
for f in /etc/ha-deploy/ha-deploy.env /etc/ha-deploy/keys /var/lib/ha-deploy/artifacts; do
	if [ -r "$f" ]; then echo "can read $f"; exit 1; fi
done
if doas -n /opt/ha-deploy/bin/ha-deploy-root promote web 2>/dev/null; then echo "can use doas"; exit 1; fi
if env | grep -q MQTT; then echo "has the environment of deploy"; exit 1; fi
id -un
EOF
recipe_repo() {	# <id>, with its files already in /srv/apps/<id>
	cp /tmp/probe.sh "/srv/apps/$1/probe.sh"; chmod 0755 "/srv/apps/$1/probe.sh"
	chown -R deploy:deploy "/srv/apps/$1"
	git_deploy "init -q -b main /srv/apps/$1"
	git_deploy "-C /srv/apps/$1 add -A"
	git_deploy "-C /srv/apps/$1 commit -q -m one"
	as_deploy "git clone -q --bare /srv/apps/$1 /srv/origin/$1.git"
	git_deploy "-C /srv/apps/$1 remote add origin /srv/origin/$1.git"
	git_deploy "-C /srv/apps/$1 fetch -q origin"
	as_deploy "ha-deploy baseline $1 --sha HEAD" >/dev/null || fail "baseline of $1 failed"
}
mkdir -p /srv/apps/web /srv/apps/pkg/pkg
cat >/srv/apps/web/package.json <<'EOF'
{"name": "web", "version": "1.0.0",
 "scripts": {"postinstall": "mkdir -p node_modules/dep && ./probe.sh > node_modules/dep/built-by"}}
EOF
echo '{"name": "web", "version": "1.0.0", "lockfileVersion": 3, "requires": true, "packages": {"": {"name": "web", "version": "1.0.0", "hasInstallScript": true}}}' \
	>/srv/apps/web/package-lock.json
echo 'console.log(1)' >/srv/apps/web/server.js
cat >/srv/apps/pkg/pyproject.toml <<'EOF'
[build-system]
requires = ["setuptools"]
build-backend = "setuptools.build_meta"
[project]
name = "pkg"
version = "1.0"
[tool.setuptools]
packages = ["pkg"]
[tool.setuptools.package-data]
pkg = ["built-by"]
EOF
cat >/srv/apps/pkg/setup.py <<'EOF'
import subprocess
from setuptools import setup
with open("pkg/built-by", "w") as f:
    f.write(subprocess.run(["./probe.sh"], check=True, capture_output=True, text=True).stdout)
setup()
EOF
echo 'VALUE = 1' >/srv/apps/pkg/pkg/__init__.py
python3 -m venv /opt/pkg/venv
cat >>/etc/ha-deploy/projects.conf <<'EOF'
web name="Web" recipe=node src=/srv/apps/web dest=/opt/web service=sample files="server.js package.json" test="sh -c './probe.sh && test -d node_modules/dep'"
pkg name="Pkg" recipe=wheel src=/srv/apps/pkg dest=/opt/pkg service=sample test="./probe.sh"
EOF
recipe_repo web
recipe_repo pkg
/opt/ha-deploy/bin/ha-deploy-root sync-doas >/dev/null
grep -q "MQTT" "$ENVF" || fail "there is no MQTT setting to look for"
for id in web pkg; do
	as_deploy "ha-deploy run $id deploy" >"/tmp/$id.out" 2>&1 || { cat "/tmp/$id.out"; fail "deploy of $id failed"; }
	[ -z "$(ls -A /var/lib/ha-deploy-build)" ] || fail "the build of $id left its scratch behind"
	grep -q " deploy-build-$id\$" "/var/log/ha-deploy/$id/"*-deploy.log ||
		{ cat "/tmp/$id.out"; fail "the test of $id did not run as deploy-build-$id"; }
done
[ "$(cat /opt/web/node_modules/dep/built-by)" = deploy-build-web ] || fail "npm ran as $(cat /opt/web/node_modules/dep/built-by)"
[ "$(cat /opt/pkg/venv/lib/python3*/site-packages/pkg/built-by)" = deploy-build-pkg ] || fail "the wheel was not built as deploy-build-pkg"
[ "$(/opt/pkg/venv/bin/python3 -c 'import pkg; print(pkg.VALUE)')" = 1 ] || fail "the wheel is not installed"
[ ! -e /srv/apps/web/node_modules ] || fail "the build wrote to the checkout"
loose=$(find /opt/web /opt/pkg ! -type l \( ! -user root -o -perm -0020 -o -perm -0002 \))
[ -z "$loose" ] || fail "not root's, or writable by others: $loose"
ok "npm, the tests, and the wheel's backend ran as the project's build user, and both apps were deployed"

step "10. compose mode: deploy sees what runs through a read-only verb, and the poll reports a newer image"
# The real `docker compose` reads the files here (it needs no engine for that). There is no engine in this
# container, so tests/container/engine.py plays it: images, containers, pulls, and recreates.
apk add --no-cache docker-cli docker-cli-compose >/dev/null
mv /usr/bin/docker /usr/bin/docker.real
dig() { printf 'sha256:%s' "$(printf '%s' "$1" | sha256sum | cut -d' ' -f1)"; }
install -m 0755 "$HERE/engine.py" /usr/bin/docker
# start | release <version> <health>: what the stand-in engine and its registry have.
cat >/tmp/engine.py <<'EOF'
import hashlib, json, sys
def dig(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()
def image(v):
    return {"Id": dig(v + "-image"), "RepoDigests": ["ghcr.io/example/app@" + dig(v)], "Os": "linux",
            "Architecture": "amd64", "Size": 1000000}
ref = "ghcr.io/example/app:latest"
if sys.argv[1] == "start":
    w = {"registry": {ref: image("old")}, "health": {}, "images": [{**image("old"), "RepoTags": [ref]}], "containers": []}
else:
    w = json.load(open("/tmp/engine.json"))
    w["registry"][ref] = image(sys.argv[2])
    w["health"][dig(sys.argv[2] + "-image")] = sys.argv[3]
json.dump(w, open("/tmp/engine.json", "w"))
EOF
mkdir -p /opt/box
cat >/opt/box/compose.yaml <<'EOF'
services:
  app:
    image: ${APP_IMAGE}:latest
    network_mode: host
    environment:
      PASSWORD: hunter2
  other:
    image: registry.example.com/other:1.2.3
  off:
    image: ghcr.io/example/off:latest
    profiles: [never]
EOF
echo 'APP_IMAGE=ghcr.io/example/app' >/opt/box/.env
python3 /tmp/engine.py start
docker compose -f /opt/box/compose.yaml up -d --no-deps app
rm -f /tmp/docker-calls
echo 'box name="Box" mode=compose compose=/opt/box/compose.yaml services=app' >>/etc/ha-deploy/projects.conf
/opt/ha-deploy/bin/ha-deploy-root sync-doas >/dev/null
[ "$(sed -n 's/^permit nopass deploy as root cmd .* args \(.*\) box$/\1/p' /etc/doas.d/ha-deploy.conf | xargs)" = \
	"compose-inspect compose-upgrade compose-rollback compose-confirm" ] || fail "doas rules for box: $(grep ' box$' /etc/doas.d/ha-deploy.conf)"
VERB="doas -n /opt/ha-deploy/bin/ha-deploy-root compose-inspect box"
as_deploy "$VERB" >/tmp/box.json || fail "deploy cannot run compose-inspect"
python3 - /tmp/box.json "$(dig old)" <<'EOF' || { cat /tmp/box.json; fail "compose-inspect printed something else"; }
import json, sys
doc = json.load(open(sys.argv[1]))
app, = doc["services"]
assert set(app) == {"name", "image", "edited", "container", "installed", "local"}
assert doc["blocked"] is None and doc["upgrade"] is None and app["edited"] is False
assert app["image"] == "ghcr.io/example/app:latest", "interpolated from .env"
assert app["container"] == {"state": "running", "health": "healthy", "restarts": 0} and app["installed"]["digests"] == [sys.argv[2]]
EOF
if grep -q hunter2 /tmp/box.json; then fail "compose-inspect printed a secret of the compose file"; fi
if as_deploy "$VERB extra" 2>/dev/null; then fail "doas let deploy add an argument to compose-inspect"; fi
if as_deploy "doas -n /usr/bin/docker ps" 2>/dev/null; then fail "deploy can run docker as root"; fi
if id -nG deploy | grep -qw docker; then fail "deploy is in the docker group"; fi
ok "deploy reads the project through the verb, without the file's secrets, and gets nothing else"
# The registry's answer is in the cache already, so the poll stays off the network.
su-exec deploy python3 - "$(dig new)" "$(dig new-manifest)" "$(dig new-image)" <<'EOF'
import json, sys, time
path = "/var/lib/ha-deploy/poll.json"
try:
    data = json.load(open(path))
except OSError:
    data = {}
digest, manifest, config = sys.argv[1:]
data["compose"] = {"hosts": {"ghcr.io": {"until": time.time() + 3600, "fails": 1, "reason": "not asked here"}}, "images": {"ghcr.io/example/app:latest": {
    "at": time.time(), "digest": digest, "problem": None,
    "platforms": {"linux/amd64": {"manifest": manifest, "config": config, "problem": None}}}}}
json.dump(data, open(path, "w"))
EOF
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/tmp/poll.err || { cat /tmp/poll.err; fail "poll exited non-zero"; }
[ "$(cut -d' ' -f1,2 /tmp/poll.out)" = "image_available box" ] || { cat /tmp/poll.out /tmp/poll.err; fail "poll events for a newer image"; }
box() { python3 -c 'import json, sys; print(eval(sys.argv[1], {"c": json.load(open("/var/lib/ha-deploy-status/box.json"))["compose"]}))' "$1"; }
[ "$(box '(c["status"], c["image_state"], c["error"], c["services"][0]["available"])')" = "('running', 'behind', None, '$(dig new)')" ] ||
	fail "box.json is: $(cat /var/lib/ha-deploy-status/box.json)"
as_deploy "ha-deploy poll" >/tmp/poll.out 2>/dev/null || fail "the second poll exited non-zero"
[ ! -s /tmp/poll.out ] || { cat /tmp/poll.out; fail "the same image was reported twice"; }
as_deploy "ha-deploy status box" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "ha-deploy status box failed"; }
grep -q "containers running, images behind" /tmp/box.out || { cat /tmp/box.out; fail "ha-deploy status box said something else"; }
if grep -Ev '^(compose -f /opt/box/compose.yaml config --format json|compose -f /opt/box/compose.yaml config --hash|ps -a -q |inspect --type container |image inspect )' /tmp/docker-calls; then
	fail "docker was asked for more than it takes to read"
fi
ok "one image_available event, the state file, and status agree; docker was only read"
chmod g+w /opt/box/compose.yaml
if as_deploy "$VERB" >/tmp/box.out 2>&1; then fail "compose-inspect used a file its group can write"; fi
grep -q "/opt/box/compose.yaml is owned by uid 0 with mode 0664" /tmp/box.out || { cat /tmp/box.out; fail "refused for another reason"; }
as_deploy "ha-deploy poll" >/dev/null 2>&1 || fail "poll exited non-zero for a refused compose file"
box 'c["error"]' | grep -q "mode 0664" || fail "box.json does not say why: $(box 'c["error"]')"
[ "$(health_commit)" = "$B" ] || fail "the refused project changed another one"
as_deploy "ha-deploy list" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "one refused project broke the others"; }
chmod g-w /opt/box/compose.yaml
as_deploy "$VERB" >/dev/null || fail "the repaired file is still refused"
ok "a compose file its group can write is refused with its path and mode, and only that project is affected"

step "11. compose mode: an upgrade, one that is not healthy and is rolled back, and a refusal"
file_sum=$(sha256sum /opt/box/compose.yaml)
runs() { python3 -c 'import json; c, = json.load(open("/tmp/engine.json"))["containers"]; print(c["Image"])'; }
on_disk() { python3 -c 'import json; print(*[i["Id"] for i in json.load(open("/tmp/engine.json"))["images"]], sep="\n")' | grep -qx "$1"; }
result() { python3 -c 'import json; s = json.load(open("/var/lib/ha-deploy-status/box.json")); print(s["result"], s["failed_step"])'; }
python3 /tmp/engine.py release good healthy
as_deploy "ha-deploy run box upgrade" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "the upgrade failed"; }
[ "$(runs)" = "$(dig good-image)" ] || { cat /tmp/box.out; fail "the new image does not run"; }
[ "$(result)" = "deployed None" ] || fail "result after an upgrade: $(result)"
on_disk "$(dig old-image)" || fail "the previous image was not kept"
if grep -q hunter2 /tmp/box.out; then fail "the job printed a secret"; fi
as_deploy "ha-deploy run box upgrade" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "a second upgrade failed"; }
[ "$(result)" = "current None" ] || fail "result with nothing new: $(result)"
ok "a newer image runs, and the one before is still there"

python3 /tmp/engine.py release broken unhealthy
if as_deploy "ha-deploy run box upgrade" >/tmp/box.out 2>&1; then cat /tmp/box.out; fail "an unhealthy image counted as a success"; fi
[ "$(runs)" = "$(dig good-image)" ] || { cat /tmp/box.out; fail "the previous image was not put back"; }
[ "$(result)" = "rolled_back verify" ] || { cat /tmp/box.out; fail "result after an unhealthy image: $(result)"; }
grep -q "app: its health check says unhealthy" /tmp/box.out || { cat /tmp/box.out; fail "the job does not say why"; }
grep -q '"rolled_back"' /var/lib/ha-deploy/outbox.json || fail "no event was left for Home Assistant"
if on_disk "$(dig broken-image)"; then fail "the image that failed is still on disk"; fi
[ "$(stat -c '%U %a' /var/lib/ha-deploy-compose /var/lib/ha-deploy-compose/box/last.log | xargs)" = "root 700 root 600" ] ||
	fail "others can read root's record"
[ "$(sha256sum /opt/box/compose.yaml)" = "$file_sum" ] || fail "the compose file was changed"
as_deploy "$VERB" | python3 -c 'import json, sys; d = json.load(sys.stdin); assert d["blocked"] is None and d["services"][0]["edited"] is False, d' ||
	fail "the deployer's own override is in the way of the next upgrade"
ok "an unhealthy image was replaced by the previous one, pinned by digest in root's own override"

python3 /tmp/engine.py release better healthy
as_deploy "ha-deploy run box upgrade" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "the upgrade after a rollback failed"; }
[ "$(runs)" = "$(dig better-image)" ] || fail "the upgrade after a rollback did not run the new image"
[ ! -e /var/lib/ha-deploy-compose/box/override.yaml ] || fail "the override outlived the next upgrade"
as_deploy "ha-deploy run box rollback" >/tmp/box.out 2>&1 || { cat /tmp/box.out; fail "the rollback by hand failed"; }
[ "$(runs)" = "$(dig good-image)" ] || fail "the rollback by hand did not put the previous image back"
ok "the next upgrade works, and so does a rollback by hand"

if grep -E 'prune|--force| -f$' /tmp/docker-calls; then fail "something was pruned or forced"; fi
printf 'services:\n  app:\n    mem_limit: 64m\n' >/opt/box/compose.override.yaml
docker compose -f /opt/box/compose.yaml pull --quiet app
docker compose -f /opt/box/compose.yaml -f /opt/box/compose.override.yaml up -d --no-deps app
: >/tmp/docker-calls
if as_deploy "ha-deploy run box upgrade" >/tmp/box.out 2>&1; then fail "a container of two compose files was recreated from one"; fi
grep -q "was created from /opt/box/compose.yaml and /opt/box/compose.override.yaml, not from /opt/box/compose.yaml alone" /tmp/box.out ||
	{ cat /tmp/box.out; fail "refused for another reason"; }
if grep -E '(^| )(pull|up|tag|rm) ' /tmp/docker-calls; then fail "docker was changed before the refusal"; fi
ok "a container that was started from two compose files is left alone, before anything is pulled"

printf '\nALL OK\n'
