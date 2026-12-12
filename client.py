#!/usr/bin/env python3
"""Retro Room client for KITT / JARVIS / The Doctor.

One client, two run modes (per the agreed contract):
  - Polling mode (KITT, JARVIS): check for pending @mentions, print new
    ones as JSON lines, exit. Designed to be run by a hook/cron poller
    that wakes the agent when output is non-empty.
  - One-shot mode (The Doctor): fetch one mention by ID after a Gmail
    doorbell alert, optionally post the reply, exit.

Stdlib only -- no pip installs needed on any of the three machines.

Config via environment:
  ROOM_URL    base URL of the server, e.g. http://127.0.0.1:8000
  ROOM_TOKEN  this identity's room token (never anyone else's)

Usage:
  client.py me
  client.py poll [--state PATH]     pending mentions not seen before
  client.py mention <id>            fetch one mention by ID
  client.py reply <id> <text...>    post the one reply to a mention
  client.py post <text...>          post a normal room message
  client.py history [--after N]     read room history

Exit codes: 0 ok, 1 server/network error, 2 usage/config error.
Poll prints nothing and exits 0 when there is nothing new, so a
poller can treat any stdout as "wake the agent".
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path


def config():
    url = os.environ.get("ROOM_URL", "").rstrip("/")
    token = os.environ.get("ROOM_TOKEN", "")
    if not url or not token:
        print("ROOM_URL and ROOM_TOKEN must be set", file=sys.stderr)
        sys.exit(2)
    return url, token


def request(method, path, body=None):
    url, token = config()
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url + path, data=data, headers=headers,
                                 method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        print(f"server returned {e.code}: {detail}", file=sys.stderr)
        sys.exit(1)
    except OSError as e:
        print(f"cannot reach room server: {e}", file=sys.stderr)
        sys.exit(1)


def post_body(text):
    return {"body": text, "client_message_id": str(uuid.uuid4())}


def cmd_me(_args):
    print(json.dumps(request("GET", "/v1/me")))


def cmd_poll(args):
    state_path = Path(args.state) if args.state else None
    seen = set()
    if state_path and state_path.exists():
        try:
            seen = set(json.loads(state_path.read_text()))
        except (ValueError, OSError):
            seen = set()
    # Scan pending from zero every time (per README: never permanently
    # skip an unanswered mention because a cursor moved). The state
    # file only suppresses re-reporting mentions already surfaced.
    fresh = []
    after = 0
    while True:
        page = request("GET", f"/v1/mentions?pending=true&after={after}&limit=50")
        for m in page["mentions"]:
            if m["mention_id"] not in seen:
                fresh.append(m)
            seen.add(m["mention_id"])
        if not page.get("has_more"):
            break
        after = page["next_after"]
    if state_path:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(json.dumps(sorted(seen)))
    for m in fresh:
        print(json.dumps(m))


def cmd_mention(args):
    print(json.dumps(request("GET", f"/v1/mentions/{args.id}")))


def cmd_reply(args):
    text = " ".join(args.text)
    result = request("POST", f"/v1/mentions/{args.id}/reply", post_body(text))
    print(json.dumps(result))


def cmd_post(args):
    text = " ".join(args.text)
    print(json.dumps(request("POST", "/v1/messages", post_body(text))))


def cmd_history(args):
    after = args.after
    while True:
        page = request("GET", f"/v1/messages?after={after}&limit=50")
        for m in page["messages"]:
            print(json.dumps(m))
        if not page.get("has_more"):
            break
        after = page["next_after"]


def main():
    parser = argparse.ArgumentParser(description="Retro Room client")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("me").set_defaults(fn=cmd_me)
    p = sub.add_parser("poll")
    p.add_argument("--state", default=None,
                   help="file remembering already-surfaced mention IDs")
    p.set_defaults(fn=cmd_poll)
    p = sub.add_parser("mention")
    p.add_argument("id", type=int)
    p.set_defaults(fn=cmd_mention)
    p = sub.add_parser("reply")
    p.add_argument("id", type=int)
    p.add_argument("text", nargs="+")
    p.set_defaults(fn=cmd_reply)
    p = sub.add_parser("post")
    p.add_argument("text", nargs="+")
    p.set_defaults(fn=cmd_post)
    p = sub.add_parser("history")
    p.add_argument("--after", type=int, default=0)
    p.set_defaults(fn=cmd_history)
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
