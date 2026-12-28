# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Lufox Digital GmbH

"""Tests for matrix-unreacted.py against a fake matrix-e2ee-cli.

Run directly (stdlib only):

    python3 skills/matrix-communication/scripts/test_matrix_unreacted.py

The fake CLI answers "read" and "react --list" from a JSON file, so no store is
read and no server is contacted.
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOOK = "@_webhooks_builds:example.org"
HOUR = 3600

FAKE_CLI = """#!{python}
import json, os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
state = json.load(open(os.environ["FAKE_STATE"]))
if args[0] == "read":
    room = state["rooms"].get(args[-1])
    if room is None:
        sys.exit("error: cannot fetch messages: M_FORBIDDEN")
    limit = int(args[args.index("--limit") + 1])
    print(json.dumps(room[:limit]))
    if len(room) > state.get("cut", 10**9):
        sys.stderr.write("warning: read only 1 of 9 events, and the history may go on\\n")
elif args[0] == "react":
    if args[-1] in state.get("broken", []):
        sys.exit("error: cannot list the reactions")
    keys = state.get("reactions", {{}}).get(args[-1], [])
    print(json.dumps({{"reactions": [{{"key": k, "event_id": "$r"}} for k in keys]}}))
"""


def message(event_id, hours_ago, body="build failed", sender=HOOK, **extra):
    return {
        "event_id": event_id,
        "sender": sender,
        "body": body,
        "msgtype": "m.text",
        "timestamp": int((time.time() - hours_ago * HOUR) * 1000),
        **extra,
    }


class UnreactedTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = self.root / "calls.jsonl"
        self.fake = self.root / "fake-cli"
        self.fake.write_text(FAKE_CLI.format(python=sys.executable))
        self.fake.chmod(0o755)

    def run_script(self, state, *args):
        (self.root / "state.json").write_text(json.dumps(state))
        return subprocess.run(
            [sys.executable, str(HERE / "matrix-unreacted.py"), *args],
            capture_output=True,
            text=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(self.root / "home"),
                "XDG_DATA_HOME": str(self.root / "data"),
                "XDG_CONFIG_HOME": str(self.root / "config"),
                "XDG_RUNTIME_DIR": str(self.root / "run"),
                "MATRIX_E2EE_CLI": str(self.fake),
                "FAKE_LOG": str(self.log),
                "FAKE_STATE": str(self.root / "state.json"),
            },
            timeout=60,
            check=False,
        )

    def report(self, state, *args, code=0):
        result = self.run_script(state, *args, "--json")
        self.assertEqual(result.returncode, code, result.stderr)
        return json.loads(result.stdout)

    def ids(self, report):
        return [m["event_id"] for m in report["unreacted"]]

    def calls(self, command):
        lines = [json.loads(line) for line in self.log.read_text().splitlines()]
        return [args for args in lines if args[0] == command]

    def test_lists_the_webhook_messages_without_an_own_reaction(self):
        state = {
            "rooms": {
                "!a:e": [
                    message("$open", 1),
                    message("$done", 2),
                    message("$person", 3, sender="@bob:example.org"),
                    message("$old", 30),
                ],
                "!b:e": [message("$b", 5), message("$b-old", 48)],
            },
            "reactions": {"$done": ["🤖"]},
        }
        report = self.report(state, "!a:e", "!b:e")
        self.assertEqual(self.ids(report), ["$open", "$b"])
        self.assertEqual(report["checked"], 3)
        self.assertEqual(report["incomplete"], [])
        self.assertEqual(
            {k: report["unreacted"][0][k] for k in ("room", "sender", "text")},
            {"room": "!a:e", "sender": HOOK, "text": "build failed"},
        )

    def test_only_own_reactions_are_asked_for_and_nothing_is_written(self):
        self.report({"rooms": {"!a:e": [message("$x", 1), message("$o", 40)]}}, "!a:e")
        self.assertEqual(
            self.calls("react"), [["react", "--list", "--json", "--", "!a:e", "$x"]]
        )

    def test_days_sets_the_window(self):
        state = {
            "rooms": {"!a:e": [message("$1", 1), message("$2", 30), message("$3", 60)]}
        }
        self.assertEqual(
            self.ids(self.report(state, "!a:e", "--days", "2")), ["$1", "$2"]
        )
        self.assertEqual(self.ids(self.report(state, "!a:e", "--days", "0.5")), ["$1"])

    def test_sender_and_match_narrow_the_messages(self):
        state = {
            "rooms": {
                "!a:e": [
                    message("$ok", 1, body="build passed"),
                    message("$bad", 2),
                    message("$bot", 3, sender="@ci:example.org"),
                    message("$old", 30),
                ]
            }
        }
        self.assertEqual(
            self.ids(self.report(state, "!a:e", "--match", "fail")), ["$bad"]
        )
        self.assertEqual(
            self.ids(self.report(state, "!a:e", "--sender", "^@ci:")), ["$bot"]
        )

    def test_both_documented_webhook_prefixes_count(self):
        senders = ["@webhook_x:e", "@_webhooks_x:e", "@my_webhook:e", "@hookshot:e"]
        room = [message(f"${s}", 1, sender=s) for s in senders]
        report = self.report({"rooms": {"!a:e": [*room, message("$old", 30)]}}, "!a:e")
        self.assertEqual(self.ids(report), ["$@webhook_x:e", "$@_webhooks_x:e"])

    def test_the_shown_text_counts_not_the_raw_body(self):
        raw = message(
            "$raw",
            1,
            body="Received webhook data: {}",
            formatted_body="<b>Backup</b> failed",
        )
        state = {"rooms": {"!a:e": [raw, message("$old", 30)]}}
        report = self.report(state, "!a:e", "--match", "Backup")
        self.assertEqual([m["text"] for m in report["unreacted"]], ["Backup failed"])

    def test_an_undecryptable_message_is_never_filtered_out(self):
        locked = message("$locked", 1, body="", msgtype="m.room.encrypted")
        state = {"rooms": {"!a:e": [locked, message("$old", 30)]}}
        self.assertEqual(
            self.ids(self.report(state, "!a:e", "--match", "fail")), ["$locked"]
        )

    def test_reads_on_until_the_window_is_covered(self):
        room = [message(f"$p{i}", 1, sender="@bob:example.org") for i in range(300)]
        state = {"rooms": {"!a:e": [*room, message("$deep", 2), message("$old", 30)]}}
        self.assertEqual(self.ids(self.report(state, "!a:e")), ["$deep"])
        limits = [args[args.index("--limit") + 1] for args in self.calls("read")]
        self.assertEqual(limits, ["200", "1000"])

    def test_one_wrong_clock_does_not_end_the_read(self):
        room = [message(f"$p{i}", 1, sender="@bob:example.org") for i in range(300)]
        room[50] = message("$forged", 900, sender="@eve:other.example")
        state = {"rooms": {"!a:e": [*room, message("$deep", 2), message("$old", 30)]}}
        self.assertEqual(self.ids(self.report(state, "!a:e")), ["$deep"])

    def test_an_impossible_time_does_not_stop_the_list(self):
        future = message("$future", 1)
        future["timestamp"] = 10**18
        room = [future, message("$x", 1), message("$old", 30)]
        result = self.run_script({"rooms": {"!a:e": room}}, "!a:e")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("(no valid time)\t!a:e\t$future", result.stdout)
        self.assertIn("\t$x\t", result.stdout)

    def test_a_room_younger_than_the_window_is_complete(self):
        report = self.report({"rooms": {"!a:e": [message("$new", 1)]}}, "!a:e")
        self.assertEqual((self.ids(report), report["incomplete"]), (["$new"], []))

    def test_a_read_that_ends_too_early_is_incomplete(self):
        state = {"rooms": {"!a:e": [message("$new", 1)]}, "cut": 0}
        report = self.report(state, "!a:e", code=1)
        self.assertEqual(self.ids(report), ["$new"])
        self.assertIn("did not reach", report["incomplete"][0]["reason"])

    def test_a_cut_read_that_reached_the_window_is_complete(self):
        state = {"rooms": {"!a:e": [message("$new", 1), message("$old", 30)]}, "cut": 0}
        self.assertEqual(self.report(state, "!a:e")["incomplete"], [])

    def test_a_room_that_cannot_be_read_does_not_hide_the_others(self):
        state = {"rooms": {"!a:e": [message("$x", 1), message("$old", 30)]}}
        report = self.report(state, "!gone:e", "!a:e", code=1)
        self.assertEqual(self.ids(report), ["$x"])
        self.assertEqual([i["room"] for i in report["incomplete"]], ["!gone:e"])
        self.assertIn("M_FORBIDDEN", report["incomplete"][0]["reason"])

    def test_an_unreadable_reaction_list_is_not_a_missing_reaction(self):
        state = {
            "rooms": {"!a:e": [message("$x", 1), message("$old", 30)]},
            "broken": ["$x"],
        }
        report = self.report(state, "!a:e", code=1)
        self.assertEqual(self.ids(report), [])
        self.assertIn("$x", report["incomplete"][0]["reason"])

    def test_text_output_names_each_message_and_the_counts(self):
        body = "build\n failed \x1b[31mnow"
        state = {
            "rooms": {
                "!a:e": [
                    message("$x", 1, body=body),
                    message("$y", 2),
                    message("$old", 30),
                ]
            },
            "reactions": {"$y": ["✅"]},
        }
        result = self.run_script(state, "!a:e")
        self.assertEqual(result.returncode, 0, result.stderr)
        line, summary = result.stdout.splitlines()
        self.assertIn(f"\t!a:e\t$x\t{HOOK}\tbuild failed [31mnow", line)
        self.assertEqual(
            summary, "2 messages checked, 1 without a reaction of this account"
        )

    def test_text_output_names_what_could_not_be_read(self):
        result = self.run_script({"rooms": {}}, "!gone:e")
        self.assertEqual(result.returncode, 1)
        self.assertIn("incomplete: !gone:e: ", result.stderr)

    def test_a_bad_pattern_or_window_is_refused(self):
        for args in (["--match", "("], ["--days", "0"], ["--days", "x"]):
            with self.subTest(args=args):
                result = self.run_script({"rooms": {}}, "!a:e", *args)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
