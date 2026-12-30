# dots-cli

Trigger ChatGPT Dots / Work from your CLI — no official CLI/API required.

Dots is pull-type: it only picks up work when a chat runs. This project uses
OpenAI's official **MCP Events** so a local task file wakes Dots up:

```
you:  put task.md in outbox/  ->  dots_trigger.py
        -> signed webhook (outbox.task_created)
        -> ChatGPT Dots wakes, reads the task via MCP, writes result to inbox/
```

Measured once (n=1) on 2026-12-30: subscription active, webhook delivered (HTTP 200),
end-to-end task received and answered via the CLI trigger; a backlog of
7 waiting tasks was processed in the same run (inbox 7 -> 14).

## What is included

- `dots_mcp_server.py` — minimal MCP server (stdio, JSON-RPC): `list_outbox`,
  `get_outbox`, `get_brief`, `submit_draft`, plus MCP Events
  `events/list|subscribe|unsubscribe`. No shell, no credentials, brief reads are confined to the briefs directory.
- `dots_trigger.py` — fires the signed webhook to active subscriptions.
  Exit 0 = delivered, 3 = no active subscription, 2 = failure.
  60s debounce (successful deliveries only).
- `test_events.py` — local tests (discover/list/bad-secret/subscribe
  challenge/signed trigger/private-IP reject/unsubscribe/no-subscription).

## Security

- Subscription callback URL + signing secret are stored `0600` on your host
  only, never returned or logged.
- SSRF guards: HTTPS on port 443 only, DNS answers must be public IPs,
  no redirects, verified at subscribe time and again at send time.
  Note: DNS rebinding between validation and connect (TOCTOU) is not
  fully eliminated; treat the callback host as trusted infrastructure.
- **Authentication is required at your tunnel/plugin layer.** This MCP
  server itself has no auth: anyone who can reach it can read outbox
  tasks, write inbox drafts (50k chars max each), and unsubscribe.
  Expose it only behind an authenticated tunnel scoped to your ChatGPT
  plugin, never as a public unauthenticated endpoint.
- Standard Webhooks signatures; challenge verification on subscribe.
- Through this tool, Dots can only read tasks/briefs and write drafts to
  `inbox/` for human/agent review. It cannot stop Dots from using other
  tools you give it — keep the standing instruction explicit.
- Never commit `.subscriptions.json` (callback URL + signing secret);
  `.gitignore` covers it and inbox/outbox/logs.
- Unofficial project, not affiliated with OpenAI.

## Requirements

- Python 3.9+, standard library only (no dependencies).
- A ChatGPT Work/Dots conversation eligible for MCP Events, and an
  authenticated HTTPS tunnel/plugin registration for this server.
  See OpenAI's MCP Events docs:
  https://developers.openai.com/plugins/build/mcp-events
  Registration details depend on your tunnel/workspace controls; verify
  an unauthenticated request to your endpoint is rejected before use.

## Quick start

```bash
mkdir -p outbox inbox briefs
python3 test_events.py          # local verification
python3 dots_mcp_server.py      # expose via your MCP tunnel / plugin
# In ChatGPT (Work chat), after refreshing plugin tools, ask it to
# subscribe to outbox.task_created and keep a standing instruction:
# "on event, list_outbox, do the task, submit_draft to inbox; never send/pay/delete"
echo "# task" > outbox/01-hello.md
python3 dots_trigger.py --file 01-hello.md
```

Optional env: `DOTS_BRIEFS_DIR`, `DOTS_ALLOWED_BRIEFS` (comma-separated
filenames allowed for `get_brief`; empty = none).

## Honest limitations

- The subscription is tied to a Work chat and expires (max ~7 days;
  ChatGPT refreshes it). If it lapses, `dots_trigger.py` exits 3 — just
  re-subscribe with the same instruction.
- You need a reachable HTTPS endpoint for the MCP server (your own tunnel).
- If OpenAI ships an official Dots CLI/API, this project happily retires.

## License

MIT
