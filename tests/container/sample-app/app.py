"""Sample app for the container rehearsal (tests/container/run.sh).

Serves /healthz on 127.0.0.1:8900 with the first line of the COMMIT file in its own release
directory, read on every request, and records each start in a SQLite database under
/var/lib/sample, so the rehearsal can see whether a rollback put the data back.
"""
import http.server
import json
import os
import sqlite3
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))     # the release directory, not `current`
DB = "/var/lib/sample/app.db"
BROKEN = False                                          # the rehearsal's third commit sets True


def commit():
    with open(os.path.join(HERE, "COMMIT"), encoding="utf-8") as f:
        return f.readline().strip()


def record(note):
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS starts (at REAL, sha TEXT, note TEXT)")
    db.execute("INSERT INTO starts VALUES (?, ?, ?)", (time.time(), commit(), note))
    db.commit()
    db.close()


class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        if self.path != "/healthz":
            self.send_error(404)
            return
        body = json.dumps({"status": "ok", "commit": commit()}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def main():
    record("start")
    if BROKEN:
        record("broken")            # a write the rollback must undo
        sys.exit("broken on purpose")
    http.server.ThreadingHTTPServer(("127.0.0.1", 8900), Health).serve_forever()


if __name__ == "__main__":
    main()
