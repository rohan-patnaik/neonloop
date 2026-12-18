"""Command-line entry point, help registry, and dispatcher for `agy-at-home`."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import difflib
import hashlib
import os
import signal
import stat
import sys
import uuid
from pathlib import Path
from typing import Callable

from agy_at_home import VERSION, acp, commands, config, doctor, runner, setup, uninstall

CLI_DOCS = "https://github.com/Wizhill05/agy-at-home/blob/main/docs/cli.md"

GROUPS: tuple[str, ...] = (
    "Get started",
    "Use",
    "Change settings",
    "Server & tunnel",
    "Maintenance",
)


@dataclasses.dataclass(frozen=True)
class CommandSpec:
    group: str
    summary: str
    help_text: str | Callable[[], str]
    handler: Callable[[list[str]], int]


def _self_path() -> str:
    return os.path.realpath(sys.argv[0])


def _format_tool_start(rec: dict) -> str:
    tool, a = rec.get("tool", "?"), rec.get("args") or {}
    if tool == "read_file":
        return f"  read  {a.get('path', '')}"
    if tool == "list_files":
        return f"  list  {a.get('path', '.')}"
    if tool == "search":
        return f"  search  {a.get('pattern', '')!r} in {a.get('path', '.')}"
    if tool == "write_file":
        return f"  write  {a.get('path', '')}"
    if tool == "edit_file":
        return f"  edit  {a.get('path', '')}"
    if tool == "run_command":
        return f"  $ {a.get('command', '')[:120]}"
    if tool == "start_background":
        return f"  start  {a.get('name', '')}: {a.get('command', '')[:100]}"
    if tool == "stop_background":
        return f"  stop  {a.get('name', '')}"
    target = a.get("path") or a.get("cwd") or ""
    return f"  {tool}  {target}".rstrip()


class TerminalSink(runner.Sink):
    """Writes only the answer to stdout; progress and short tool lines go to stderr."""

    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet
        self.exit_code = 0

    async def progress(self, line: str) -> None:
        if not self.quiet:
            print(line, file=sys.stderr, flush=True)

    async def tool_start(self, rec: dict) -> None:
        if not self.quiet:
            print(_format_tool_start(rec), file=sys.stderr, flush=True)

    async def tool_end(self, rec: dict) -> None:
        if not self.quiet:
            status = " ok" if rec.get("ok") else " failed"
            print(f" {status}", file=sys.stderr, flush=True)

    async def answer(self, text: str, chat: str | None) -> None:
        if text:
            sys.stdout.write(text if text.endswith("\n") else text + "\n")
            sys.stdout.flush()
        if chat and not self.quiet:
            print(f"chat: {chat}", file=sys.stderr, flush=True)

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.exit_code = code
        print(f"agy-at-home: bridge failed (exit {code}: {hint})", file=sys.stderr, flush=True)


def _cmd_ask(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="agy-at-home ask", description="Ask a question about a folder.")
    p.add_argument("-C", dest="cwd", default=".", help="project folder (default: current directory)")
    p.add_argument("-m", "--model", choices=config.VALID_MODELS, default=None,
                   help=f"model to use (default: {config.DEFAULT_MODEL}, or the continued session's model)")
    p.add_argument("-c", "--continue", dest="cont", action="store_true",
                   help="continue the last ask session for this folder")
    p.add_argument("--chat", action="store_true", help="turn off Task mode")
    p.add_argument("--window", default=None, help="minutes to keep the chat open (default: config/0)")
    p.add_argument("--timeout", default=None, help="seconds to wait for an answer")
    p.add_argument("--account", default=None, help="Google account email")
    p.add_argument("-q", "--quiet", action="store_true", help="hide progress and tool lines on stderr")
    p.add_argument("question", nargs="*", help="question text (reads from stdin if omitted)")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    piped = None
    if not sys.stdin.isatty():
        mode = os.fstat(0).st_mode
        if stat.S_ISFIFO(mode) or stat.S_ISREG(mode) or not args.question:
            piped = sys.stdin.read()
    if args.question:
        text = " ".join(args.question)
        if piped and piped.strip():
            text += "\n\n<stdin>\n" + piped.rstrip("\n") + "\n</stdin>"
    elif piped is not None:
        text = piped
    else:
        p.print_usage(sys.stderr)
        print("agy-at-home ask: provide a question as arguments or on stdin", file=sys.stderr)
        return 2
    if not text.strip():
        print("agy-at-home ask: empty question", file=sys.stderr)
        return 2

    cwd = str(Path(args.cwd).resolve())
    if not Path(cwd).is_dir():
        print(f"agy-at-home ask: {cwd} is not a folder", file=sys.stderr)
        return 2
    last_key = hashlib.sha1(cwd.encode()).hexdigest()[:16]
    last_file = config.CLI_LAST_DIR / last_key

    session: runner.Session | None = None
    if args.cont and last_file.exists():
        try:
            prev_sid = last_file.read_text().strip()
        except OSError:
            prev_sid = ""
        if runner.valid_sid(prev_sid) and runner.Session.exists(prev_sid):
            session = runner.Session.load(prev_sid, cwd)
    if session is None:
        sid = "agyh-" + uuid.uuid4().hex[:12]
        session = runner.Session(id=sid, cwd=cwd, model=args.model or config.DEFAULT_MODEL, started=False)
    elif args.model is not None:
        session.model = args.model

    session.task = not args.chat
    session.window = args.window
    session.timeout = args.timeout
    session.account = args.account

    sink = TerminalSink(quiet=args.quiet)

    async def _run_with_sigint() -> str:
        loop = asyncio.get_running_loop()
        interrupted = False

        def _on_sigint() -> None:
            nonlocal interrupted
            interrupted = True
            runner.cancel(session)

        try:
            loop.add_signal_handler(signal.SIGINT, _on_sigint)
        except NotImplementedError:
            pass
        try:
            res = await runner.run_turn(session, text, sink)
            return "cancelled" if interrupted else res
        finally:
            try:
                loop.remove_signal_handler(signal.SIGINT)
            except NotImplementedError:
                pass

    try:
        stop_reason = asyncio.run(_run_with_sigint())
    except KeyboardInterrupt:
        runner.cancel(session)
        runner.close_tab(session)
        return 130

    if stop_reason == "cancelled":
        return 130
    if sink.exit_code == 0:
        config.write_private(last_file, session.id)
    return sink.exit_code


def _cmd_acp(argv: list[str]) -> int:
    if argv:
        print("usage: agy-at-home acp", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("(agy-at-home acp waits for an ACP client on stdin; press Ctrl-C to quit.)", file=sys.stderr)
    try:
        asyncio.run(acp.serve())
    except KeyboardInterrupt:
        return 130
    return 0


def _cmd_doctor(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="agy-at-home doctor", add_help=False)
    p.add_argument("--live", action="store_true")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2
    return doctor.doctor(live=args.live)


def _cmd_bridge(argv: list[str]) -> int:
    from agy_at_home import bridge
    return int(bridge.main(argv))


def _cmd_update(argv: list[str]) -> int:
    try:
        from agy_at_home import update
    except ImportError:
        print("agy-at-home update: update module is not available", file=sys.stderr)
        return 1
    return int(update.main(argv))


def _help_update() -> str:
    try:
        from agy_at_home import update
        return str(update.HELP)
    except ImportError:
        return """Usage:
  agy-at-home update [--check]

