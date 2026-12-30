#!/usr/bin/env python3
"""Minimal read-mostly MCP server (stdio, JSON-RPC) for Dots handoff.
Tools: get_brief(name), submit_draft(task_id, content), list_outbox()
Events (MCP Events, OpenAI developers.openai.com/plugins/build/mcp-events):
  outbox.task_created via events/list|subscribe|unsubscribe, webhook delivery.
  Subscription (callback URL + signing secret) is stored 0600 on this host only,
  never returned or logged. Delivery is fired by dots_trigger.py (CLI / path unit).
No shell, no ledger, no message sending. Subscription secrets are stored 0600.
"""
import base64
import datetime
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
BRIEFS = os.environ.get("DOTS_BRIEFS_DIR", os.path.join(BASE, "briefs"))
SUBS_PATH = os.path.join(BASE, ".subscriptions.json")
ALLOWED_BRIEFS = {x.strip() for x in os.environ.get("DOTS_ALLOWED_BRIEFS", "").split(",") if x.strip()}
SERVER_INFO = {"name": "dots-handoff", "version": "0.3.0"}
LEGACY_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
CACHE_HINTS = {"ttlMs": 60_000, "cacheScope": "private"}
EVENT_NAME = "outbox.task_created"
MAX_TTL_MS = 7 * 24 * 3600 * 1000
TOOLS = [
    {
        "name": "get_brief",
        "title": "Read a Dots brief",
        "description": "Read an allowed Dots brief by filename",
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object", "properties": {"name": {"type": "string"}},
            "required": ["name"], "additionalProperties": False,
        },
    },
    {
        "name": "submit_draft",
        "title": "Submit a draft for review",
        "description": "Submit a draft/result for human review (inbox only, never sent)",
        "annotations": {
            "readOnlyHint": False, "destructiveHint": False, "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}, "content": {"type": "string"}},
            "required": ["task_id", "content"], "additionalProperties": False,
        },
    },
    {
        "name": "get_outbox",
        "title": "Read an outbox task",
        "description": "Read one waiting task file from outbox by filename",
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "inputSchema": {
            "type": "object", "properties": {"name": {"type": "string"}},
            "required": ["name"], "additionalProperties": False,
        },
    },
    {
        "name": "list_outbox",
        "title": "List outbox tasks",
        "description": "List task inputs waiting in outbox",
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]
EVENT_DEF = {
    "name": EVENT_NAME,
    "description": "A new task file was placed in the dots-handoff outbox queue.",
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {"queue": {"type": "string", "enum": ["dots"],
                                   "description": "Queue to monitor."}},
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "task_file": {"type": "string"},
            "outbox_count": {"type": "integer"},
        },
        "required": ["task_file", "outbox_count"],
        "additionalProperties": False,
    },
}


