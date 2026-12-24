# Mosquitto ACL (not in effect)

`accesscontrollist.example` and `acl.conf.example` are a least-privilege ACL for the HA
Mosquitto app (see the comments in `accesscontrollist.example`). **They do not restrict
anything with the app as shipped**, so they are kept here but disabled
(`customize.active: false`).

Why: the app (verified on 7.1.3 / mosquitto 2.1.2; unchanged since app 6.0.0, May 2021)
loads the go-auth plugin with an HTTP backend whose `/superuser` and `/acl` endpoints are
served by the app's internal nginx as `return 200;` for every user
(`mosquitto/rootfs/usr/share/tempio/nginx.gtpl`). Every login is therefore a superuser,
go-auth grants every ACL check, and mosquitto's own `acl_file` is never consulted.
Tested 2026-11-06: with this ACL loaded, a command published to `homelab/deploy/+/set`
by the `ha-deploy` login (which only has `read` there) was still delivered.

Consequence for ha-deploy: any broker login can publish deploy commands. The listener
bounds the damage (actions only, nothing but GitHub `main`, 30 s freshness, no retained
commands, installer guard; in release mode, no deploy of a commit that is held, marked bad, or not
green, and no lifting of a hold set on the host), so the worst case is an unwanted restart, rollback,
hold, or deploy of the newest commit.

Your own copies, `accesscontrollist` and `acl.conf` (without `.example`), are gitignored
here so a real ACL never gets committed:

```sh
cp conf/mosquitto/accesscontrollist.example conf/mosquitto/accesscontrollist
cp conf/mosquitto/acl.conf.example conf/mosquitto/acl.conf
# edit accesscontrollist: replace the example users (client1, deckbridge) with your own
```

To re-enable once the app enforces ACLs: copy both files to `/share/mosquitto/` as
`accesscontrollist` and `acl.conf` (`chmod 600` the ACL), set
`customize: {active: true, folder: mosquitto}`, Save, Restart, then verify with `ha-deploy pub <id> status` from the ha-deploy host — it must NOT show up as
ACCEPTED in `/var/log/ha-deploy/listener.log`.
