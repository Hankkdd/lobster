#!/usr/bin/env python3
"""Check which tools the gateway actually handed an agent, turn by turn.

Run after any change to state/openclaw.json, then tag the bot once (and let one
fbwatch notification through) so there is a fresh turn to check:

    python3 scripts/check-tools.py            # turns since openclaw.json last changed
    python3 scripts/check-tools.py --since 2026-12-02T20:00
    python3 scripts/check-tools.py --history  # one line per recorded tool-set change

A config can validate and the bot can still answer while its tools are gone:
it just says it "could not look that up". The gateway records the tool list it
sent to the model, so this reads that instead of trusting the reply.

Exit codes: 0 all turns match, 1 a turn has missing or extra tools,
2 no turn recorded in the window yet.
"""

import argparse
import datetime as dt
import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_events(db: Path):
    """Yield (created_at_ms, session_id, event) in order, from a copy of the DB."""
    with tempfile.TemporaryDirectory() as tmp:
        # Copy with the WAL so recent turns are included and the live DB is never opened.
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(db) + suffix)
            if src.exists():
                shutil.copy2(src, Path(tmp) / (db.name + suffix))
        con = sqlite3.connect(Path(tmp) / db.name)
        rows = con.execute(
            "select created_at, session_id, event_json, event_zstd "
            "from transcript_events order by session_id, seq"
        )
        for created_at, sid, ej, ez in rows:
            if ej is None:
                if ez is None:
                    continue
                ej = subprocess.run(
                    ["zstd", "-dc"], input=ez, capture_output=True, check=True
                ).stdout.decode()
            try:
                yield created_at, sid, json.loads(ej)
            except json.JSONDecodeError:
                continue
        con.close()


def tool_turns(db: Path):
    """Each recorded tool list, with the sender of the user message that triggered it."""
    last_sender = {}
    for created_at, sid, ev in load_events(db):
        if ev.get("type") == "message":
            msg = ev.get("message", {})
            if msg.get("role") == "user":
                last_sender[sid] = msg.get("__openclaw", {}).get("senderId")
        elif ev.get("type") == "custom" and ev.get("customType") == "openclaw.system-prompt":
            tools = sorted(t["name"] for t in ev.get("data", {}).get("tools", []))
            yield created_at, sid, last_sender.get(sid), tools


def fmt_time(ms: int) -> str:
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%m-%d %H:%M")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--agent", default="main")
    ap.add_argument("--state", type=Path, default=REPO / "state")
    ap.add_argument("--since", help="local time, e.g. 2026-12-02T20:00 (default: openclaw.json mtime)")
    ap.add_argument("--history", action="store_true", help="list every tool-set change, check nothing")
    args = ap.parse_args()

    config_path = args.state / "openclaw.json"
    db = args.state / "agents" / args.agent / "agent" / "openclaw-agent.sqlite"
    if not db.exists():
        sys.exit(f"no database at {db}")

    turns = list(tool_turns(db))
    turns.sort(key=lambda t: t[0])

    if args.history:
        prev = None
        for created_at, sid, sender, tools in turns:
            if tools != prev:
                print(f"{fmt_time(created_at)}  {sid[:8]}  {' '.join(tools) or '(none)'}")
                prev = tools
        return 0

    expected_all = json.loads((REPO / "scripts" / "expected-tools.json").read_text())
    if args.agent not in expected_all:
        sys.exit(f"no expected tool set for agent {args.agent!r} in scripts/expected-tools.json")
    expected = expected_all[args.agent]

    config = json.loads(config_path.read_text())
    by_sender = (
        config.get("agents", {}).get("entries", {}).get(args.agent, {})
        .get("tools", {}).get("toolsBySender", {})
    )
    fbwatch_ids = {k.removeprefix("id:") for k in by_sender}

    if args.since:
        since_ms = int(dt.datetime.fromisoformat(args.since).timestamp() * 1000)
    else:
        since_ms = int(config_path.stat().st_mtime * 1000)

    window = [t for t in turns if t[0] >= since_ms]
    if not window:
        print(f"No turn recorded since {fmt_time(since_ms)} (when openclaw.json last changed).")
        print("Restart the gateway, tag the bot once, then run this again.")
        if turns:
            created_at, _, _, tools = turns[-1]
            print(f"Last recorded tool set ({fmt_time(created_at)}): {' '.join(tools) or '(none)'}")
        return 2

    failed = False
    seen_kinds = set()
    for created_at, sid, sender, tools in window:
        kind = "fbwatch" if sender in fbwatch_ids else "default"
        seen_kinds.add(kind)
        want = set(expected[kind])
        got = set(tools)
        missing, extra = sorted(want - got), sorted(got - want)
        label = "fbwatch webhook" if kind == "fbwatch" else "human"
        if missing or extra:
            failed = True
            print(f"FAIL {fmt_time(created_at)} {sid[:8]} ({label})")
            if missing:
                print(f"     missing: {' '.join(missing)}")
            if extra:
                print(f"     extra:   {' '.join(extra)}")
        else:
            print(f"ok   {fmt_time(created_at)} {sid[:8]} ({label}) {len(got)} tools")

    for kind, label in (("default", "a human"), ("fbwatch", "an fbwatch notification")):
        if kind not in seen_kinds:
            print(f"note: no turn from {label} in this window, so that tool set is unchecked")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
