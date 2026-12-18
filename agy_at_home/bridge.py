#!/usr/bin/python3 -I
"""agy-at-home bridge: hand a question or task about a folder on this computer to the Gemini web app.

  agy-at-home bridge [-C DIR] [--model best|neon-low|neon-medium|neon-high|deep|fast|code|auto] [--task] [--new] [--window MIN]
                     [--timeout SEC] [--account EMAIL] [--print-prompt] "question"
  agy-at-home bridge --probe [--account EMAIL]
  (--window 0 = one-shot: the model hands in one answer and stops, no follow-up loop)
  echo "question" | agy-at-home bridge -C DIR

The question is written to DIR/.agy-at-home/questions/qN.md. If a session for DIR is still open,
the model picks it up through `agy-at-home-inbox wait` (via the configured connector's
run_command); otherwise a new chat is opened in the dedicated browser and told about the project
and the question. The model answers by writing DIR/.agy-at-home/answers/qN.md; this command waits
for that file and prints it. Session details go to stderr; only the answer goes to stdout.

Exit codes:
  0  answered (or --probe / --print-prompt succeeded)
  1  timeout, browser, or account error
  2  usage error
  3  Gemini reported no tools in the chat after a retry
  4  --inbox-only found no open session
  5  plan or mode not available for this account
  6  configured connector missing in this account
  7  usage limit reached
  8  MCP server or tunnel is down

Settings (environment variables; all optional except the connector name if you renamed it):
  AGY_AT_HOME_ACCOUNT            Google account to use (also --account). If set, the command stops
                                 when the page shows a different account. If unset, the browser's
                                 default account is used.
  AGY_AT_HOME_CONNECTOR          the connector's name in the web app (default "AGY at Home")
  AGY_AT_HOME_CDP_PORT           browser remote-debugging port (default 9226)
  AGY_AT_HOME_BROWSER            Chromium-based browser executable (name on PATH or full path;
                                 default: first of google-chrome, google-chrome-stable, chromium,
                                 chromium-browser, brave-browser, brave, microsoft-edge,
                                 microsoft-edge-stable, vivaldi, vivaldi-stable)
  AGY_AT_HOME_BROWSER_PROFILE    browser user-data dir (default ~/.config/agy-at-home/browser-profile)
  AGY_AT_HOME_BROWSER_ARGS       extra browser flags, space separated
  AGY_AT_HOME_DISPLAY            DISPLAY to give the browser and agent-browser when the shell has
                                 none (e.g. :99)
  AGY_AT_HOME_AGENT_BROWSER      the agent-browser command (default "agent-browser")
  AGY_AT_HOME_STRIP_PROXY        set to 1 to remove http(s)_proxy variables from browser/health calls
  AGY_AT_HOME_SKIP_SERVER_CHECK  set to 1 to skip the MCP server health check before opening a chat

Using a browser your own way: --print-prompt just prints the prompt to paste into the chat, then
you wait for DIR/.agy-at-home/answers/qN.md yourself.
"""
import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

STATE_FOLDER = ".agy-at-home"
def profile_dir() -> Path:
    """Browser user-data directory, reading AGY_AT_HOME_BROWSER_PROFILE at call time."""
    raw = os.environ.get("AGY_AT_HOME_BROWSER_PROFILE")
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".config/agy-at-home/browser-profile"


CDP_PORT = int(os.environ.get("AGY_AT_HOME_CDP_PORT", "9226"))
PROFILE = profile_dir()
BROWSER_ARGS = shlex.split(os.environ.get("AGY_AT_HOME_BROWSER_ARGS", ""))
AGENT_BROWSER = shlex.split(os.environ.get("AGY_AT_HOME_AGENT_BROWSER", "agent-browser"))
ACCOUNT = os.environ.get("AGY_AT_HOME_ACCOUNT", "")
CONNECTOR = os.environ.get("AGY_AT_HOME_CONNECTOR", "AGY at Home")   # the connector's menu item
CONNECTOR_TYPED = "@" + (CONNECTOR.split()[0] if CONNECTOR.split() else CONNECTOR)
MODELS = {
    "deep": "Deeper analysis",
    "fast": "Everyday help",
    "code": "Code & complex work",
    "auto": "Auto",
}
_NEON_EFFORTS = {f"neon-{level.lower()}": level for level in ("Low", "Medium", "High")}
_MODEL_ALIASES = {"neon": "deep", "hydrogen": "fast"}


class BridgeError(RuntimeError):
    exit_code = 1


class PlanError(BridgeError):
    exit_code = 5


class ConnectorError(BridgeError):
    exit_code = 6


class UsageLimitError(BridgeError):
    exit_code = 7


class ServerError(BridgeError):
    exit_code = 8


def _connector_pattern(name: str) -> str:
    words = name.split()
    parts = [r"[\s_-]+".join(re.escape(w) for w in words)] if words else []
    parts.append(r"mcp")
    return "|".join(dict.fromkeys(parts))


_CONN_PAT = _connector_pattern(CONNECTOR)
# Replies when the model has no usable tools in a turn (e.g. connector off, limit, server restart).
NO_TOOLS = re.compile(
    r"tool calls? remaining|no (\S+ ){0,3}tool( call)?s? (are |is )?(available|accessible)"
    r"|(tool execution|tools?\b[^.]{0,80}?) (isn't|is not|aren't|are not) available"
    rf"|(can't|cannot|can not|unable to) (access|reach|use) (the )?(vm|({_CONN_PAT})(.?mcp)?|workspace|project|tools)"
    rf"|don't have access to (a |the )?(vm|{_CONN_PAT}|tools)",
    re.I,
)
USAGE_LIMIT = re.compile(
    r"reached (?:your|the) (?:[\w\s-]{0,30})?limit"
    r"|usage limit"
    r"|limit for\b"
    r"|try again (?:later|tomorrow|at\b|after\b|in\b)"
    r"|switched to\b"
    r"|upgrade to\b",
    re.I,
)
# In the chat reply itself only unmistakable wording counts: a normal answer may say "upgrade to Python 3.12".
REPLY_LIMIT = re.compile(
    r"reached (?:your|the) (?:[\w\s-]{0,30})?limit|usage limit|try again (?:later|tomorrow)", re.I)
STARTUP_GRACE = 600        # a new session may take this long before its first heartbeat
HEARTBEAT_STALE = 300      # an existing session counts as dead after this much silence


CACHE_DIR = Path(os.environ.get("AGY_AT_HOME_CACHE")
                 or Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "agy-at-home").expanduser()
