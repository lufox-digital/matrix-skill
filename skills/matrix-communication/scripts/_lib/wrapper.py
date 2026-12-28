# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: Lufox Digital GmbH

"""Shared part of the E2EE wrapper scripts.

Stdlib only. Each ``matrix-*-e2ee.py`` style script parses the flags it always
had, translates them into a matrix-e2ee-cli command line and hands over here:
find or download the binary, take over a pending matrix-nio device first, then
run the binary with this process's stdin, stdout and stderr, so prompts and the
verification emoji reach the terminal. Secrets travel in the environment of the
child, never on its command line.
"""

import json
import os
import re
import shlex
import sys
from html.parser import HTMLParser

from _lib import cli, cutover, room_lookup
from _lib.config import get_config_path

# Commands, and flags before "--", that must not trigger the takeover of the
# nio device. Only the command (the first argument) and the flags count: a
# message or room called "logout" must not skip it.
NO_TAKEOVER_COMMANDS = {
    "migrate-nio",
    "logout",
    "help",
    "--help",
    "-h",
    "--version",
    "-V",
}
HELP_FLAGS = {"--help", "-h", "--version", "-V"}
# Commands that never open the store: watch reads the daemon's logs, and a
# daemon control request only talks to the socket.
NO_STORE = {"watch"}
NO_STORE_DAEMON_FLAGS = {"--status", "--stop"}


class Unsupported(Exception):
    """An old flag the CLI has no equivalent for; the wrapper refuses it."""


def needs_takeover(args) -> bool:
    if not args or args[0] in NO_TAKEOVER_COMMANDS or args[0] in NO_STORE:
        return False
    if args[0] == "watch-daemon" and NO_STORE_DAEMON_FLAGS & set(args[1:]):
        return False
    flags = args[: args.index("--")] if "--" in args else args
    if args[0] == "send" and "--" in args:
        # send's ROOM operand stands right before "--": a room named "--help"
        # is no help request, and room_chooser replaces it with the room ID.
        flags = flags[:-1]
    return not any(arg in HELP_FLAGS for arg in flags)


def parse_intermixed(parser, argv=None):
    """``parser.parse_intermixed_args``, with what follows "--" kept positional.

    Python 3.11's two-pass parse drops "--" in its first pass and then reads
    an operand after it, such as the room "-ops", as an option. The operands
    after the first "--" are parsed as stand-ins that cannot look like
    options and put back afterwards, so options stay intermixed before it.
    A stand-in that an option took as its value is refused: after "--" there
    are operands only.
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" not in argv:
        return parser.parse_intermixed_args(argv)
    cut = argv.index("--")
    operands = argv[cut + 1 :]
    stand_ins = {f"\x00operand{i}": value for i, value in enumerate(operands)}
    args = parser.parse_intermixed_args(argv[:cut] + list(stand_ins))
    positionals = {a.dest for a in parser._actions if not a.option_strings}
    for name, value in vars(args).items():
        values = value if isinstance(value, list) else [value]
        if not any(isinstance(v, str) and v in stand_ins for v in values):
            continue
        if name not in positionals:
            # An option before "--" without its value took an operand after
            # it ("--to -- @alice:e hello"); that operand is no option value.
            option = next(a for a in parser._actions if a.dest == name)
            parser.error(f"argument {option.option_strings[-1]}: expected one argument")
        restored = [stand_ins.get(v, v) for v in values]
        setattr(args, name, restored if isinstance(value, list) else restored[0])
    return args


def is_explicit_migration(args) -> bool:
    """``migrate-nio`` itself, not its help."""
    if not args or args[0] != "migrate-nio":
        return False
    flags = args[: args.index("--")] if "--" in args else args
    return not any(arg in HELP_FLAGS for arg in flags)


def json_error(stderr: str) -> dict:
    """The old scripts' --json error object from the CLI's stderr.

    The CLI ends a failure with one "error: ..." line. matrix-react.py reads
    its other lines itself (see its failure_json), because only it knows the
    reaction keys and can tell where one ends.
    """
    payload = {"error": ""}
    for line in stderr.splitlines():
        if line.startswith("error: "):
            payload["error"] = line.removeprefix("error: ")
    if not payload["error"]:
        payload["error"] = (
            stderr.strip().splitlines()[-1] if stderr.strip() else "failed"
        )
    return payload


def take_over(binary, env) -> None:
    """Take a pending matrix-nio device over before a command opens the store."""
    try:
        cutover.migrate_if_pending(binary, env=env)
    except OSError as exc:
        # A lock file, the backup or the marker could not be used:
        # the command stays blocked, with a message instead of a trace.
        raise cutover.CutoverError(
            f"the takeover of the matrix-nio device failed: {exc}"
        ) from exc


def run_and_print(binary, args, env, json_errors, on_stdout) -> int:
    """Run BINARY and print its output here; JSON_ERRORS, ON_STDOUT as in run_cli."""
    run = cli.run_captured if json_errors else cli.run_stdout
    result = run(binary, args, env=env)
    stdout = result.stdout
    if on_stdout is not None and result.returncode == 0:
        stdout = on_stdout(stdout)
    sys.stdout.write(stdout)
    sys.stderr.write(result.stderr or "")
    if json_errors and result.returncode != 0 and not result.stdout.strip():
        build = json_errors if callable(json_errors) else json_error
        print(json.dumps(build(result.stderr)))
    return result.returncode


def run_cli(
    args, extra_env=None, env=None, choose=None, json_errors=False, on_stdout=None
) -> int:
    """Run matrix-e2ee-cli ARGS; its exit code (1 when it could not start).

    CHOOSE, when given, gets ARGS and the environment after the takeover and
    returns the arguments to run instead: what to run can depend on state the
    takeover creates (a session). With JSON_ERRORS, a failure that printed
    nothing on stdout prints the old scripts' {"error": ...} object there;
    JSON_ERRORS may be a function that builds that object from the stderr.
    ON_STDOUT gets the stdout of a command that succeeded and returns the text
    to print in its place.
    """
    env = dict(os.environ if env is None else env)
    try:
        binary = cli.ensure_binary(env=env, log=cli.stderr_log)
        if is_explicit_migration(args):
            return cutover.explicit_migrate(binary, list(args), env=env)
        cutover.settle(env)
        if needs_takeover(args):
            take_over(binary, env)
        if choose is not None:
            args = choose(list(args), env)
        child_env = {**env, **extra_env} if extra_env else env
        if not json_errors and on_stdout is None:
            return cli.run(binary, list(args), env=child_env)
        return run_and_print(binary, list(args), child_env, json_errors, on_stdout)
    except Unsupported as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except room_lookup.Interrupted:
        return 130  # as cli.run on Ctrl-C: no message
    except (cli.CliError, cutover.CutoverError, room_lookup.RoomLookupError) as exc:
        if json_errors:
            print(json.dumps({"error": str(exc)}))
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def exit_with(args, extra_env=None, choose=None, json_errors=False) -> None:
    sys.stdout.flush()
    sys.exit(run_cli(args, extra_env, choose=choose, json_errors=json_errors))


def room_chooser(room: str, write=False, found=None):
    """A CHOOSE for run_cli that puts the room the old scripts chose in place.

    ROOM stands right after "--", except for send, whose optional ROOM stands
    right before it. The dict FOUND, when given, gets the room as
    room_lookup.find returns it.
    """

    def choose(args, env):
        match = room_lookup.find(room, env, write=write)
        if found is not None:
            found.update(match)
        resolved = match["room_id"]
        separator = args.index("--")
        index = separator - 1 if args[0] == "send" else separator + 1
        if args[0] == "send" and resolved.startswith("-"):
            # Before "--" it would be read as a flag; resolve() returns room
            # IDs and full aliases, so this only guards against a change.
            raise Unsupported(f"room {resolved!r} starts with '-'; that is no room")
        args[index] = resolved
        return args

    return choose


class VisibleText(HTMLParser):
    """The text of an HTML body without tags, attributes and comments."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data):
        self.parts.append(data)