Update AGY at Home to the latest release (or check whether an update is available).

Options:
  --check   check for a newer release without installing

Examples:
  agy-at-home update --check
  agy-at-home update
"""


# Re-exported for compatibility with existing callers/tests.
print_config = commands.print_config
_cmd_config = commands.cmd_config
_cmd_server = commands.cmd_server


# ---------------------------------------------------------------- help texts

HELP_SETUP = """Usage:
  agy-at-home setup [options]

Guided, resumable setup from a fresh install to a working Gemini connector (7 steps).
Interrupt with Ctrl-C at any time and re-run to resume. Never run with sudo.

Options:
  --agent                    non-interactive mode for coding agents (also AGY_AT_HOME_AGENT=1)
  --status                   show which setup steps are done vs pending
  --json                     with --status, output machine-readable JSON
  --from STEP                start from a step name or 1-7 (requirements, access_url, server,
                             sign_in, plan, connector, live_test)
  --restart                  clear saved setup progress and start over
  -y, --yes                  accept defaults without prompting
  --tunnel tailscale|cloudflare  select tunnel type
  --account EMAIL            Google account email to use
  --port N                   local MCP server port (default: 8791)

Examples:
  agy-at-home setup
  agy-at-home setup --status
  agy-at-home setup --from server
  agy-at-home setup --agent

