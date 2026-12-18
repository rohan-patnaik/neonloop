"""Setup diagnostics (`agy-at-home doctor [--live]`)."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from agy_at_home import VERSION, config, runner, system


class Report:
    """Collects doctor results; prints one line per check, with a fix under each problem."""

    def __init__(self) -> None:
        self.fails = self.warns = 0
        color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        self.tags = {
            k: (f"\033[{c}m{t}\033[0m" if color else t)
            for k, (c, t) in {
                "ok": ("32", "  ok  "),
                "warn": ("33", " warn "),
                "fail": ("31", " FAIL "),
                "info": ("2", "  --  "),
            }.items()
        }

    def section(self, name: str) -> None:
        print(f"\n{name}")

    def line(self, kind: str, msg: str, fix: str = "") -> None:
        self.fails += kind == "fail"
        self.warns += kind == "warn"
        print(f"  [{self.tags[kind]}] {msg}")
        for i, part in enumerate(fix.splitlines()):
            print(f"           {'fix: ' if i == 0 else '     '}{part}")


def _get(url: str, proxy: bool = False, timeout: float = 5) -> tuple[int, str]:
    opener = urllib.request.build_opener(*([] if proxy else [urllib.request.ProxyHandler({})]))
    try:
        # A named user agent: Cloudflare's bot protection answers 403 to the default "Python-urllib"
        req = urllib.request.Request(url, headers={"User-Agent": f"agy-at-home/{VERSION}"})
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(2000).decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except (OSError, ValueError) as e:
        return 0, str(getattr(e, "reason", e))


def _self_path() -> str:
    return os.path.realpath(sys.argv[0])


def _browser_binary() -> str | None:
    from agy_at_home import bridge
    return bridge.browser_binary()


def _browser_profile() -> Path:
    from agy_at_home import bridge
    return bridge.profile_dir()


class _LiveSink(runner.Sink):
    def __init__(self) -> None:
        self.answer_text: str | None = None
        self.chat: str | None = None
        self.fail_code: int | None = None
        self.fail_hint: str = ""

    async def progress(self, line: str) -> None:
        print(f"           | {line}")

    async def answer(self, text: str, chat: str | None) -> None:
        self.answer_text = text.strip()
        self.chat = chat

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        self.fail_code = code
        self.fail_hint = hint


def _is_tailscale_tunnel(url: str) -> bool:
    if url:
        try:
            host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
        except ValueError:
            host = ""
        if host.endswith(".ts.net"):
            return True
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    setup_json = base / "agy-at-home" / "setup.json"
    try:
        data = json.loads(setup_json.read_text())
        if isinstance(data, dict) and (data.get("answers") or {}).get("tunnel_type") == "tailscale":
            return True
    except (OSError, ValueError):
        pass
    return False


def _check_tailscale_tunnel(r: Report, url: str) -> None:
    if not _is_tailscale_tunnel(url):
        return
    ts = shutil.which("tailscale")
    if not ts:
        r.line("fail", "Tailscale is not installed", "rerun: agy-at-home setup")
        return
    backend = ""
    try:
        res = subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=10)
        if res.stdout:
            data = json.loads(res.stdout)
            if isinstance(data, dict):
                backend = str(data.get("BackendState") or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        backend = ""
    if backend == "Running":
        r.line("ok", f"Tailscale BackendState: {backend}")
    else:
        r.line(
            "fail",
            f"Tailscale BackendState: {backend or 'unknown'} (not Running)",
            "tailscale up\nor rerun: agy-at-home setup",
        )


def doctor(live: bool = False) -> int:
    r = Report()
    docs = config.DOCS
    print(f"agy-at-home {VERSION} setup check   (guide: {docs})")

    r.section("agy-at-home")
    if os.geteuid() == 0:
        sudo_user = os.environ.get("SUDO_USER")
        fix = f"run without sudo (as {sudo_user}): agy-at-home doctor" if sudo_user else "run without sudo as your normal user"
        r.line("warn", "running as root — this checks root's files, not yours", fix)
    r.line("ok", f"python {sys.version.split()[0]}, running {_self_path()}")
    if config.CONFIG.exists():
        r.line("ok", f"config file {config.CONFIG}")
    else:
        r.line("info", f"no config file at {config.CONFIG} (optional; install.sh creates one from config.example)")
    try:
        config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        r.line("ok", f"cache folder {config.CACHE_DIR}")
    except OSError as e:
        r.line("fail", f"can't create the cache folder {config.CACHE_DIR}: {e}",
               "set AGY_AT_HOME_CACHE to a writable folder")

    r.section("MCP server (the model's hands on this machine)")
    f = config.server_install()
    env = f["env"]
    port = env.get("PORT", "8791")
    try:
        port_num = int(port)
    except ValueError:
        port_num = system.DEFAULT_PORT
    code, body = _get(f"http://127.0.0.1:{port}/health")
    healthy = code == 200
    unit_name = f["unit"] if f["unit"].endswith(".service") else f"{f['unit']}.service"
    port_ours = system.port_is_ours(port_num, unit=unit_name) if (healthy and f["unit_found"]) else False
    if f["unit_found"]:
        state = subprocess.run(
            ["systemctl", "--user", "is-active", f["unit"]],
            capture_output=True, text=True,
        ).stdout.strip()
        if state == "active":
            r.line("ok", f"{unit_name} is running from {f['dir'] or '(unknown folder)'}")
        else:
            r.line("fail", f"{unit_name} is {state or 'not running'}",
                   "agy-at-home server restart; agy-at-home server logs")
    elif healthy:
        r.line("warn", f"a server answers on port {port}, but there's no {unit_name} unit to find its folder",
               "set AGY_AT_HOME_SERVER_UNIT to its unit name, or AGY_AT_HOME_SERVER_DIR to its folder, in the config file")
    else:
        r.line("fail", f"server isn't installed (no {unit_name} unit)",
               f"install it: {docs}#2-the-server\n"
               "running it another way? set AGY_AT_HOME_SERVER_UNIT (unit name) or AGY_AT_HOME_SERVER_DIR (its folder)")
    if not env:
        r.line("warn", f"can't read the server settings file {f['env_file']}",
               "server/install.sh writes it; without it agy-at-home assumes port 8791 and ~/.local/state/agy-at-home")
    if healthy and not f["unit_found"]:
        r.line("warn", f"answers on http://127.0.0.1:{port}/health (could not verify unit ownership without systemd)")
    elif healthy and port_ours:
        r.line("ok", f"answers on http://127.0.0.1:{port}/health")
    elif healthy:
        r.line(
            "fail",
            f"another program answers on http://127.0.0.1:{port}/health (not {unit_name})",
            "rerun: agy-at-home setup --from server",
        )
    else:
        r.line("fail", f"nothing answers on http://127.0.0.1:{port}/health ({code or body})",
               "start the server (see above) and check PORT in its settings file")
    url = env.get("PUBLIC_URL", "").rstrip("/")
    if not url:
        r.line("warn", "PUBLIC_URL isn't set in the server settings, so the public URL wasn't checked")
    else:
        code, body = _get(f"{url}/health", proxy=True, timeout=10)
        if code == 200:
            r.line("ok", f"public URL {url} reaches it (the connector URL is {url}/mcp)")
        else:
            r.line("warn", f"{url}/health didn't answer from here ({code or body})",
                   "The Gemini web app connects from Google's servers, so this URL must work from the internet.\n"
                   f"check your tunnel: {docs}#public-url")
    _check_tailscale_tunnel(r, url)
    if env.get("ACCESS") != "full" and env.get("WORKSPACE"):
        r.line("warn", f"sandboxed mode: the model only sees {env['WORKSPACE']}",
               "open sessions in folders under it; agy-at-home is mostly tested with ACCESS=full")
    inbox = shutil.which("agy-at-home-inbox", path=env["PATH"]) if env.get("PATH") else shutil.which("agy-at-home-inbox")
    if inbox:
        r.line(
            "ok",
            f"agy-at-home-inbox is on the PATH the server gives commands ({inbox})"
            if env.get("PATH")
            else f"agy-at-home-inbox is on your PATH ({inbox}); the server's own PATH couldn't be read",
        )
    else:
        r.line("fail", "agy-at-home-inbox isn't on the PATH the server gives commands",
               f"run install.sh, or add its folder to PATH= in {f['env_file']}\n"
               "and run: agy-at-home server restart")
    log = config.activity_path()
    if f["dir"]:
        server_py = Path(f["dir"]) / "server.py"
        try:
            if "activity.jsonl" not in server_py.read_text():
                r.line("warn", f"{server_py} doesn't write an activity log (old server), so threads show no tool rows",
                       "update the server and run: agy-at-home server restart")
        except OSError:
            pass
    if log.exists():
        r.line("ok", f"activity log {log}")
    else:
        r.line("info", f"activity log {log} appears after the model's first tool call")

    r.section("Bridge (drives the Gemini web app)")
    bridge_ok = False
    bridge_cmd = config.BRIDGE_CMD
    try:
        res = subprocess.run([*bridge_cmd, "--help"], capture_output=True, text=True, timeout=30)
        out = res.stdout
    except (OSError, subprocess.SubprocessError) as e:
        out = ""
        r.line("fail", f"bridge not runnable ({' '.join(bridge_cmd)}): {e}",
               f"check AGY_AT_HOME_BRIDGE in {config.CONFIG}")
    if out:
        if "--task" in out and "--window" in out:
            bridge_ok = True
            r.line("ok", f"bridge {' '.join(bridge_cmd)}")
        else:
            r.line("fail", f"bridge is too old or unexpected (no --task/--window options): {' '.join(bridge_cmd)}")
    ab = shutil.which(config.AGENT_BROWSER[0])
    if ab:
        try:
            ver = subprocess.run([ab, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            ver = ""
        r.line("ok", f"agent-browser {ver} ({ab})" if ver else f"agent-browser ({ab})")
    else:
        r.line("fail", f"{config.AGENT_BROWSER[0]} not found on PATH",
               "npm install -g agent-browser   (needs Node.js 18+)\n"
               "installed but the ACP client can't see it? add its folder to AGY_AT_HOME_PATH in the config file")
    r.line("info", f"connector name: {os.environ.get('AGY_AT_HOME_CONNECTOR', 'AGY at Home')} (AGY_AT_HOME_CONNECTOR; must match the @ menu)")
    acct = os.environ.get("AGY_AT_HOME_ACCOUNT")
    r.line(
        "info",
        f"Google account: {acct}" if acct
        else "Google account: the browser's default (set AGY_AT_HOME_ACCOUNT if the profile has several)",
    )

    r.section("Browser (a Chromium-based browser the bridge controls over CDP)")
    code, body = _get(f"http://127.0.0.1:{config.CDP_PORT}/json/version", timeout=2)
    if code == 200:
        try:
            name = json.loads(body).get("Browser", "a browser")
        except ValueError:
            name = "a browser"
        r.line("ok", f"attached to a browser already listening on port {config.CDP_PORT} ({name})")
    else:
        browser = _browser_binary()
        profile = _browser_profile()
        if not browser:
            configured = (os.environ.get("AGY_AT_HOME_BROWSER") or "").strip()
            if configured:
                r.line(
                    "fail",
                    f"configured browser {configured!r} (AGY_AT_HOME_BROWSER) was not found, and nothing listens on debugging port {config.CDP_PORT}",
                    "fix or clear AGY_AT_HOME_BROWSER (e.g. `agy-at-home config set AGY_AT_HOME_BROWSER <name>`)\n"
                    f"or install that browser. See {docs}#choosing-the-browser",
                )
            else:
                r.line("fail", f"no Chrome or Chromium found, and nothing listens on debugging port {config.CDP_PORT}",
                       "install Google Chrome or Chromium, or set AGY_AT_HOME_BROWSER to a Chromium-based browser\n"
                       f"(Brave, Edge, Vivaldi). Firefox and Safari don't work. See {docs}#choosing-the-browser")
        else:
            r.line("ok", f"not running yet; the bridge will start {browser} on port {config.CDP_PORT}")
            if "/snap/" in browser or os.path.realpath(browser).endswith("/snap"):
                r.line("warn", "this is the Snap build, which can't use a profile in a hidden folder like ~/.config",
                       "set AGY_AT_HOME_BROWSER_PROFILE to a visible folder (e.g. ~/agy-at-home-browser) in "
                       f"{config.CONFIG}, where the server finds and hides it, or install the .deb")
            r.line("info", "Chat turns launch headless Chromium. Interactive sign-in requires a display.")
            if profile.exists():
                r.line("ok", f"profile {profile} exists (whether it's signed in is checked by: agy-at-home doctor --live)")
            else:
                r.line("warn", f"profile {profile} doesn't exist yet, so the browser isn't signed in to Google",
                       f"sign in once: {docs}#sign-in-to-google")
    r.line("info", "this check runs with your terminal's environment; the ACP client's may differ (PATH, DISPLAY)")

    r.section("ACP client")
    me = _self_path()
    t3 = Path.home() / ".t3/userdata/settings.json"
    zed = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "zed/settings.json"
    found = False
    if t3.exists():
        try:
            inst = json.loads(t3.read_text()).get("providerInstances") or {}
        except (OSError, ValueError):
            inst = {}
        hits = [
            k for k, v in inst.items()
            if isinstance(v, dict)
            and (cp := (v.get("config") or {}).get("commandPath"))
            and (os.path.realpath(os.path.expanduser(cp)) == me or "agy-at-home" in cp)
        ]
        if hits:
            found = True
            r.line("ok", f"T3 Code provider {', '.join(hits)} runs agy-at-home")
        else:
            r.line("warn", "T3 Code is installed but no provider runs agy-at-home", "agy-at-home config t3")
    if zed.exists():
        if "agy-at-home" in zed.read_text(errors="replace"):
            found = True
            r.line("ok", "Zed settings mention agy-at-home")
        else:
            r.line("info", "Zed is installed; to use agy-at-home there: agy-at-home config zed")
    if not found and not t3.exists():
        r.line("info", "register agy-at-home with your ACP client: agy-at-home config")

    if live:
        r.section("Live test (opens the Gemini web app, asks for one word, closes the tab)")
        live_test(r, bridge_ok)

    print()
    if r.fails:
        print(f"{r.fails} problem(s), {r.warns} warning(s). Fix the FAIL lines first, then run agy-at-home doctor again.")
    elif r.warns:
        print(f"No blocking problems, {r.warns} warning(s)." + ("" if live else " Next: agy-at-home doctor --live"))
    else:
        print("All checks passed." + ("" if live else " Next: agy-at-home doctor --live"))
    return 1 if r.fails else 0


def live_test(r: Report, bridge_ok: bool, timeout: int = 300) -> None:
    if not bridge_ok:
        r.line("fail", "skipped: bridge is not runnable")
        return
    # A sandboxed server only shows the model its WORKSPACE folder, so the test project goes there.
    env = config.server_install().get("env", {})
    workspace = env.get("WORKSPACE") if env.get("ACCESS") != "full" else None
    parent = workspace if workspace and os.path.isdir(os.path.expanduser(workspace)) else None
    with tempfile.TemporaryDirectory(prefix="agy-at-home-check-",
                                     dir=os.path.expanduser(parent) if parent else None) as d:
        session = runner.Session(
            id="agyh-livecheck",
            cwd=d,
            model="fast" if config.current_default_model() in ("deep", "fast", "code") else "auto",   # free plans only get Auto
            started=False,
            task=False,
            window="0",
            timeout=str(timeout),
        )
        sink = _LiveSink()
        prompt = "Connectivity test from agy-at-home. Don't read or change any files; just hand in the single word OK."
        try:
            asyncio.run(runner.run_turn(session, prompt, sink))
        except OSError as e:
            r.line("fail", f"couldn't run bridge: {e}")
            return
        finally:
            (config.SESS_DIR / f"{session.id}.json").unlink(missing_ok=True)
        if sink.fail_code is None and sink.answer_text is not None:
            chat_suffix = f" ({sink.chat})" if sink.chat else ""
            r.line("ok", f"model answered {sink.answer_text[:60]!r} through the connector{chat_suffix}")
        else:
            code = sink.fail_code if sink.fail_code is not None else 1
            hint = sink.fail_hint or runner.EXIT_HINTS.get(code, "error")
            r.line("fail", f"bridge exited {code} ({hint})",
                   f"read the lines above, then the troubleshooting table: {config.DOCS}#troubleshooting")