def visible_text(markup: str) -> str:
    parser = VisibleText()
    parser.feed(markup)
    parser.close()
    return " ".join(parser.parts)


def check_no_prefix(message: str, html_file=None) -> None:
    """Refuse --no-prefix for a text that would go out without bot_prefix.

    bot_prefix tells the readers that a bot wrote the message. Two texts need
    the flag: a bot command ("!hookshot ..."), which works only at the start of
    the message, and a text that already begins or ends with the prefix.
    html_file is what readers see instead of the message.
    """
    try:
        config = json.loads(get_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    prefix = config.get("bot_prefix") if isinstance(config, dict) else None
    marker = prefix.strip() if isinstance(prefix, str) else ""
    if not marker or re.match(r"\s*![A-Za-z][\w-]*(\s|$)", message):
        return
    texts = [message]
    m = re.escape(marker)
    if html_file is not None:
        if os.path.exists(html_file) and not os.path.isfile(html_file):
            # Reading a pipe here would leave nothing for matrix-e2ee-cli.
            raise Unsupported(
                "--no-prefix needs a regular file for --formatted-body-file"
            )
        try:
            with open(html_file, encoding="utf-8") as handle:
                texts.append(visible_text(handle.read()))
        except (OSError, ValueError):
            pass  # matrix-e2ee-cli reads the file next and names the problem
    if any(not re.search(rf"\A{m}|{m}\Z", text.strip()) for text in texts):
        raise Unsupported(
            f"--no-prefix would send this text without the bot prefix {marker}. "
            "Send it without --no-prefix; only a bot command (!...) or a text "
            "that begins or ends with the prefix goes with it"
        )


def answer_hint(room: str, alias=None) -> str:
    """How to see the answer to a message that went to a person.

    ROOM is a room ID or a full alias, ALIAS the alias of that room when it is
    known. Only a room in "watch_rooms" can be followed; matrix-read-e2ee.py
    reads every room. The watch daemon takes an entry of "watch_rooms" as a
    room ID or a full alias, so a room name there matches no room here either.
    """
    scripts = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def command(script, *args):
        return shlex.join([sys.executable, os.path.join(scripts, script), *args])

    try:
        config = json.loads(get_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    watched = config.get("watch_rooms") if isinstance(config, dict) else None
    for name in (room, alias):
        if name and isinstance(watched, list) and name in watched:
            # ROOM, not the entry: the daemon keeps one alias for each room.
            return f"next: follow the room for the answer: {command('matrix-watch.py', '--', room)}"
    return (
        "next: read the answer later: "
        f"{command('matrix-read-e2ee.py', '--limit', '5', '--', room)} "
        '(matrix-watch.py needs the room ID or full alias in "watch_rooms")'
    )


def refuse(message: str, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps({"error": message}))
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(2)


def secret_env(value, variable: str, allowed: bool, flag: str) -> dict:
    """A secret given on the wrapper's command line, for the child's environment.

    Refused without FLAG, as before: other local users can read argv in the
    process list. Passed on as VARIABLE, never as an argument.
    """
    if not value:
        return {}
    if not allowed:
        raise Unsupported(
            f"a secret on the command line is refused unless {flag} is given; "
            f"use the prompt or {variable} instead"
        )
    return {variable: value}