def call(name, args):
    if name == "get_brief":
        filename = args["name"]
        if filename not in ALLOWED_BRIEFS:
            return {"error": "brief not allowed"}
        briefs_real = os.path.realpath(BRIEFS)
        path = os.path.realpath(os.path.join(briefs_real, filename))
        if os.path.commonpath([briefs_real, path]) != briefs_real or os.path.islink(os.path.join(BRIEFS, filename)):
            return {"error": "brief not allowed"}
        with open(path, encoding="utf-8") as f:
            return {"name": filename, "content": f.read(20000)}
    if name == "submit_draft":
        task_id = args["task_id"]
        content = args["content"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", task_id):
            return {"error": "bad task_id"}
        if len(content) > 50000:
            return {"error": "too large"}
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S")
        os.makedirs(os.path.join(BASE, "inbox"), exist_ok=True)
        path = os.path.join(BASE, "inbox", f"{task_id}-{ts}-{secrets.token_hex(3)}.md")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        return {"saved": os.path.basename(path), "status": "awaiting_review"}
    if name == "get_outbox":
        filename = args["name"]
        if not re.fullmatch(r"[A-Za-z0-9._-]+\.md", filename) or ".." in filename:
            return {"error": "bad name"}
        path = os.path.join(BASE, "outbox", filename)
        if os.path.islink(path) or not os.path.isfile(path):
            return {"error": "not found"}
        if os.path.getsize(path) > 200_000:
            return {"error": "too large"}
        with open(path, encoding="utf-8") as f:
            return {"name": filename, "content": f.read(20000)}
    if name == "list_outbox":
        directory = os.path.join(BASE, "outbox")
        return {"files": sorted(os.listdir(directory)) if os.path.isdir(directory) else []}
    return {"error": "unknown tool"}


# ---------- MCP Events ----------
def _allow_local():
    # Test-only escape hatch; never set in production units.
    return os.environ.get("DOTS_EVENTS_ALLOW_HTTP_LOCAL") == "1"


def load_subs():
    try:
        with open(SUBS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return []
        now = int(time.time())
        return [s for s in data if isinstance(s, dict) and isinstance(s.get("id"), str) and isinstance(s.get("url"), str) and isinstance(s.get("secret"), str) and s.get("expires_at", 0) > now]
    except (OSError, ValueError):
        return []


def save_subs(subs):
    tmp = SUBS_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(subs, f, ensure_ascii=False)
    os.replace(tmp, SUBS_PATH)
    os.chmod(SUBS_PATH, 0o600)


def sign(secret, msg_id, timestamp, body_bytes):
    key = base64.b64decode(secret[len("whsec_"):])
    signed = f"{msg_id}.{timestamp}.".encode() + body_bytes
    digest = hmac.new(key, signed, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def validate_callback_url(url):
    """Return error reason string or None. HTTPS + public address only."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "bad_url"
    if _allow_local() and parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost"):
        return None
    if parts.scheme != "https" or not parts.hostname:
        return "https_required"
    if parts.username or parts.password:
        return "userinfo_forbidden"
    if parts.port not in (None, 443):
        return "port_forbidden"
    try:
        infos = socket.getaddrinfo(parts.hostname, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return "dns_failed"
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return "non_public_address"
    return None


def post_signed(url, secret, sub_id, msg_id, body_obj, timeout=10):
    reason = validate_callback_url(url)
    if reason:
        raise ValueError("callback_" + reason)
    body = json.dumps(body_obj, ensure_ascii=False, separators=(",", ":")).encode()
    ts = str(int(time.time()))
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "dots-handoff/0.3.0",
        "webhook-id": msg_id,
        "webhook-timestamp": ts,
        "webhook-signature": sign(secret, msg_id, ts, body),
        "X-MCP-Subscription-Id": sub_id,
    })
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(req, timeout=timeout) as resp:
        return resp.status, resp.read(65536)


def _sub_id(name, arguments, url):
    canon = json.dumps({"name": name, "arguments": arguments, "url": url},
                       sort_keys=True, separators=(",", ":"))
    return "sub_" + hashlib.sha256(canon.encode()).hexdigest()[:24]


def _log_event_result(reason):
    try:
        with open(os.path.join(BASE, "method-log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()),
                                "method": "events/subscribe:" + reason}) + "\n")
    except OSError:
        pass


def events_subscribe(params):
    name = params.get("name")
    arguments = params.get("arguments") or {}
    delivery = params.get("delivery") or {}
    if not isinstance(delivery, dict):
        return None, (-32602, "invalid delivery", None)
    if isinstance(arguments, dict):
        arguments = {"queue": arguments.get("queue", "dots")}
    if name != EVENT_NAME or not isinstance(arguments, dict) \
            or set(arguments) - {"queue"} or arguments.get("queue", "dots") != "dots":
        _log_event_result("invalid_event"); return None, (-32602, "invalid event or arguments", None)
    if delivery.get("mode") != "webhook":
        _log_event_result("not_webhook"); return None, (-32602, "webhook delivery only", None)
    url, secret = delivery.get("url"), delivery.get("secret")
    if not isinstance(url, str) or not isinstance(secret, str) \
            or not secret.startswith("whsec_"):
        _log_event_result("invalid_delivery"); return None, (-32602, "invalid delivery", None)
    try:
        key = base64.b64decode(secret[len("whsec_"):], validate=True)
    except Exception:
        _log_event_result("invalid_secret"); return None, (-32602, "invalid secret", None)
    if not 24 <= len(key) <= 64:
        _log_event_result("invalid_secret_length"); return None, (-32602, "invalid secret length", None)
    reason = validate_callback_url(url)
    if reason:
        _log_event_result("callback_"+reason); return None, (-32015, "CallbackEndpointError", {"reason": reason})
    sub_id = _sub_id(name, arguments, url)
    subs = load_subs()
    existing = next((s for s in subs if s["id"] == sub_id), None)
    # Verify callback (challenge echo) unless same url verified within 1h.
    now = int(time.time())
    verified_at = existing.get("verified_at", 0) if existing else 0
    if not (existing and verified_at > now - 3600
            and existing.get("url") == url
            and existing.get("secret") == secret):
        challenge = secrets.token_urlsafe(24)
        try:
            status, raw = post_signed(url, secret, sub_id,
                                      "msg_verification_" + secrets.token_hex(8),
                                      {"type": "verification", "challenge": challenge})
            echoed = json.loads(raw.decode()).get("challenge")
        except urllib.error.HTTPError as e:
            _log_event_result(f"challenge_http_{e.code}"); return None, (-32015, "CallbackEndpointError", {"reason": "challenge_failed"})
        except Exception as e:
            _log_event_result("challenge_exc_" + type(e).__name__); return None, (-32015, "CallbackEndpointError", {"reason": "challenge_failed"})
        if not (200 <= status < 300) or not isinstance(echoed, str) \
                or not hmac.compare_digest(echoed, challenge):
            _log_event_result(f"challenge_mismatch_{status}"); return None, (-32015, "CallbackEndpointError", {"reason": "challenge_failed"})
        verified_at = now
    ttl = params.get("ttlMs")
    try:
        grant_ms = MAX_TTL_MS if not isinstance(ttl, (int, float)) or ttl is None \
            else max(60_000, min(int(ttl), MAX_TTL_MS))
    except (OverflowError, ValueError):
        grant_ms = MAX_TTL_MS
    expires = now + grant_ms // 1000
    record = {"id": sub_id, "name": name, "arguments": arguments, "url": url,
              "secret": secret, "verified_at": verified_at, "expires_at": expires}
    subs = [s for s in subs if s["id"] != sub_id] + [record]
    save_subs(subs)
    refresh = datetime.datetime.fromtimestamp(
        expires, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _log_event_result("ok"); return {"id": sub_id, "refreshBefore": refresh, "cursor": None,
            "truncated": False}, None


def events_unsubscribe(params):
    name = params.get("name")
    arguments = params.get("arguments") or {}
    delivery = params.get("delivery") or {}
    if not isinstance(delivery, dict) or not isinstance(arguments, dict):
        return None, (-32602, "invalid params", None)
    arguments = {"queue": arguments.get("queue", "dots")}
    url = delivery.get("url")
    if name != EVENT_NAME or not isinstance(url, str):
        return None, (-32602, "invalid params", None)
    sub_id = _sub_id(name, arguments, url)
    subs = load_subs()
    kept = [s for s in subs if s["id"] != sub_id]
    if len(kept) != len(subs):
        save_subs(kept)
    return {"id": sub_id, "unsubscribed": len(kept) != len(subs)}, None


def rpc_error(request_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": err}


def handle_request(req):
    if not isinstance(req, dict) or "id" not in req:
        return None
    request_id = req["id"]
    method = req.get("method")
    try:  # method names only, never params/secrets
        with open(os.path.join(BASE, "method-log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()), "method": str(method)[:64]}) + "\n")
    except OSError:
        pass
    if method not in ("server/discover", "initialize", "tools/list", "tools/call",
                      "ping", "events/list", "events/subscribe", "events/unsubscribe"):
        return rpc_error(request_id, -32601, "method not found")
    params = req.get("params", {})
    if not isinstance(params, dict):
        return rpc_error(request_id, -32602, "invalid params")

    if method == "server/discover":
        result = {
            "resultType": "complete",
            "supportedVersions": ["2026-07-28"],
            "capabilities": {"tools": {"listChanged": False}, "events": {}},
            **CACHE_HINTS,
            "instructions": "Read allowed Dots briefs, list outbox tasks, and save drafts to the inbox for review. Subscribe to outbox.task_created to be woken when a task arrives.",
            "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO},
        }
    elif method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in LEGACY_VERSIONS else "2025-11-25",
            "capabilities": {"tools": {}, "events": {}},
            "serverInfo": SERVER_INFO,
        }
    elif method == "tools/list":
        result = {"resultType": "complete", "tools": TOOLS, **CACHE_HINTS}
    elif method == "events/list":
        result = {"resultType": "complete", "events": [EVENT_DEF]}
    elif method in ("events/subscribe", "events/unsubscribe"):
        fn = events_subscribe if method == "events/subscribe" else events_unsubscribe
        result, error = fn(params)
        if error:
            return rpc_error(request_id, error[0], error[1], error[2])
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments", {})
        if not isinstance(name, str) or not isinstance(args, dict):
            return rpc_error(request_id, -32602, "invalid params")
        tool = next((tool for tool in TOOLS if tool["name"] == name), None)
        if tool is not None:
            schema = tool["inputSchema"]
            if (args.keys() - schema["properties"].keys()
                    or set(schema.get("required", ())) - args.keys()
                    or any(not isinstance(value, str) for value in args.values())):
                return rpc_error(request_id, -32602, "invalid params")
        try:
            out = call(name, args)
        except (OSError, UnicodeError):
            out = {"error": "tool file operation failed"}
        result = {
            "resultType": "complete",
            "content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
            "isError": "error" in out,
        }
    else:  # ping
        result = {"resultType": "complete"}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main():
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except ValueError:
            continue
        try:
            response = handle_request(request)
        except Exception:
            response = rpc_error(request.get("id"), -32603, "internal error") if isinstance(request, dict) and "id" in request else None
        if response is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