Exit codes:
  0   setup complete (or --status succeeded)
  2   bad arguments or interactive setup without a TTY
  10  (--agent) needs a sudo command run by the user
  11  (--agent) needs a human action in a browser
  12  (--agent) setup error
"""

HELP_STATUS = """Usage:
  agy-at-home status [--json]

Show a fast one-screen overview of AGY at Home: version, setup progress, MCP server
unit and local health, public URL and tunnel state, browser, Google account, model,
and connector name. Never makes a live Gemini call and never asks for sudo.

Options:
  --json    output machine-readable JSON (for scripts and coding agents)

Examples:
  agy-at-home status
  agy-at-home status --json

Exit codes:
  0   status printed
  2   usage error
"""

HELP_DOCTOR = """Usage:
  agy-at-home doctor [--live]

Check every part of the AGY at Home setup (config, MCP server, public URL, Tailscale,
bridge, agent-browser, browser binary/profile, and ACP client registration).

Options:
  --live    send a one-word test question through the Gemini web app end to end

Examples:
  agy-at-home doctor
  agy-at-home doctor --live

Exit codes:
  0   all checks passed (may include warnings)
  1   one or more blocking failures
  2   usage error
"""

HELP_ASK = """Usage:
  agy-at-home ask [options] [QUESTION...]

Ask Gemini a question about a folder on this machine. The answer goes to stdout;
progress and tool call lines go to stderr. Piped stdin is appended to the question
(or used as the question when no positional text is given).

Options:
  -C DIR                project folder (default: current directory)
  -m, --model MODEL     model: best, neon-low, neon-medium, neon-high, deep, fast, auto, or code (default: AGY_AT_HOME_MODEL / best;
                        best = Neon on a paid plan, Auto otherwise, checked every chat)
  -c, --continue        continue the last ask session for this folder
  --chat                turn off Task mode (Task mode is on by default)
  --window MIN          minutes to keep the chat open for follow-ups (default: 0)
  --timeout SEC         seconds to wait for an answer (default: 3600)
  --account EMAIL       require a specific Google account in the browser
  -q, --quiet           hide progress and tool lines on stderr

Examples:
  agy-at-home ask "why does the build fail?"
  git diff | agy-at-home ask "review this diff for bugs"
  agy-at-home ask -C ~/src/app -m fast "where are retries configured?"
  agy-at-home ask -c "write a unit test for that"

Exit codes:
  0    answered
  1    timeout, browser error, or account mismatch
  2    usage error
  3    model had no tools after a retry
  5    model not available on this Google account's plan
  6    connector missing from Gemini's @ menu
  7    usage limit reached
  8    MCP server or tunnel is down
  130  interrupted with Ctrl-C
"""

HELP_ACP = """Usage:
  agy-at-home acp

Run the Agent Client Protocol (ACP) agent over stdin/stdout for editors such as
T3 Code and Zed. Also runs automatically when `agy-at-home` is invoked with no
arguments and non-tty stdin.

Examples:
  agy-at-home acp
  agy-at-home config t3
"""

HELP_BRIDGE = """Usage:
  agy-at-home bridge [options] [QUESTION]
  agy-at-home bridge --probe [--account EMAIL]

Run the low-level browser bridge directly. Drives gemini.google.com over CDP via
agent-browser and exchanges questions/answers via .agy-at-home/ files.

Options:
  -C DIR                project folder (default: current directory)
  --model MODEL         model: neon-low, neon-medium, neon-high, deep, fast, code, or auto
  --task                enable Task mode
  --new                 start a new chat even if a session is open
  --window MIN          keep chat open for MIN minutes (0 = one-shot)
  --timeout SEC         seconds to wait for an answer
  --account EMAIL       require a specific Google account
  --probe               inspect available modes, Task mode, and connector without sending
  --print-prompt        print the generated prompt and exit
  --inbox-only          only send to an already-open session

