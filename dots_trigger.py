#!/usr/bin/env python3
"""Fire outbox.task_created to subscribed ChatGPT/dot chats (MCP Events webhook).

Run on the host where subscriptions live:  dots_trigger.py [--file NAME] [--force]
Exit: 0 delivered to >=1 subscription / 3 no active subscription (not an error:
one-time subscribe instruction still pending) / 2 delivery failed for all.
Secrets and callback URLs are never printed or logged (host only).
"""
import argparse
import datetime
import json
import os
import secrets
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dots_mcp_server as srv  # noqa: E402

LOG = os.path.join(srv.BASE, "trigger-log.jsonl")
STAMP = os.path.join(srv.BASE, ".trigger-last")


def log(record):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="")
    ap.add_argument("--force", action="store_true",
                    help="ignore 60s debounce (CLI explicit trigger)")
    a = ap.parse_args()
    now = int(time.time())
    if not a.force:
        try:
            if now - int(open(STAMP).read().strip()) < 60:
                print("debounced (<60s since last trigger)")
                return 0
        except (OSError, ValueError):
            pass
    outbox = os.path.join(srv.BASE, "outbox")
    files = sorted(os.listdir(outbox)) if os.path.isdir(outbox) else []
    task_file = a.file or (files[-1] if files else "")
    subs = [s for s in srv.load_subs() if s.get("expires_at", 0) > now]
    if not subs:
        print("no active subscription (subscribe instruction not yet received by dot)")
        log({"ts": now, "result": "no_subscription", "task_file": task_file,
             "outbox_count": len(files)})
        return 3
    delivered = 0
    for s in subs:
        event_id = "evt_" + secrets.token_hex(12)
        body = {
            "eventId": event_id,
            "name": srv.EVENT_NAME,
            "timestamp": datetime.datetime.fromtimestamp(
                now, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "data": {"task_file": task_file, "outbox_count": len(files)},
            "cursor": None,
        }
        host = urllib.parse.urlsplit(s["url"]).hostname
        try:
            status, _ = srv.post_signed(s["url"], s["secret"], s["id"],
                                        event_id, body)
            ok = 200 <= status < 300
        except Exception as exc:  # noqa: BLE001 - record class only, no url/secret
            status, ok = type(exc).__name__, False
        log({"ts": now, "result": "delivered" if ok else "failed",
             "status": status, "host": host, "task_file": task_file,
             "outbox_count": len(files), "event_id": event_id})
        print(f"{'delivered' if ok else 'FAILED'} host={host} status={status} "
              f"task_file={task_file} outbox={len(files)}")
        delivered += ok
    if delivered:
        with open(STAMP, "w") as f:
            f.write(str(now))
    return 0 if delivered else 2


if __name__ == "__main__":
    sys.exit(main())