BROWSER_LOG = CACHE_DIR / "browser.log"


def _browser_log() -> int:
    """The browser's stderr log, in our private cache folder; never opened through a symlink."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    return os.open(BROWSER_LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


BROWSER_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "brave",
    "microsoft-edge",
    "microsoft-edge-stable",
    "vivaldi",
    "vivaldi-stable",
)


def browser_binary() -> str | None:
    configured = (os.environ.get("AGY_AT_HOME_BROWSER") or "").strip()
    if configured:
        return shutil.which(os.path.expanduser(configured))
    return next((p for n in BROWSER_CANDIDATES if (p := shutil.which(n))), None)


def installed_browsers() -> list[str]:
    """Return distinct installed Chromium-based browsers in default search order."""
    found: list[str] = []
    seen: set[str] = set()
    for name in BROWSER_CANDIDATES:
        path = shutil.which(name)
        if not path:
            continue
        real = os.path.realpath(path)
        if real in seen:
            continue
        seen.add(real)
        found.append(path)
    return found


def browser_session(project: Path) -> str:
    return "agyh-" + hashlib.sha1(str(Path(project).resolve()).encode()).hexdigest()[:8]


def log(msg: str) -> None:
    print(f"[agy-at-home {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------- files under <project>/.agy-at-home
# The model can write to the project, so it can plant symlinks in .agy-at-home. This command runs
# outside the server's sandbox, so it never follows one: every file is opened through folder
# descriptors with O_NOFOLLOW. Otherwise a planted answers/qN.md -> ~/.config/autostart/x.desktop
# would make the chat-reply fallback below write the model's text to a file that runs at next login.


def _dir(project: Path, *parts: str, create: bool = False) -> int:
    fd = os.open(project, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts:
            if create:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise RuntimeError(f"{project / Path(*parts)} must be a plain folder, not a symlink or file; "
                                       "remove it and try again") from e
                raise
            os.close(fd)
            fd = nfd
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_in(project: Path, rel: str) -> str | None:
    """Text of project/rel, or None if it doesn't exist."""
    *dirs, name = rel.split("/")
    try:
        dfd = _dir(project, *dirs)
    except FileNotFoundError:
        return None
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise RuntimeError(f"can't read {project / rel}: {e.strerror} (a symlink there isn't followed)") from e
    finally:
        os.close(dfd)
    with open(fd, encoding="utf-8", errors="replace") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError(f"{project / rel} is not a regular file")
        os.set_blocking(fd, True)
        return f.read()


