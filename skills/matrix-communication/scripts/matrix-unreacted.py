#!/usr/bin/env -S uv run --script
# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Lufox Digital GmbH
# /// script
# requires-python = ">=3.11"
# dependencies = []
#
# [tool.ty.environment]
# root = ["."]
# ///
"""List webhook messages that carry no reaction of this account. Changes nothing.

Usage:
    matrix-unreacted.py ROOM [ROOM ...] [--days N] [--match REGEX] [--sender REGEX] [--json]

Reads each ROOM back over the last N days (default 1) and asks for this
account's own reactions on every message of a webhook sender. A webhook sender
is a user ID that starts with "@webhook" or "@_webhook", the two prefixes that
matrix-hookshot shows for userIdPrefix. A bridge without that setting posts as
its bot: pass the bot with --sender. --match keeps the messages whose text fits,
for example the failures. A message that this device cannot decrypt is always
kept, because its text is unknown.

Prints "TIME<TAB>ROOM<TAB>EVENT_ID<TAB>SENDER<TAB>TEXT" per message without a reaction and
a line with the counts. With --json: {"checked": N, "unreacted": [...],
"incomplete": [{"room": ..., "reason": ...}]}.

Exit status: 0 when everything in the window was checked, also when messages
are listed; 1 when a room, a part of the window or a reaction list could not
be read (named on stderr and in "incomplete"); 2 for a wrong argument.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _lib import cli, cutover, room_lookup
from _lib.rooms import normalize_room_input
from _lib.utils import clean_message
from _lib.wrapper import take_over, visible_text

WEBHOOK_SENDER = "^@_?webhook"
# Events per read. A read has no "since", so it grows until the window is covered.
READ_LIMITS = (200, 1000, 5000)
# matrix-e2ee-cli prints this on stderr, with exit status 0, for a partial read.
PARTIAL_READ = "warning: read only "
TEXT_WIDTH = 120


class Unreadable(Exception):
    """A CLI call failed or printed something else than the expected JSON."""


def pattern(value: str) -> re.Pattern:
    try:
        return re.compile(value)
    except re.error as exc:
        raise argparse.ArgumentTypeError(f"no valid pattern: {exc}") from exc


def positive(value: str) -> float:
    number = float(value)
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("must be above 0")
    return number


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="List webhook messages without a reaction of this account"
    )
    parser.add_argument(
        "rooms", nargs="+", metavar="ROOM", help="Room ID, alias or name"
    )
    parser.add_argument(
        "--days", type=positive, default=1.0, help="Window in days (default: 1)"
    )
    parser.add_argument(
        "--match", type=pattern, metavar="REGEX", help="Only messages whose text fits"
    )
    parser.add_argument(
        "--sender",
        type=pattern,
        default=WEBHOOK_SENDER,
        metavar="REGEX",
        help=f"User IDs that count as webhook senders (default: {WEBHOOK_SENDER})",
    )
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    return parser


def ask(binary, env, args: list, kind: type):
    """The JSON of one CLI call, which must be a KIND, and its stderr."""
    result = cli.run_captured(binary, args, env=env)
    if result.returncode in room_lookup.INTERRUPTED:
        raise room_lookup.Interrupted
    if result.returncode != 0:
        detail = " ".join(result.stderr.split())
        raise Unreadable(detail or f"exit code {result.returncode}")
    try:
        data = json.loads(result.stdout)
    except ValueError as exc:
        raise Unreadable(f"{args[0]} printed no JSON") from exc
    if not isinstance(data, kind):
        raise Unreadable(f"{args[0]} printed no {kind.__name__}")
    return data, result.stderr


def read_window(binary, env, room: str, since: float) -> tuple[list, bool]:
    """The messages of ROOM since SINCE (milliseconds), and whether the read
    reached that time or the start of the room.

    More events without more messages, and without the CLI's warning, mean that
    the room has no older message.
    """
    messages: list = []
    recent: list = []
    for limit in READ_LIMITS:
        seen = len(messages)
        args = ["read", "--limit", str(limit), "--json", "--", room]
        messages, stderr = ask(binary, env, args, list)
        recent = [m for m in messages if m["timestamp"] >= since]
        # The read is newest first, so its last message is the oldest in the room's
        # order. The sender's server sets the time: one wrong clock further up
        # must not end the read.
        if messages and messages[-1]["timestamp"] < since:
            return recent, True
        if limit != READ_LIMITS[0] and len(messages) == seen:
            return recent, PARTIAL_READ not in stderr
    return recent, False


def shown_text(message: dict) -> str:
    """What a client shows of MESSAGE, on one line and without control characters."""
    text = (
        visible_text(message.get("formatted_body") or "") or message.get("body") or ""
    )
    return "".join(c for c in " ".join(text.split()) if c.isprintable())


def wanted(message: dict, sender: re.Pattern, match: re.Pattern | None) -> bool:
    if not sender.search(message["sender"]):
        return False
    if match is None or message.get("msgtype") == "m.room.encrypted":
        return True
    return bool(match.search(shown_text(message)))


def check_room(binary, env, name: str, args, since: float, report: dict) -> None:
    """Add the findings for one room to REPORT."""

    def incomplete(reason: str) -> None:
        report["incomplete"].append({"room": name, "reason": reason})

    try:
        room = room_lookup.resolve(normalize_room_input(clean_message(name)), env)
        messages, covered = read_window(binary, env, room, since)
    except (Unreadable, room_lookup.RoomLookupError) as exc:
        incomplete(str(exc))
        return
    if not covered:
        incomplete("the read did not reach the start of the window")
    for message in messages:
        if not wanted(message, args.sender, args.match):
            continue
        event_id = message["event_id"]
        call = ["react", "--list", "--json", "--", room, event_id]
        try:
            own = ask(binary, env, call, dict)[0]["reactions"]
        except (Unreadable, KeyError) as exc:
            incomplete(f"reactions on {event_id}: {exc}")
            continue
        report["checked"] += 1
        if not own:
            report["unreacted"].append(
                {
                    "room": name,
                    "room_id": room,
                    "event_id": event_id,
                    "sender": message["sender"],
                    "timestamp": message["timestamp"],
                    "text": shown_text(message),
                }
            )


def local_time(timestamp: float) -> str:
    """TIMESTAMP (milliseconds) as local time. The sender's server sets it, so it
    can lie outside of what a date can hold."""
    try:
        return datetime.fromtimestamp(timestamp / 1000).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "(no valid time)"


def show(report: dict) -> None:
    for m in report["unreacted"]:
        text = m["text"][:TEXT_WIDTH] or "(cannot be decrypted, or has no text)"
        when = local_time(m["timestamp"])
        print(when, m["room"], m["event_id"], m["sender"], text, sep="\t")
    print(
        f"{report['checked']} messages checked, "
        f"{len(report['unreacted'])} without a reaction of this account"
    )


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    env = dict(os.environ)
    since = (time.time() - args.days * 86400) * 1000
    report: dict = {"checked": 0, "unreacted": [], "incomplete": []}
    try:
        binary = cli.ensure_binary(env=env, log=cli.stderr_log)
        cutover.settle(env)
        take_over(binary, env)
        for name in args.rooms:
            check_room(binary, env, name, args, since, report)
    except room_lookup.Interrupted:
        return 130
    except (cli.CliError, cutover.CutoverError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        show(report)
    for item in report["incomplete"]:
        print(f"incomplete: {item['room']}: {item['reason']}", file=sys.stderr)
    return 1 if report["incomplete"] else 0


if __name__ == "__main__":
    sys.exit(main())