Examples:
  agy-at-home bridge --probe
  agy-at-home bridge -C . --model fast --task --window 0 "summarize this repo"

Exit codes:
  0  answered (or --probe / --print-prompt succeeded)
  1  timeout, browser, or account error
  2  usage error
  3  Gemini reported no tools after a retry
  4  --inbox-only found no open session
  5  plan or mode not available for this account
  6  configured connector missing in this account
  7  usage limit reached
  8  MCP server or tunnel is down
"""

HELP_CONFIG = f"""Usage:
  agy-at-home config [t3|zed|all]
  agy-at-home config list
  agy-at-home config get KEY
  agy-at-home config set KEY VALUE
  agy-at-home config unset KEY
  agy-at-home config path
  agy-at-home config edit

Print ACP client configuration snippets (t3, zed, all) or manage AGY_AT_HOME_*
settings in {config.CONFIG}.

Subcommands:
  t3 | zed | all        print editor registration snippet (default: all)
  list                  show effective values for documented settings (config/env/default)
  get KEY               print the value of KEY from the config file (exit 1 if unset)
  set KEY VALUE         save KEY=VALUE in the config file (KEY must match AGY_AT_HOME_*)
  unset KEY             remove KEY from the config file
  path                  print the config file path
  edit                  open the config file in $VISUAL / $EDITOR (fallback: nano, vi)

Examples:
  agy-at-home config t3
  agy-at-home config list
  agy-at-home config set AGY_AT_HOME_MODEL fast
  agy-at-home config unset AGY_AT_HOME_BROWSER
  agy-at-home config edit

Exit codes:
  0  success
  1  key not set (get) or no editor found (edit)
  2  invalid key, value, or arguments
"""

HELP_BROWSER = """Usage:
  agy-at-home browser [show]
  agy-at-home browser list
  agy-at-home browser use NAME|PATH [--no-restart]
  agy-at-home browser reset [--no-restart]
  agy-at-home browser open [URL]
  agy-at-home browser restart
  agy-at-home browser stop

Inspect and control the Chromium-based browser used by AGY at Home.

