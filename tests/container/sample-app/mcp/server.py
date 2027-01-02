"""The sample app's sidecar for the container rehearsal: a service of its own from the same repository.

Serves /healthz on 127.0.0.1:8905 with the COMMIT of its own release, and adds a line to
/var/lib/sample-mcp/starts at each start. It imports nothing from the app.
"""
import http.server
import json
import os

RELEASE = os.path.dirname(os.path.realpath(__file__))


def commit():
    with open(os.path.join(RELEASE, "COMMIT"), encoding="utf-8") as f:
        return f.readline().strip()


class Health(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = json.dumps({"status": "ok", "commit": commit()}).encode()
        self.send_response(200 if self.path == "/healthz" else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    with open("/var/lib/sample-mcp/starts", "a", encoding="utf-8") as f:
        f.write(commit() + "\n")
    http.server.ThreadingHTTPServer(("127.0.0.1", 8905), Health).serve_forever()
