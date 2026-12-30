#!/usr/bin/env python3
"""Local E2E: subscribe (challenge) -> trigger (signed webhook) -> unsubscribe.
Mock callback verifies Standard Webhooks signature independently."""
import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ["DOTS_EVENTS_ALLOW_HTTP_LOCAL"] = "1"
sys.path.insert(0, HERE)
import dots_mcp_server as srv  # noqa: E402

SECRET = "whsec_" + base64.b64encode(b"k" * 32).decode()
received = []


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        # independent signature verification
        key = base64.b64decode(SECRET[6:])
        signed = f"{self.headers['webhook-id']}.{self.headers['webhook-timestamp']}.".encode() + body
        expect = "v1," + base64.b64encode(
            hmac.new(key, signed, hashlib.sha256).digest()).decode()
        assert hmac.compare_digest(expect, self.headers["webhook-signature"]), "bad signature"
        obj = json.loads(body)
        received.append(obj)
        if obj.get("type") == "verification":
            out = json.dumps({"challenge": obj["challenge"]}).encode()
        else:
            out = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def rpc(method, params=None):
    return srv.handle_request({"jsonrpc": "2.0", "id": 1, "method": method,
                               "params": params or {}})


def main():
    srv.SUBS_PATH = os.path.join(HERE, ".test-subscriptions.json")
    if os.path.exists(srv.SUBS_PATH):
        os.remove(srv.SUBS_PATH)
    http = HTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=http.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{http.server_address[1]}/callback_test"

    # capabilities + list
    d = rpc("server/discover")["result"]
    assert d["capabilities"]["events"] == {}, d
    ev = rpc("events/list")["result"]["events"]
    assert ev[0]["name"] == "outbox.task_created" and ev[0]["delivery"] == ["webhook"]

    # bad secret rejected
    bad = rpc("events/subscribe", {"name": "outbox.task_created", "arguments": {},
              "delivery": {"mode": "webhook", "url": url, "secret": "whsec_AAAA"}})
    assert bad["error"]["code"] == -32602, bad

    # subscribe -> challenge verified, stored 0600, secret not in response
    ok = rpc("events/subscribe", {"name": "outbox.task_created",
             "arguments": {"queue": "dots"},
             "delivery": {"mode": "webhook", "url": url, "secret": SECRET}})
    assert "result" in ok and ok["result"]["id"].startswith("sub_"), ok
    assert SECRET not in json.dumps(ok)
    assert oct(os.stat(srv.SUBS_PATH).st_mode)[-3:] == "600"
    assert received[-1]["type"] == "verification"

    # trigger via subprocess (same code path as the CLI), env carries test subs path
    env = dict(os.environ, DOTS_EVENTS_ALLOW_HTTP_LOCAL="1")
    # point trigger at test dir by running a copy-local invocation
    code = (
        "import sys; sys.path.insert(0, %r); import dots_mcp_server as s;"
        "s.SUBS_PATH=%r; sys.argv=['dots_trigger.py','--force','--file','00-cli-ping-20261230.md'];"
        "import dots_trigger; sys.exit(dots_trigger.main())" % (HERE, srv.SUBS_PATH))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "delivered" in r.stdout and SECRET not in r.stdout
    evt = received[-1]
    assert evt["name"] == "outbox.task_created"
    assert evt["data"]["task_file"] == "00-cli-ping-20261230.md"

    # private URL rejected when local allowance off
    del os.environ["DOTS_EVENTS_ALLOW_HTTP_LOCAL"]
    assert srv.validate_callback_url("https://127.0.0.1/cb") == "non_public_address"
    assert srv.validate_callback_url("http://example.com/cb") == "https_required"

    # unsubscribe -> trigger reports no subscription (exit 3)
    un = rpc("events/unsubscribe", {"name": "outbox.task_created",
             "arguments": {"queue": "dots"},
             "delivery": {"mode": "webhook", "url": url}})
    assert un["result"]["unsubscribed"] is True, un
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env)
    assert r.returncode == 3, (r.stdout, r.stderr)

    os.remove(srv.SUBS_PATH)
    print("test_events PASS (discover/list/bad-secret/subscribe-challenge/"
          "trigger-signed/private-reject/unsubscribe/no-sub-exit3)")


if __name__ == "__main__":
    main()