Subcommands:
  show                  show the running browser (and the configured one, if it differs),
                        profile folder, CDP port, and running status (default)
  list                  list installed Chromium-based browsers and mark the one in use
  use NAME|PATH         save AGY_AT_HOME_BROWSER and restart the bridge browser with it
                        (skipped while a chat is running, or with --no-restart)
  reset                 unset AGY_AT_HOME_BROWSER (back to auto-detect), restarting likewise
  open [URL]            start the bridge browser if needed and open URL in a new tab
                        (default: https://gemini.google.com)
  restart               stop and restart the bridge browser
  stop                  stop only the browser started by AGY at Home (refuses to kill
                        an externally attached browser)

A new browser can't read the old one's saved Google login: if Gemini shows you signed
out after switching, run `agy-at-home browser open` and sign in again.

Examples:
  agy-at-home browser
  agy-at-home browser list
  agy-at-home browser use brave-browser
  agy-at-home browser open
  agy-at-home browser restart

Exit codes:
  0  success
  1  browser not found, failed to start, or refused to stop an attached browser
  2  usage error
"""

HELP_ACCOUNT = """Usage:
  agy-at-home account [show]
  agy-at-home account use EMAIL
  agy-at-home account reset

Inspect or change the Google account used in the Gemini web app (AGY_AT_HOME_ACCOUNT).

Subcommands:
  show                  show configured account and detected signed-in account (default)
  use EMAIL             save AGY_AT_HOME_ACCOUNT (verifies with bridge.probe_account if
                        the bridge browser is currently running)
  reset                 unset AGY_AT_HOME_ACCOUNT to use the browser's default account

Examples:
  agy-at-home account
  agy-at-home account use you@gmail.com
  agy-at-home account reset

Exit codes:
  0  success
  1  account verification failed in the running browser
  2  invalid email or usage error
"""

HELP_MODEL = """Usage:
  agy-at-home model [best|neon-low|neon-medium|neon-high|deep|fast|auto|code]

Show or change the default Gemini model (AGY_AT_HOME_MODEL) used by `ask` and `acp`.

Without arguments, prints the current model and the allowed values.
With a model name, validates and saves it to the config file. Running agents (T3 Code,
Zed) pick up the change in their next new session.

  best   the default: Neon (Deeper analysis) when the signed-in Google account has a paid
         plan, Auto when it doesn't. Checked at the start of every chat, so switching
         accounts needs no change here.
  deep   always Neon; chats fail with exit 5 on an account without a paid plan

Examples:
  agy-at-home model
  agy-at-home model best
  agy-at-home model fast
  agy-at-home model auto

Exit codes:
  0  success
  2  unknown model or usage error
"""

HELP_CONNECTOR = """Usage:
  agy-at-home connector [show]
  agy-at-home connector name NEW

Show the configured Gemini connector name, MCP Server URL, and setup steps, or rename
the saved connector name (AGY_AT_HOME_CONNECTOR). Never prints the server passphrase
(use `agy-at-home server passphrase` for that).

Subcommands:
  show                  print connector name, MCP URL, and Gemini setup steps (default)
  name NEW              save a new AGY_AT_HOME_CONNECTOR name

Examples:
  agy-at-home connector
  agy-at-home connector name "My Work PC"

Exit codes:
  0  success
  2  usage error
"""

HELP_SERVER = """Usage:
  agy-at-home server status|start|stop|restart|logs|passphrase [NEW]

Control the local MCP server systemd user service (and its tunnel unit if installed).

Subcommands:
  status                show systemd status for the server unit
  start                 reset failed state and enable + start the server
  stop                  disable and stop the server
  restart               reset failed state and restart the server
  logs [journalctl...]  show recent server logs (passes extra flags to journalctl)
  passphrase [NEW]      print the current OAuth passphrase, or set a new one and restart

Examples:
  agy-at-home server status
  agy-at-home server restart
  agy-at-home server passphrase

Exit codes:
  0  success (or systemctl/journalctl exit code)
  1  could not read passphrase file
  2  usage error
"""

HELP_TUNNEL = """Usage:
  agy-at-home tunnel [status]
  agy-at-home tunnel up
  agy-at-home tunnel url

Inspect or start the public HTTPS tunnel (Tailscale Funnel or Cloudflare Tunnel).

Subcommands:
  status                show tunnel type, public URL, state, and Funnel mapping (default)
  up                    bring up Tailscale or restart the cloudflared user unit
  url                   print the public HTTPS URL (exit 1 if not configured)

Examples:
  agy-at-home tunnel
  agy-at-home tunnel up
  agy-at-home tunnel url

Exit codes:
  0  success
  1  tunnel not configured, daemon down, or failed to start
  2  usage error
"""

HELP_LOGS = """Usage:
  agy-at-home logs [server|browser|setup] [-n N] [-f]

View logs for the MCP server, the bridge browser, or setup tunnel commands.

Targets:
  server                journalctl --user -u agy-at-home-server (default)
  browser               bridge browser stderr log (~/.cache/agy-at-home/browser.log)
  setup                 Tailscale setup/tunnel logs in ~/.cache/agy-at-home/

Options:
  -n, --lines N         number of recent lines to show (default: 60)
  -f, --follow          follow new log output

Examples:
  agy-at-home logs
  agy-at-home logs browser -n 100
  agy-at-home logs server -f
  agy-at-home logs setup

Exit codes:
  0  success
  1  log file not found
  2  usage error
"""

HELP_COMPLETION = """Usage:
  agy-at-home completion bash|zsh|fish

Print a shell completion script for agy-at-home commands and subcommands.

Examples:
  eval "$(agy-at-home completion bash)"
  eval "$(agy-at-home completion zsh)"
  agy-at-home completion fish | source

Exit codes:
  0  success
  2  unsupported or missing shell name
"""

HELP_VERSION = """Usage:
  agy-at-home version [--check]
  agy-at-home --version | -V

Print the installed AGY at Home version, or check for a newer release.

Options:
  --check    check for a newer release (delegates to `agy-at-home update --check`)

Examples:
  agy-at-home version
  agy-at-home version --check
"""

HELP_UNINSTALL = """Usage:
  agy-at-home uninstall [--yes] [--keep-config]

Remove AGY at Home systemd user units, Tailscale Funnel mapping created by setup,
cache/state directories, and installed binaries. Never run with sudo.

Options:
  -y, --yes             skip the confirmation prompt
  --keep-config         keep ~/.config/agy-at-home (config, server.env, browser profile)

Examples:
  agy-at-home uninstall
  agy-at-home uninstall --yes --keep-config

Exit codes:
  0  removed (or cancelled interactively)
  1  completed with warnings or interrupted
  2  non-interactive without --yes, or usage error
"""

HELP_HELP = """Usage:
  agy-at-home help [COMMAND]
  agy-at-home <COMMAND> --help

Show the command overview, or detailed help for a specific command.

Examples:
  agy-at-home help
  agy-at-home help browser
  agy-at-home ask --help
"""


def _cmd_help(argv: list[str]) -> int:
    if not argv:
        print(format_overview())
        return 0
    if len(argv) > 1:
        print("usage: agy-at-home help [COMMAND]", file=sys.stderr)
        return 2
    target = argv[0]
    if target in ("-h", "--help"):
        print(HELP_HELP.rstrip())
        return 0
    spec = COMMANDS.get(target)
    if spec is None:
        _print_unknown_command(target)
        return 2
    print(_resolve_help(spec).rstrip())
    return 0


COMMANDS: dict[str, CommandSpec] = {
    # Get started
    "setup": CommandSpec(
        "Get started",
        "guided, resumable setup from fresh install to working connector",
        HELP_SETUP,
        setup.main,
    ),
    "status": CommandSpec(
        "Get started",
        "one-screen overview of setup, server, tunnel, browser, and settings",
        HELP_STATUS,
        commands.cmd_status,
    ),
    "doctor": CommandSpec(
        "Get started",
        "check every part of the setup (add --live for an end-to-end test)",
        HELP_DOCTOR,
        _cmd_doctor,
    ),
    # Use
    "ask": CommandSpec(
        "Use",
        "ask a question about a folder (answer on stdout)",
        HELP_ASK,
        _cmd_ask,
    ),
    "acp": CommandSpec(
        "Use",
        "speak ACP over stdin/stdout (default on non-tty stdin)",
        HELP_ACP,
        _cmd_acp,
    ),
    "bridge": CommandSpec(
        "Use",
        "run the low-level browser bridge directly",
        HELP_BRIDGE,
        _cmd_bridge,
    ),
    # Change settings
    "config": CommandSpec(
        "Change settings",
        "client snippets (t3|zed|all) or read/edit AGY_AT_HOME_* settings",
        HELP_CONFIG,
        commands.cmd_config,
    ),
    "browser": CommandSpec(
        "Change settings",
        "inspect, choose, open, restart, or stop the bridge browser",
        HELP_BROWSER,
        commands.cmd_browser,
    ),
    "account": CommandSpec(
        "Change settings",
        "show, verify/set, or reset the Google account",
        HELP_ACCOUNT,
        commands.cmd_account,
    ),
    "model": CommandSpec(
        "Change settings",
        "show or set the default Gemini model",
        HELP_MODEL,
        commands.cmd_model,
    ),
    "connector": CommandSpec(
        "Change settings",
        "show MCP URL and Gemini connector steps, or rename the connector",
        HELP_CONNECTOR,
        commands.cmd_connector,
    ),
    # Server & tunnel
    "server": CommandSpec(
        "Server & tunnel",
        "control the MCP server (status|start|stop|restart|logs|passphrase)",
        HELP_SERVER,
        commands.cmd_server,
    ),
    "tunnel": CommandSpec(
        "Server & tunnel",
        "inspect or bring up the public HTTPS tunnel (status|up|url)",
        HELP_TUNNEL,
        commands.cmd_tunnel,
    ),
    "logs": CommandSpec(
        "Server & tunnel",
        "view server, browser, or setup tunnel logs",
        HELP_LOGS,
        commands.cmd_logs,
    ),
    # Maintenance
    "update": CommandSpec(
        "Maintenance",
        "update to the latest release (or --check)",
        _help_update,
        _cmd_update,
    ),
    "completion": CommandSpec(
        "Maintenance",
        "print shell completion script (bash|zsh|fish)",
        HELP_COMPLETION,
        commands.cmd_completion,
    ),
    "version": CommandSpec(
        "Maintenance",
        "print version (or --check for updates)",
        HELP_VERSION,
        commands.cmd_version,
    ),
    "uninstall": CommandSpec(
        "Maintenance",
        "remove AGY at Home from this machine",
        HELP_UNINSTALL,
        uninstall.main,
    ),
    "help": CommandSpec(
        "Maintenance",
        "show this overview or help for a command",
        HELP_HELP,
        _cmd_help,
    ),
}


def _resolve_help(spec: CommandSpec) -> str:
    return spec.help_text() if callable(spec.help_text) else spec.help_text


def format_overview() -> str:
    lines: list[str] = [
        f"agy-at-home {VERSION}: run the Gemini web app as an ACP agent or from the terminal.",
        "",
        "Usage:",
        "  agy-at-home <command> [options]",
        "  agy-at-home help <command> | agy-at-home <command> --help",
    ]
    width = max(len(name) for name in COMMANDS) + 2
    for group in GROUPS:
        entries = [(name, spec) for name, spec in COMMANDS.items() if spec.group == group]
        if not entries:
            continue
        lines.append("")
        lines.append(f"{group}:")
        for name, spec in entries:
            lines.append(f"  agy-at-home {name:<{width}}{spec.summary}")
    lines.extend([
        "",
        "Examples:",
        '  agy-at-home setup                        # first-time guided setup',
        '  agy-at-home status                       # check server, tunnel, browser, and settings',
        '  agy-at-home ask "why does build fail?"   # ask Gemini about the current folder',
        '  agy-at-home browser use brave-browser    # switch to another Chromium browser',
        "",
        f"Settings: {config.CONFIG}",
        f"Docs:     {CLI_DOCS}  (setup: {config.DOCS})",
    ])
    return "\n".join(lines)


USAGE = format_overview()


def _print_unknown_command(cmd: str) -> None:
    print(f"agy-at-home: unknown command {cmd!r}", file=sys.stderr)
    matches = difflib.get_close_matches(cmd, list(COMMANDS.keys()), n=3, cutoff=0.5)
    if matches:
        print(f"Did you mean: {', '.join(matches)}?", file=sys.stderr)
    print("Run 'agy-at-home --help' for a list of commands.", file=sys.stderr)


def _wants_help(cmd: str, rest: list[str]) -> bool:
    if not rest:
        return False
    if cmd == "help":
        return False
    # For ask and bridge, only treat -h/--help before "--" as a help flag.
    if cmd in ("ask", "bridge"):
        for token in rest:
            if token == "--":
                return False
            if token in ("-h", "--help"):
                return True
        return False
    return any(token in ("-h", "--help") for token in rest)


def _migrate_model_default() -> None:
    """Turn the model setup saved before 0.8 (deep or auto) into "best" (see setup.migrate_model_default)."""
    try:
        from agy_at_home import setup
        setup.migrate_model_default()
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args or args[0] in ("ask", "acp", "--acp", "status", "model", "config"):
        _migrate_model_default()
    if not args:
        if sys.stdin.isatty():
            print(format_overview())
            return 0
        try:
            asyncio.run(acp.serve())
        except KeyboardInterrupt:
            return 130
        return 0

    cmd, rest = args[0], args[1:]
    if cmd in ("-V", "--version"):
        return commands.cmd_version(rest)
    if cmd in ("-h", "--help"):
        print(format_overview())
        return 0
    if cmd == "--acp":
        return _cmd_acp(rest)

    spec = COMMANDS.get(cmd)
    if spec is None:
        _print_unknown_command(cmd)
        return 2

    if _wants_help(cmd, rest):
        print(_resolve_help(spec).rstrip())
        return 0

    return int(spec.handler(rest))