def write_in(project: Path, rel: str, text: str) -> None:
    """Atomically replace project/rel (a symlink in its place is replaced, not followed)."""
    *dirs, name = rel.split("/")
    dfd = _dir(project, *dirs, create=True)
    try:
        tmp = f".{name}.{os.getpid()}.tmp"
        try:
            os.unlink(tmp, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=dfd)
        with open(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def unlink_in(project: Path, rel: str) -> None:
    *dirs, name = rel.split("/")
    dfd = _dir(project, *dirs)
    try:
        os.unlink(name, dir_fd=dfd)
    finally:
        os.close(dfd)


def list_in(project: Path, rel: str) -> list[str]:
    dfd = _dir(project, *rel.split("/"))
    try:
        return os.listdir(dfd)
    finally:
        os.close(dfd)


@contextmanager
def locked(project: Path):
    dfd = _dir(project, STATE_FOLDER, create=True)
    try:
        fd = os.open(".bridge.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644, dir_fd=dfd)
    finally:
        os.close(dfd)
    with open(fd, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def load(project: Path) -> dict:
    try:
        return json.loads(read_in(project, f"{STATE_FOLDER}/bridge.json") or "{}")
    except ValueError:
        return {}


def save(project: Path, st: dict) -> None:
    write_in(project, f"{STATE_FOLDER}/bridge.json", json.dumps(st, indent=1))


def alive(s: dict, now: float) -> bool:
    if not s or now >= s.get("deadline", 0) - 45:
        return False
    if s.get("heartbeat"):
        return now - s["heartbeat"] < HEARTBEAT_STALE
    return now - s.get("started", 0) < STARTUP_GRACE


# ---------------------------------------------------------------- browser


class Browser:
    def __init__(self, project: Path | None = None, *, session: str | None = None):
        sess = session or browser_session(project if project is not None else Path.cwd())
        self.base = AGENT_BROWSER + ["--session", sess, "--cdp", str(CDP_PORT), "--pin-tab"]

    def run(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        r = subprocess.run(self.base + list(args), capture_output=True, text=True, timeout=timeout,
                           cwd="/tmp", env=_env())
        if check and r.returncode != 0:
            raise RuntimeError(f"agent-browser {' '.join(args[:2])}: {(r.stderr or r.stdout).strip()}")
        return r.stdout.strip()

    def wait_fn(self, js: str, timeout_ms: int) -> None:
        # A freshly opened or navigating tab briefly has no JS context; retry through that.
        end = time.time() + timeout_ms / 1000
        while True:
            left = int((end - time.time()) * 1000)
            r = subprocess.run(self.base + ["wait", "--fn", js, "--timeout", str(max(left, 1000))],
                               capture_output=True, text=True, timeout=left / 1000 + 30, cwd="/tmp", env=_env())
            if r.returncode == 0:
                return
            err = (r.stderr or r.stdout).strip()
            if "execution context" not in err or time.time() >= end:
                raise RuntimeError(f"agent-browser wait --fn: {err}")
            time.sleep(1)

    def eval(self, js: str):
        out = self.run("eval", js, check=False)
        try:
            return json.loads(out)
        except ValueError:
            return None

    def try_ref(self, pattern: str, tries: int = 2, delay: float = 0.5) -> str | None:
        for i in range(tries):
            m = re.search(pattern + r'[^\n]*?\bref=(e\d+)', self.run("snapshot", "-i"))
            if m:
                return "@" + m.group(1)
            if i + 1 < tries:
                time.sleep(delay)
        return None

    def ref(self, pattern: str, tries: int = 10) -> str:
        found = self.try_ref(pattern, tries=tries, delay=1.0)
        if found:
            return found
        raise RuntimeError(f"couldn't find {pattern!r} on the page")

    def generating(self) -> bool:
        return bool(self.eval('!!document.querySelector("button[aria-label*=\\"Stop\\"]")'))

    def allow_prompts(self) -> bool:
        # The web app asks before using a connector tool it hasn't been allowed to use, which ends
        # the turn until someone answers. Allow that one use so the session keeps going.
        return bool(self.eval('(()=>{const b=[...document.querySelectorAll("button")].filter(b=>b.innerText.trim()=="Allow once"&&!b.disabled).pop();'
                  'if(b){b.click();return true}return false})()'))

    def last_reply(self) -> str:
        return self.eval('[...document.querySelectorAll("message-content")].pop()?.innerText || ""') or ""

    def page_banners(self) -> list[str]:
        res = self.eval(
            '[...document.querySelectorAll(\'[role="alert"],[role="status"],.mat-mdc-snack-bar-container,'
            '.mdc-snackbar,[class*="toast"],[class*="banner"],[class*="limit"]\')]'
            '.filter(el=>{if(el.closest("header,nav"))return false;'
            'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
            'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none";})'
            '.map(el=>(el.innerText||"").trim()).filter(Boolean)'
        )
        return [str(x) for x in res] if isinstance(res, list) else []


def _env() -> dict:
    env = dict(os.environ)
    if os.environ.get("AGY_AT_HOME_STRIP_PROXY") == "1":
        env = {k: v for k, v in env.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    if os.environ.get("AGY_AT_HOME_DISPLAY"):
        env.setdefault("DISPLAY", os.environ["AGY_AT_HOME_DISPLAY"])
    return env


def cdp_up() -> bool:
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        opener.open(f"http://127.0.0.1:{CDP_PORT}/json/version", timeout=2)
        return True
    except OSError:
        return False


def _require_headless() -> None:
    """Avoid touching a visible setup browser or an unrelated CDP session."""
    _config()  # make the package importable when invoked as a script
    from agy_at_home.commands import _find_bridge_browser_pids
    for pid in _find_bridge_browser_pids(profile_dir(), str(CDP_PORT)):
        try:
            args = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").split()
        except OSError:
            continue
        if b"--headless=new" in args and not any(a.startswith(b"--type=") for a in args):
            return
    raise RuntimeError("Cannot verify a headless NeonLoop browser. Close the setup browser "
                       "or free the configured debugging port and retry.")


def ensure_browser(*, interactive: bool = False) -> None:
    if cdp_up():
        if not interactive:
            _require_headless()
        return
    binary = browser_binary()
    if not binary:
        configured = (os.environ.get("AGY_AT_HOME_BROWSER") or "").strip()
        if configured:
            raise RuntimeError(f"configured browser {configured!r} (AGY_AT_HOME_BROWSER) was not found")
        raise RuntimeError("no browser executable found (set AGY_AT_HOME_BROWSER to a Chrome/Chromium binary)")
    flags = [arg for arg in BROWSER_ARGS if not arg.startswith("--headless")]
    if not interactive:
        flags += ["--headless=new", "--no-first-run", "--no-default-browser-check"]
    log("starting setup browser" if interactive else "starting headless browser")
    prof = profile_dir()
    prof.mkdir(parents=True, exist_ok=True)
    err = _browser_log()
    try:
        subprocess.Popen([binary, f"--user-data-dir={prof}", "--profile-directory=Default",
                          "--remote-debugging-address=127.0.0.1", f"--remote-debugging-port={CDP_PORT}",
                          *flags, "about:blank"], env=_env(), stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=err, start_new_session=True)
    finally:
        os.close(err)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if cdp_up():
            if not interactive:
                _require_headless()
            return
        time.sleep(0.1)
    raise RuntimeError("Browser didn't come up on the debugging port (see AGY_AT_HOME_BROWSER, "
                       f"AGY_AT_HOME_BROWSER_ARGS, AGY_AT_HOME_DISPLAY; log: {BROWSER_LOG})")


class OutsideSandboxError(BridgeError):
    exit_code = 2


def model_project_path(project: Path) -> str:
    """The project path as the model sees it (a sandboxed server shows its folder as /workspace)."""
    cfg = _config()
    shown = cfg.to_model_path(str(project))
    if shown is None:
        raise OutsideSandboxError(
            f"{project} is outside the folder the MCP server shares with the model ({cfg.sandbox_root()}), "
            "so the model can't see it. Use a folder inside it, or switch the server to full access.")
    return shown


def prompt_text(project: Path, qid: str, question: str, window: int) -> str:
    project = model_project_path(project)
    return f""" You're being consulted by another coding agent (Claude Code or similar) through files. The project it's asking about is on this computer at:
{project}

Use {CONNECTOR}'s tools (list_files, read_file, search, run_command) to look at that project as much as you need to answer well. Check the actual code instead of guessing. Your tool calls are limited, so batch where you can: one run_command can run several commands at once (for example git status, git diff and cat of a few files).

=== Question {qid} ===
{question}
=== End of question ===

How to reply (important):
1. The other agent can't see this chat, only what you hand in. When your answer is ready, hand it in with run_command: pipe your complete Markdown answer into the command `agy-at-home-inbox answer {project} {qid}` (a quoted heredoc with the delimiter END_OF_ANSWER works well).
""" + (f"""2. That's the only question in this session. After handing in, reply in this chat with one short line and stop. Don't change project files unless the question explicitly asks you to, and leave the {STATE_FOLDER} folder alone.""" if window <= 0 else f"""2. That command saves the answer, then waits up to 90 seconds for a follow-up question and prints one of: QUESTION (research it and hand in the answer the same way, using the new question id), NO_QUESTION (run `agy-at-home-inbox wait {project}` with run_command to keep waiting), or SESSION_OVER (stop and reply in this chat with one short line).
3. Keep this going for about {window} minutes, until SESSION_OVER. Don't reply in this chat between questions. Don't change project files unless a question explicitly asks you to, and leave the {STATE_FOLDER} folder alone.""")


def chat_url(account: str) -> str:
    # authuser=<email> makes Google pick that signed-in account (it redirects to /u/<n>/app).
    if not account:
        return "https://gemini.google.com/app"
    return "https://gemini.google.com/app?authuser=" + urllib.parse.quote(account)


def _config():
    try:
        from agy_at_home import config
    except ImportError:
        root = str(Path(__file__).resolve().parent.parent)
        if root not in sys.path:
            sys.path.insert(0, root)
        from agy_at_home import config
    return config


def _server_install() -> dict:
    return _config().server_install()


def _http_health_ok(url: str, timeout: float, *, use_proxy: bool) -> bool:
    opener = (
        urllib.request.build_opener()
        if use_proxy
        else urllib.request.build_opener(urllib.request.ProxyHandler({}))
    )
    try:
        # A named user agent: Cloudflare's bot protection answers 403 to the default "Python-urllib"
        req = urllib.request.Request(url, headers={"User-Agent": "agy-at-home"})
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 400
    except (OSError, ValueError):
        return False


def check_mcp_server() -> None:
    if os.environ.get("AGY_AT_HOME_SKIP_SERVER_CHECK") == "1":
        return
    info = _server_install()
    env_map = info.get("env") or {}
    port = (env_map.get("PORT") or "8791").strip() or "8791"
    public_url = (env_map.get("PUBLIC_URL") or "").strip().rstrip("/")

    t0 = time.monotonic()
    local_url = f"http://127.0.0.1:{port}/health"
    if not _http_health_ok(local_url, timeout=3.0, use_proxy=False):
        raise ServerError(
            f'The MCP server isn\'t running ({local_url}). Start it with "agy-at-home server start".'
        )

    if not public_url:
        pass   # no public URL known (server run by hand); only the local check applies
        return

    remaining = max(1.0, min(5.0, 6.0 - (time.monotonic() - t0)))
    use_proxy = os.environ.get("AGY_AT_HOME_STRIP_PROXY") != "1"
    if not _http_health_ok(f"{public_url}/health", timeout=remaining, use_proxy=use_proxy):
        raise ServerError(
            f'The server is running but {public_url} doesn\'t reach it; '
            'check the tunnel ("agy-at-home server status").'
        )


def _read_picker_mode(snap: str) -> str:
    m = re.search(r'button "Open mode picker, currently ([^"]+)"', snap)
    return m.group(1).strip() if m else ""


def _mode_matches(current: str, want: str, alias: str | None = None) -> bool:
    if not current:
        return False
    cur = current.lower()
    if want == "Deeper analysis" and re.search(r"\bneon(?: (?:low|medium|high))?$", cur):
        return True
    return cur == want.lower() or (alias is not None and (cur == alias.lower() or cur.endswith(" " + alias.lower())))


def _visible_dialog(br: Browser) -> dict | None:
    res = br.eval(
        '(()=>{const ds=[...document.querySelectorAll(\'[role="dialog"],[aria-modal="true"]\')].filter(el=>{'
        'const r=el.getBoundingClientRect(),s=getComputedStyle(el);'
        'return r.width>0&&r.height>0&&s.visibility!=="hidden"&&s.display!=="none"&&s.opacity!=="0";});'
        'if(!ds.length)return null;const d=ds[ds.length-1];'
        'const h=d.querySelector(\'h1,h2,h3,[role="heading"]\');'
        'return {heading:(h?.innerText||"").trim(),text:(d.innerText||"").trim()};})()'
    )
    return res if isinstance(res, dict) else None


def _detect_upgrade_modal(snap: str, dialog: dict | None = None) -> tuple[bool, str | None]:
    not_now = re.search(r'button "Not now"[^\n]*?\bref=(e\d+)', snap, re.I)
    not_now_ref = "@" + not_now.group(1) if not_now else None
    snap_unlock = bool(re.search(r'heading "Unlock\b[^"]*"', snap, re.I))
    snap_pair = bool(re.search(r'button "Upgrade\b[^"]*"', snap, re.I)) and bool(not_now)
    dlg_unlock = False
    if dialog:
        h = (dialog.get("heading") or "").strip()
        t = (dialog.get("text") or "").strip()
        dlg_unlock = bool(re.match(r"^Unlock\b", h, re.I)) or (
            bool(re.search(r"\bUpgrade\b", t, re.I)) and bool(re.search(r"\bNot now\b", t, re.I))
        )
    return (snap_unlock or snap_pair or dlg_unlock), not_now_ref


def _dismiss_upgrade_modal(br: Browser, not_now_ref: str | None = None) -> None:
    if not_now_ref:
        br.run("click", not_now_ref, check=False)
    else:
        clicked = br.eval(
            '(()=>{const b=[...document.querySelectorAll("button")]'
            '.find(b=>/^not now$/i.test((b.innerText||"").trim())&&!b.disabled);'
            'if(b){b.click();return true;}return false;})()'
        )
        if not clicked:
            br.run("press", "Escape", check=False)
    br.run("wait", "400", check=False)


def _select_neon_effort(br: Browser, effort: str) -> str:
    """Read back the checked radio item, including when Low has no picker suffix."""
    def open_levels():
        snap = br.run("snapshot", "-i")
        label = _read_picker_mode(snap)
        if not re.search(r"\bNeon(?: (?:Low|Medium|High))?$", label, re.I):
            raise PlanError(f"Cannot verify Neon in the model picker ({label!r}).")
        br.run("click", br.ref(r'button "Open mode picker'))
        br.run("click", br.ref(r'menuitem "Thinking level"'))
        br.run("wait", "400")
        return br.run("snapshot", "-i")

    def selected(snapshot):
        for line in snapshot.splitlines():
            if re.search(rf'menuitemradio "(?:Selected )?{effort}\b', line, re.I):
                return bool(re.search(r'menuitemradio "Selected |\[checked\]', line, re.I))
        return False

    try:
        if not selected(open_levels()):
            br.run("click", br.ref(rf'menuitemradio "{effort}\b'))
            br.run("wait", "600")
            if not selected(open_levels()):
                raise PlanError(f"Gemini did not confirm Neon {effort}.")
    finally:
        for _ in range(2):
            br.run("press", "Escape", check=False)
    return f"Neon {effort}"


def _select_mode(br: Browser, want: str, alias: str | None = None) -> tuple[bool, str, bool]:
    """Select `want` in the mode picker. Returns (matched, final_mode, asked_upgrade)."""
    br.ref(r'button "Open mode picker')
    snap = br.run("snapshot", "-i")
    current = _read_picker_mode(snap)
    if _mode_matches(current, want, alias):
        return True, current, False

    br.run("click", br.ref(r'button "Open mode picker'))
    br.run("wait", "600")
    # The picker button shows the model's name once a mode is picked on paid accounts ("Gemini Neon"),
    # and the menu item carries it after the mode label ("Deeper analysis 4 Neon"): accept either.
    item = re.search(rf'menuitemradio "(?:Selected )?{re.escape(want)}\b([^"]*)"[^\n]*?\bref=(e\d+)',
                     br.run("snapshot", "-i"), re.I)
    codename = item.group(1).split()[-1] if item and item.group(1).split() else None
    if codename and codename.lower() != want.lower():
        alias = codename
    try:
        if item:   # the menu item itself; "find text" can hit another element with the same words
            br.run("click", "@" + item.group(2))
        else:
            br.run("find", "text", want, "click")
    except RuntimeError:
        br.run("press", "Escape", check=False)
        return False, current, False
    br.run("wait", "600")

    for i in range(8):
        snap = br.run("snapshot", "-i")
        dlg = _visible_dialog(br)
        is_upgrade, not_now_ref = _detect_upgrade_modal(snap, dlg)
        if is_upgrade:
            _dismiss_upgrade_modal(br, not_now_ref)
            after = _read_picker_mode(br.run("snapshot", "-i", check=False))
            return False, after or current, True
        menu_open = bool(re.search(r"\bmenuitemradio\b", snap))
        picked = _read_picker_mode(snap)
        # The label updates a moment after the menu closes: keep polling until it matches.
        if not menu_open and picked and _mode_matches(picked, want, alias):
            return True, picked, False
        if i < 7:
            time.sleep(0.5)

    picked = _read_picker_mode(snap)
    return _mode_matches(picked, want, alias), picked or current, False


def extract_limit_message(*texts: str, reply: str = "") -> str | None:
    """Return Gemini's own limit sentence(s) from banners/toasts (`texts`) or a short `reply`, or None."""
    if reply and len(reply) < 400 and REPLY_LIMIT.search(reply):
        texts = (*texts, reply)
    for raw in texts:
        if not raw:
            continue
        matches: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            for part in re.split(r"(?<=[.!?])\s+", line):
                part = part.strip()
                if part and USAGE_LIMIT.search(part):
                    matches.append(part)
        if matches:
            return " ".join(matches[:2])[:240]
    return None


_PICKED_LABEL: str | None = None   # the picker's label right after start_chat() chose the mode


def _warn_if_mode_switched(br: Browser, model: str) -> None:
    """Compare against the label we saw when we picked the mode (on paid accounts that's the model's
    name, e.g. "Gemini Neon", not the mode's), so only a real switch is reported."""
    if not _PICKED_LABEL:
        return
    try:
        current = _read_picker_mode(br.run("snapshot", "-i", check=False))
        if current and current.lower() != _PICKED_LABEL.lower():
            log(f"Gemini switched this chat to {current}")
    except Exception:
        pass


_SIGNED_OUT_JS = ('location.hostname === "accounts.google.com" || '
                  '[...document.querySelectorAll("a,button")].some(e => /^sign in$/i.test((e.innerText || "").trim()))')


class SignedOutError(BridgeError):
    exit_code = 1


def check_account(br: Browser, account: str) -> str:
    """Return the email of the Google account the Gemini page shows. Read on every new chat, so a
    switch to another account (or a sign-out) is noticed right away."""
    js = ('[...document.querySelectorAll("a[aria-label^=\\"Google Account\\"]")]'
          '.map(a=>a.getAttribute("aria-label")).join(" ")')
    shown = ""
    for i in range(10):        # the account chip renders a moment after the editor
        shown = br.eval(js) or ""
        if shown:
            break
        if i >= 2 and br.eval(_SIGNED_OUT_JS):
            raise SignedOutError(
                "No Google account is signed in to the bridge browser. Run `agy-at-home browser open`, "
                "sign in at gemini.google.com, then try again.")
        time.sleep(1)
    email_m = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", shown)
    shown_email = email_m.group(0) if email_m else shown.strip()
    if not account:
        log(f"account: {shown.strip() or 'unknown'} (set AGY_AT_HOME_ACCOUNT to pin one)")
        return shown_email
    if account.lower() not in shown.lower():
        if shown_email:
            raise RuntimeError(
                f"The bridge browser is signed in as {shown_email}, but AGY at Home is set to use {account} "
                f"(AGY_AT_HOME_ACCOUNT). To use {shown_email}, run: agy-at-home account use {shown_email}  "
                f"To keep {account}, run `agy-at-home browser open` and sign it in again.")
        raise RuntimeError(f"Couldn't see which Google account Gemini opened (expected {account}). "
                           "Run `agy-at-home browser open` and check that it's signed in.")
    return shown_email or account


def detect_signed_in_account(session: str = "agyh-setup") -> str | None:
    """Read the signed-in Google account email from the current Gemini tab (no new tab, no clicks)."""
    br = Browser(session=session)
    js = ('location.hostname === "accounts.google.com" ? "__SIGNIN__" : '
          '[...document.querySelectorAll("a[aria-label^=\\"Google Account\\"]")]'
          '.map(a=>a.getAttribute("aria-label")).join(" ")')
    for attempt in range(5):
        try:
            shown = br.eval(js) or ""
        except Exception:
            return None
        if shown == "__SIGNIN__":
            return None
        if shown:
            m = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", str(shown))
            if m:
                return m.group(0)
        if attempt < 4:
            time.sleep(1)
    return None


def _find_connector_item(br: Browser, connector: str, tries: int = 4, delay: float = 0.5) -> tuple[str | None, list[str]]:
    pat = re.compile(rf'menuitem "{re.escape(connector)}"[^\n]*?\bref=(e\d+)', re.I)   # Gemini may change the case
    items: list[str] = []
    for i in range(tries):
        snap = br.run("snapshot", "-i")
        m = pat.search(snap)
        if m:
            return "@" + m.group(1), items
        items = list(dict.fromkeys(re.findall(r'menuitem "([^"]+)"', snap)))
        if i + 1 < tries:
            time.sleep(delay)
    return None, items


def _env_seconds(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "")))
    except ValueError:
        return default


# The prompt box shows up before the rest of the page: on a slow connection the Chat/Task switch
# and the mode picker can take many seconds more, so wait for the whole page before looking.
PAGE_LOAD_WAIT = _env_seconds("AGY_AT_HOME_PAGE_WAIT", 60)
TASK_TOGGLE_WAIT = _env_seconds("AGY_AT_HOME_TASK_WAIT", 30)
TASK_TOGGLE_KNOWN_ABSENT_WAIT = 3     # accounts we've already seen without Task mode
ACCOUNT_CACHE = CACHE_DIR / "accounts.json"    # what we've learned about each Google account
FREE_PLAN_RECHECK = 6 * 3600          # how long "no paid plan" is trusted before Neon is tried again


def wait_page_loaded(br: Browser, timeout_s: int | None = None) -> bool:
    """Wait for the Gemini page to finish loading (document.readyState "complete"). Never raises:
    a page that is still loading after the timeout is logged and we carry on."""
    timeout_s = timeout_s or PAGE_LOAD_WAIT
    try:
        br.wait_fn('document.readyState === "complete"', timeout_s * 1000)
        return True
    except (RuntimeError, subprocess.TimeoutExpired):
        log(f"the Gemini page is still loading after {timeout_s}s; carrying on")
        return False


def _account_cache() -> dict:
    try:
        data = json.loads(ACCOUNT_CACHE.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _account_info(account: str) -> dict:
    info = _account_cache().get((account or "default").lower())
    return info if isinstance(info, dict) else {}


def _update_account_info(account: str, **values) -> None:
    """Best effort: the cache only saves time, so a failed write is ignored."""
    try:
        data = _account_cache()
        key = (account or "default").lower()
        entry = data.get(key) if isinstance(data.get(key), dict) else {}
        entry.update(values)
        data[key] = entry
        ACCOUNT_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = ACCOUNT_CACHE.with_name(f"{ACCOUNT_CACHE.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(ACCOUNT_CACHE)
    except OSError:
        pass


def _task_mode_known(account: str) -> bool | None:
    value = _account_info(account).get("task_mode")
    return value if isinstance(value, bool) else None


def _remember_task_mode(account: str, has_task: bool) -> None:
    _update_account_info(account, task_mode=has_task)


def remember_plan(account: str, paid: bool) -> None:
    """Record whether `account` has a paid Gemini plan (setup calls this after its probe)."""
    _update_account_info(account, plan="paid" if paid else "free", plan_checked=int(time.time()))


def known_plan(account: str) -> str | None:
    """"paid", "free", or None if we haven't seen this account or the "free" answer is old."""
    info = _account_info(account)
    plan = info.get("plan")
    if plan == "free" and time.time() - float(info.get("plan_checked") or 0) > FREE_PLAN_RECHECK:
        return None
    return plan if plan in ("paid", "free") else None


def find_task_toggle(br: Browser, account: str = "", wait_s: int | None = None) -> str | None:
    """The ref of the Chat/Task switch's "Task" button, or None if it never shows up.
    Looks for up to `wait_s` seconds (default: AGY_AT_HOME_TASK_WAIT, or a few seconds for an
    account already seen without Task mode) and remembers the answer per account."""
    known = _task_mode_known(account)
    if wait_s is None:
        wait_s = TASK_TOGGLE_KNOWN_ABSENT_WAIT if known is False else TASK_TOGGLE_WAIT
    tries = max(1, int(wait_s))         # one look a second
    ref = br.try_ref(r'button "Task"', tries=tries, delay=1.0)
    if ref:
        if known is not True:
            _remember_task_mode(account, True)
        return ref
    if known is not True:               # one slow load shouldn't erase a Task mode we've seen before
        _remember_task_mode(account, False)
    return None


def select_best_mode(br: Browser, account: str) -> str:
    """Model "best": Neon (Deeper analysis) on a paid plan, Auto otherwise. Tested at the start of each
    chat against the account that's signed in now, so a switch to another account (or a plan that
    ran out) is handled without changing any setting. Returns the picker's label."""
    who = account or "this account"
    plan = known_plan(account)
    if plan != "free":
        ok, current, asked_upgrade = _select_mode(br, MODELS["deep"])
        if ok:
            if plan != "paid":
                remember_plan(account, True)
            log(f"model: {current}")
            return current
        # A paid account whose picker just didn't switch keeps its record; an upgrade prompt is proof.
        if asked_upgrade or plan is None:
            remember_plan(account, False)
        why = "Gemini asks to upgrade" if asked_upgrade else f'the mode stayed on "{current or "unknown"}"'
        log(f"{who} can't use Neon ({why}); using Auto")
    ok, current, _ = _select_mode(br, MODELS["auto"])
    if not ok:
        raise PlanError(f'Couldn\'t switch Gemini to Auto (the mode is "{current or "unknown"}").')
    log(f"model: {current}" + (f" ({who} has no paid plan)" if plan == "free" else ""))
    return current


def start_chat(br: Browser, project: Path, qid: str, question: str, window: int, model: str | None,
               task: bool = False, account: str = ACCOUNT, connector: str | None = None) -> str:
    connector = connector or CONNECTOR
    ensure_browser()
    br.run("tab", "close", check=False)            # the previous session's tab, if any
    br.run("tab", "new", chat_url(account))
    br.wait_fn('!!document.querySelector(".ql-editor") || location.hostname === "accounts.google.com"', 30000)
    wait_page_loaded(br)
    shown_email = check_account(br, account)
    if account:
        log(f"account: {account}")
    global _PICKED_LABEL
    if model == "best":
        _PICKED_LABEL = select_best_mode(br, shown_email or account)
    elif model:
        resolved = "deep" if model in _NEON_EFFORTS else _MODEL_ALIASES.get(model, model)
        want = MODELS[resolved]
        alias = model if model in _MODEL_ALIASES else None
        ok, current, asked_upgrade = _select_mode(br, want, alias=alias)
        if asked_upgrade:
            raise PlanError(
                f'This Google account can\'t use "{want}": Gemini asks to upgrade. '
                'Use -m best (Neon when the account has a paid plan, Auto otherwise) or -m auto, or sign in with another account.'
            )
        if not ok:
            raise PlanError(
                f'This Google account can\'t use "{want}": mode stayed on "{current or "unknown"}". '
                'Use -m best (Neon when the account has a paid plan, Auto otherwise) or -m auto, or sign in with another account.'
            )
        log(f"model: {current}")
        _PICKED_LABEL = current
    if task:   # Task mode (the Chat/Task switch under the prompt box)
        task_btn = find_task_toggle(br, shown_email or account)
        if task_btn:
            br.run("click", task_btn)
            # The editor cycles the placeholder ("Describe task" / "Try @ for more"), so prefer the toggle state
            br.wait_fn('[...document.querySelectorAll("button[aria-pressed=true]")].some(b => b.innerText.trim() === "Task") || '
                       '/describe (a )?task/i.test(document.querySelector(".ql-editor")?.dataset.placeholder || "")', 15000)
            log("mode: Task")
        elif _task_mode_known(shown_email or account):
            log(f"the Task switch didn't load within {TASK_TOGGLE_WAIT}s (slow connection?); using Chat for this chat")
        else:
            log("this account has no Task mode; using Chat")
    dlg = _visible_dialog(br)
    if dlg:
        heading = dlg.get("heading") or ""
        body = " ".join((dlg.get("text") or "").split())[:300]
        detail = f"{heading}: {body}" if heading and not body.startswith(heading) else (body or heading or "unknown dialog")
        raise RuntimeError(f"A dialog is covering the Gemini page: {detail}")
    if model in _NEON_EFFORTS:
        _PICKED_LABEL = _select_neon_effort(br, _NEON_EFFORTS[model])
        log(f"Verified {_PICKED_LABEL}")
    box = br.ref(r'textbox "Enter a prompt for Gemini"')
    br.run("click", box)
    br.run("press", "Control+a")
    br.run("press", "Backspace")
    connector_typed = "@" + (connector.split()[0] if connector.split() else connector)
    br.run("type", box, connector_typed)
    br.run("wait", "1500")
    conn_ref, seen_items = _find_connector_item(br, connector)
    if not conn_ref:
        msg = (
            f'No connector named "{connector}" in this account\'s Gemini. '
            'Add it with "agy-at-home setup", or set AGY_AT_HOME_CONNECTOR to the name you gave it.'
        )
        if seen_items:
            msg += " Available menu items: " + ", ".join(seen_items)
        else:
            msg += " No menu items appeared."
        raise ConnectorError(msg)
    br.run("click", conn_ref)
    br.run("keyboard", "inserttext", prompt_text(project, qid, question, window))
    br.run("press", "Enter")
    # Sent once the model starts generating; the chat's own URL can take a while to appear.
    br.wait_fn('!!document.querySelector("button[aria-label*=\\"Stop\\"]") || '
               '/\\/app\\/[0-9a-f]+/.test(location.pathname)', 60000)
    return br.run("get", "url")


def probe_account(account: str | None = None, connector: str | None = None) -> dict:
    """Open Gemini for `account` in a new tab, inspect it, close the tab. Never sends a message.
    Pass `account=""` to inspect the profile's default account; `None` uses the configured ACCOUNT.
    Returns {"account": <email shown>, "modes": {"auto": True, "fast": bool, "deep": bool, "code": bool},
             "task_mode": bool, "connector": bool, "url_prefix": "https://gemini.google.com/u/<n>"}"""
    account = ACCOUNT if account is None else account
    connector = connector or CONNECTOR
    ensure_browser(interactive=True)
    br = Browser(session="agyh-probe")
    br.run("tab", "new", chat_url(account))
    try:
        br.wait_fn('!!document.querySelector(".ql-editor") || location.hostname === "accounts.google.com"', 30000)
        wait_page_loaded(br)
        shown_account = check_account(br, account)
        url = br.run("get", "url", check=False)
        m_prefix = re.match(r"(https://[^/]+/u/\d+)", url) or re.match(r"(https://[^/]+)", url)
        url_prefix = m_prefix.group(1) if m_prefix else "https://gemini.google.com"

        modes: dict[str, bool] = {"auto": True, "fast": False, "deep": False, "code": False}
        if br.try_ref(r'button "Open mode picker', tries=10, delay=1.0):
            initial = _read_picker_mode(br.run("snapshot", "-i"))
            labels: dict[str, str] = {}
            for key in ("fast", "deep", "code"):
                ok, label, _ = _select_mode(br, MODELS[key])
                modes[key] = ok
                if ok:
                    labels[key] = label
            # Leave the picker as the user had it
            back = next((k for k, lbl in labels.items() if lbl.lower() == initial.lower()), None)
            back = back or next((k for k in MODELS if MODELS[k].lower() == initial.lower()), "auto")
            _select_mode(br, MODELS[back])

        # Setup reports this once, so give the switch the full wait even if we've seen no Task mode before
        task_mode = bool(find_task_toggle(br, shown_account or account, wait_s=TASK_TOGGLE_WAIT))

        has_connector = False
        box = br.try_ref(r'textbox "Enter a prompt for Gemini"', tries=3, delay=0.5)
        if box:
            connector_typed = "@" + (connector.split()[0] if connector.split() else connector)
            br.run("click", box)
            br.run("press", "Control+a")
            br.run("press", "Backspace")
            br.run("type", box, connector_typed)
            br.run("wait", "1500")
            conn_ref, _ = _find_connector_item(br, connector, tries=3, delay=0.5)
            has_connector = bool(conn_ref)
            br.run("press", "Escape", check=False)
            br.run("click", box, check=False)
            br.run("press", "Control+a", check=False)
            br.run("press", "Backspace", check=False)

        return {
            "account": shown_account,
            "modes": modes,
            "task_mode": task_mode,
            "connector": has_connector,
            "url_prefix": url_prefix,
        }
    finally:
        br.run("tab", "close", check=False)


# ---------------------------------------------------------------- main


def _main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="*")
    ap.add_argument("-C", "--project", default=".", help="project folder (default: current directory)")
    ap.add_argument("--model", choices=["best", *MODELS, *_NEON_EFFORTS, *_MODEL_ALIASES], metavar="best|neon-low|neon-medium|neon-high|deep|fast|code|auto",
                    help="model for a new chat: best (Deeper analysis on a paid plan, Auto otherwise), deep, fast, code, "
                         "or auto (default: whatever the UI has selected)")
    ap.add_argument("--new", action="store_true", help="always start a new chat")
    ap.add_argument("--inbox-only", action="store_true",
                    help="never touch the browser: queue for the open session, fail (exit 4) if there is none")
    ap.add_argument("--task", action="store_true", help="start new chats in Task mode instead of Chat")
    ap.add_argument("--window", type=int, default=10, help="minutes a new session keeps taking questions (default 10)")
    ap.add_argument("--timeout", type=int, default=900, help="seconds to wait for the answer (default 900)")
    ap.add_argument("--account", default=ACCOUNT,
                    help="Google account to run as (default: $AGY_AT_HOME_ACCOUNT, else the browser's default account)")
    ap.add_argument("--print-prompt", action="store_true",
                    help="don't touch the browser: print the prompt to paste into the chat yourself, then exit")
    ap.add_argument("--probe", action="store_true",
                    help="inspect the Gemini account (modes, Task toggle, connector) and print JSON, then exit")
    a = ap.parse_args(argv)

    if a.probe:
        print(json.dumps(probe_account(account=a.account, connector=CONNECTOR)))
        return 0

    question = " ".join(a.question).strip() or sys.stdin.read().strip()
    if not question:
        ap.error("no question given")
    project = Path(a.project).resolve()
    if not project.is_dir():
        ap.error(f"{project} is not a folder")
    if not a.inbox_only and not a.print_prompt:
        check_mcp_server()
        model_project_path(project)   # fail early if a sandboxed server can't show this folder
    d = project / STATE_FOLDER
    for sub in ("questions", "answers"):
        os.close(_dir(project, STATE_FOLDER, sub, create=True))
    try:
        if f"/{STATE_FOLDER}/questions/" not in (read_in(project, ".git/info/exclude") or ""):
            dfd = _dir(project, ".git", "info")
            try:
                fd = os.open("exclude", os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                             0o644, dir_fd=dfd)
            finally:
                os.close(dfd)
            with open(fd, "a") as f:
                f.write(f"\n# agy-at-home bridge\n/{STATE_FOLDER}/questions/\n/{STATE_FOLDER}/answers/\n"
                        f"/{STATE_FOLDER}/bridge.json*\n/{STATE_FOLDER}/.bridge.lock\n")
    except (OSError, RuntimeError):
        pass  # no plain .git/info folder (not a repo, or a worktree where .git is a file)

    br = Browser(project)
    t0 = time.time()

    def new_session(st: dict, qid: str) -> None:
        st["session"] = {"id": secrets.token_hex(4), "started": time.time(),
                         "deadline": time.time() + a.window * 60, "heartbeat": 0}
        st.setdefault("delivered", []).append(qid)

    with locked(project):
        st = load(project)
        nums = [int(m.group(1)) for n in list_in(project, f"{STATE_FOLDER}/questions") if (m := re.fullmatch(r"q(\d+)\.md", n))]
        qid = f"q{max(nums + [st.get('next', 1) - 1]) + 1}"
        st["next"] = int(qid[1:]) + 1
        write_in(project, f"{STATE_FOLDER}/questions/{qid}.md", question + "\n")
        fresh = a.new or (a.model in _NEON_EFFORTS and not a.inbox_only) or not alive(st.get("session"), time.time())
        if fresh and a.inbox_only:
            unlink_in(project, f"{STATE_FOLDER}/questions/{qid}.md")
            st["next"] = int(qid[1:])
            save(project, st)
            log("no open session for this project (--inbox-only)")
            return 4
        if fresh:
            new_session(st, qid)
        save(project, st)

    if a.print_prompt:
        print(prompt_text(project, qid, question, a.window))
        log(f"{qid}: paste the prompt into a Gemini chat with {CONNECTOR} enabled. The answer will appear at "
            f"{d / 'answers' / (qid + '.md')}")
        return 0
    if fresh:
        log(f"{qid}: opening a new chat for {project}")
        url = start_chat(br, project, qid, question, a.window, a.model, a.task, a.account)
        with locked(project):
            st = load(project)
            st["session"]["chat"] = url
            save(project, st)
        log(f"chat: {url}")
    else:
        log(f"{qid}: queued for the open session ({st['session'].get('chat', '')})")

    answer = d / "answers" / f"{qid}.md"   # for messages; read and written via answer_rel
    answer_rel = f"{STATE_FOLDER}/answers/{qid}.md"
    last_size, last_check, restarted, idle_checks = -1, 0.0, False, 0
    while time.time() - t0 < a.timeout:
        text = read_in(project, answer_rel)
        if text is not None:
            if text and len(text) == last_size:
                log(f"{qid}: answered after {time.time() - t0:.0f}s")
                if not a.inbox_only and a.model:
                    _warn_if_mode_switched(br, a.model)
                print(text)
                return 0
            last_size = len(text)
        elif a.inbox_only and time.time() - last_check > 15:
            last_check = time.time()
            with locked(project):
                st = load(project)
            s = st.get("session") or {}
            if qid not in st.get("delivered", []) and not alive(s, time.time()):
                log(f"{qid}: the session stopped waiting before picking this up (--inbox-only)")
                return 4
        elif not a.inbox_only and time.time() - last_check > 15:
            last_check = time.time()
            with locked(project):
                st = load(project)
                s = st.get("session") or {}
                delivered = qid in st.get("delivered", [])
            url = br.run("get", "url", check=False)
            if re.search(r"/app/[0-9a-f]+", url) and s.get("chat") != url and s.get("chat", "").rstrip("/").endswith("/app"):
                with locked(project):          # the chat got its permanent URL after we started
                    st = load(project)
                    st["session"]["chat"] = s["chat"] = url
                    save(project, st)
                log(f"chat: {url}")
            on_chat = bool(s.get("chat")) and url == s["chat"]
            if on_chat:
                if br.allow_prompts():
                    log(f"{qid}: allowed a tool permission prompt once")
                    idle_checks = 0
                    continue
                idle_checks = 0 if br.generating() else idle_checks + 1
                ended = idle_checks >= 2 and time.time() - s.get("started", 0) > 60
            else:   # can't see the chat tab; judge by the session heartbeat instead
                ended = not delivered and not alive(s, time.time())
            if ended and read_in(project, answer_rel) is None:
                # The turn has ended without writing the answer file.
                reply = br.last_reply().strip()
                banners = br.page_banners()
                limit_msg = extract_limit_message(*banners, reply=reply)
                if limit_msg:
                    raise UsageLimitError(f'Gemini usage limit reached: "{limit_msg}"')
                no_tools = bool(NO_TOOLS.search(reply[:600]))
                if no_tools:
                    log(f"{qid}: model says it has no tools in that chat: {reply[:160]!r}")
                if delivered and reply and not no_tools and "Let Gemini use" not in reply:
                    log(f"{qid}: turn ended without writing the file; using its chat reply")
                    write_in(project, answer_rel, reply + "\n")
                    continue
                if restarted and no_tools:
                    log(f"{qid}: Gemini reports it has no tools in this chat even after a retry "
                        "(likely causes: connector turned off for this chat, tool-call limit, or the server just restarted).")
                    return 3
                if not restarted:
                    restarted = True
                    with locked(project):
                        st = load(project)
                        if qid in st.get("delivered", []):
                            st["delivered"].remove(qid)
                        new_session(st, qid)
                        save(project, st)
                    log(f"{qid}: the session has ended; opening a new chat")
                    url = start_chat(br, project, qid, question, a.window, a.model, a.task, a.account)
                    with locked(project):
                        st = load(project)
                        st["session"]["chat"] = url
                        save(project, st)
                    log(f"chat: {url}")
        time.sleep(1.5)
    log(f"{qid}: no answer within {a.timeout}s; it may still arrive at {answer}")
    return 1


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except BridgeError as e:
        log(f"error: {e}")
        return e.exit_code
    except RuntimeError as e:
        log(f"error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
