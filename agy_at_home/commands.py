"""Everyday CLI commands for `agy-at-home` (status, browser, account, model, connector, tunnel, config, server, logs, completion, version)."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from agy_at_home import VERSION, config, doctor, setup, system


# ---------------------------------------------------------------- helpers


def _self_path() -> str:
    return os.path.realpath(sys.argv[0])


def _cdp_port() -> str:
    val = os.environ.get("AGY_AT_HOME_CDP_PORT")
    if val:
        return val.strip()
    entries = config.read_env_file(config.CONFIG)
    return (entries.get("AGY_AT_HOME_CDP_PORT") or str(config.CDP_PORT)).strip()


def _cdp_info(port: str | None = None) -> tuple[bool, str]:
    """Return (running, browser_label) by probing the local CDP /json/version endpoint."""
    p = port or _cdp_port()
    code, body = doctor._get(f"http://127.0.0.1:{p}/json/version", timeout=2)
    if code != 200:
        return False, ""
    try:
        name = str(json.loads(body).get("Browser") or "Chromium")
    except ValueError:
        name = "Chromium"
    return True, name


_PROC_ROOT = Path("/proc")


def _find_bridge_browser_pids(profile: Path, cdp_port: str) -> list[int]:
    """Return PIDs of running browser processes launched with our profile dir and CDP port."""
    targets = {str(profile).rstrip("/")}
    try:
        targets.add(str(profile.resolve()).rstrip("/"))
    except OSError:
        pass
    port_flag = f"--remote-debugging-port={cdp_port}"
    me = os.getpid()
    pids: list[int] = []
    proc_root = _PROC_ROOT
    if not proc_root.is_dir():
        return pids
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return pids
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == me:
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue
        args = [a.decode("utf-8", errors="replace") for a in raw.split(b"\x00") if a]
        if not args:
            continue
        # Chrome, Brave and other Chromium browsers rewrite their process title, so /proc/<pid>/cmdline
        # is often one space-joined string rather than NUL-separated arguments. Match the flags in the
        # joined line (with a space or the end after each value) so both forms work.
        line = " " + " ".join(args) + " "
        has_port = f" {port_flag} " in line or f" --remote-debugging-port {cdp_port} " in line
        if not has_port:
            continue
        has_profile = any(
            f" --user-data-dir={t}{end} " in line or f" --user-data-dir {t}{end} " in line
            for t in targets
            for end in ("", "/")
        )
        if has_profile:
            pids.append(pid)
    return sorted(pids)


def _systemd_is_active(unit: str) -> str:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.stdout.strip() or "inactive"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _systemd_unit_exists(unit: str) -> bool:
    try:
        r = subprocess.run(
            ["systemctl", "--user", "cat", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _tunnel_unit_name(server_unit: str) -> str:
    return server_unit.removesuffix("-server") + "-tunnel"


def _effective_setting(key: str, default: str = "") -> tuple[str, str]:
    """Return (value, source) where source is 'env', 'config', or 'default'."""
    entries = config.read_env_file(config.CONFIG)
    in_file = key in entries
    in_env = key in os.environ
    if in_file:
        if in_env and os.environ[key] != entries[key]:
            return os.environ[key], "env"
        return entries[key], "config"
    if in_env and os.environ[key] != "":
        return os.environ[key], "env"
    return default, "default"


def _tunnel_info() -> dict[str, Any]:
    """Gather tunnel type, public URL, state, and Funnel mapping status without sudo prompts."""
    srv = config.server_install()
    env = srv.get("env") or {}
    state = setup.load_state()
    answers = state.get("answers") or {}
    url = (env.get("PUBLIC_URL") or answers.get("public_url") or "").rstrip("/")
    port_raw = env.get("PORT") or str(answers.get("port") or system.DEFAULT_PORT)
    try:
        port = int(port_raw)
    except ValueError:
        port = system.DEFAULT_PORT

    tunnel_unit = _tunnel_unit_name(srv["unit"])
    has_tunnel_unit = _systemd_unit_exists(tunnel_unit)

    t_type = str(answers.get("tunnel_type") or "").strip().lower()
    if not t_type:
        if doctor._is_tailscale_tunnel(url):
            t_type = "tailscale"
        elif has_tunnel_unit:
            t_type = "cloudflare"
        elif url:
            t_type = "custom"
        else:
            t_type = "none"

    info: dict[str, Any] = {
        "type": t_type,
        "public_url": url,
        "port": port,
        "state": "not configured",
        "funnel_present": None,
        "tunnel_unit": tunnel_unit if has_tunnel_unit else None,
    }

    if t_type == "tailscale":
        ts = shutil.which("tailscale")
        if not ts:
            info["state"] = "tailscale not installed"
            info["funnel_present"] = False
            return info
        backend, dns = setup._tailscale_raw_status(ts)
        info["state"] = backend or "unknown"
        info["dns"] = dns
        raw_serve = system.tailscale_serve_status(use_sudo=False)
        if raw_serve.strip() and dns:
            ports = system.find_our_funnel_ports(raw_serve, dns, port)
            info["funnel_present"] = bool(ports)
            info["funnel_ports"] = [hp for hp, _ in ports]
        else:
            info["funnel_present"] = None
    elif t_type == "cloudflare":
        if has_tunnel_unit:
            info["state"] = _systemd_is_active(tunnel_unit)
        else:
            info["state"] = "unit not installed"
    elif t_type == "custom":
        info["state"] = "configured" if url else "not configured"
    return info


def _running_browser_exe(pids: list[int]) -> str | None:
    """The executable the running bridge browser was started from (Brave reports itself as
    "Chrome" over CDP, so the process is the only reliable way to tell)."""
    for pid in pids:
        try:
            return os.path.realpath(f"/proc/{pid}/exe")
        except OSError:
            continue
    return None


def _same_browser(binary: str | None, running_exe: str | None) -> bool:
    """Whether the configured browser command starts the running executable. Commands on PATH
    are often launcher scripts (/usr/bin/google-chrome -> /opt/google/chrome/google-chrome runs
    ./chrome; brave-browser runs ./brave; Debian's chromium runs /usr/lib/chromium/chromium), so
    a script counts as the same browser when it sits in the running binary's folder or names it."""
    if not binary or not running_exe:
        return False
    target = os.path.realpath(binary)
    if target == running_exe:
        return True
    try:
        with open(target, "rb") as f:
            head = f.read(65536)
    except OSError:
        return False
    if not head.startswith(b"#!"):
        return False
    folder = os.path.dirname(running_exe)
    return os.path.dirname(target) == folder or folder.encode() in head


def _chats_running() -> int:
    """How many bridge runs (ACP turns, `ask`) are in progress right now."""
    count = 0
    try:
        markers = list(config.ACTIVE_DIR.glob("*"))
    except OSError:
        return 0
    for marker in markers:
        pid = marker.name.split("-", 1)[0]
        if pid.isdigit():
            try:
                os.kill(int(pid), 0)
            except ProcessLookupError:
                continue
            except PermissionError:
                pass
            count += 1
    return count


def _browser_info() -> dict[str, Any]:
    from agy_at_home import bridge

    port = _cdp_port()
    profile = bridge.profile_dir()
    running, cdp_label = _cdp_info(port)
    pids = _find_bridge_browser_pids(profile, port) if running else []
    configured = (os.environ.get("AGY_AT_HOME_BROWSER") or "").strip()
    if not configured:
        configured = config.read_env_file(config.CONFIG).get("AGY_AT_HOME_BROWSER", "").strip()
    binary = bridge.browser_binary()

    if running and not pids:
        source = f"attached on port {port}"
        attached = True
    elif configured:
        source = "configured"
        attached = False
    elif binary:
        source = "auto-detected"
        attached = False
    else:
        source = "not found"
        attached = False

    return {
        "running": running,
        "attached": attached,
        "source": source,
        "configured": configured or None,
        "binary": binary,
        "cdp_browser": cdp_label or None,
        "cdp_port": port,
        "profile": str(profile),
        "pids": pids,
        "running_exe": _running_browser_exe(pids),
    }


def _tail_lines(path: Path, n: int) -> list[str]:
    text = path.read_text(errors="replace")
    lines = text.splitlines()
    return lines[-n:] if n > 0 else []


# ---------------------------------------------------------------- status


def cmd_status(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="agy-at-home status", add_help=False)
    p.add_argument("--json", dest="as_json", action="store_true")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    state = setup.load_state()
    done_set = set(state.get("done") or [])
    total_steps = len(setup.STEPS)
    done_count = sum(1 for s in setup.STEPS if s.name in done_set)
    next_step = next((s.name for s in setup.STEPS if s.name not in done_set), None)
    setup_completed = bool(state.get("completed")) or (done_count == total_steps)

    srv = config.server_install()
    srv_env = srv.get("env") or {}
    port = srv_env.get("PORT", str(system.DEFAULT_PORT))
    unit_state = _systemd_is_active(srv["unit"]) if srv.get("unit_found") else "not installed"
    health_code, _ = doctor._get(f"http://127.0.0.1:{port}/health", timeout=2)
    local_health = "ok" if health_code == 200 else "down"

    tunnel = _tunnel_info()
    browser = _browser_info()

    answers = state.get("answers") or {}
    acct, acct_src = _effective_setting("AGY_AT_HOME_ACCOUNT", "")
    if not acct and answers.get("account"):
        acct = str(answers["account"])
        acct_src = "setup"
    model, model_src = _effective_setting("AGY_AT_HOME_MODEL", config.FALLBACK_MODEL)
    connector, _ = _effective_setting("AGY_AT_HOME_CONNECTOR", "AGY at Home")

    data = {
        "version": VERSION,
        "setup": {
            "done": done_count,
            "total": total_steps,
            "completed": setup_completed,
            "next_step": next_step,
        },
        "server": {
            "unit": srv["unit"],
            "unit_found": bool(srv.get("unit_found")),
            "unit_state": unit_state,
            "port": port,
            "local_health": local_health,
        },
        "tunnel": tunnel,
        "browser": {
            "binary": browser["binary"],
            "cdp_browser": browser["cdp_browser"],
            "source": browser["source"],
            "cdp_port": browser["cdp_port"],
            "profile": browser["profile"],
            "running": browser["running"],
            "attached": browser["attached"],
            "running_exe": browser.get("running_exe"),
        },
        "account": acct or None,
        "model": model,
        "connector": connector,
    }

    if args.as_json:
        print(json.dumps(data, indent=2))
        return 0

    setup_str = f"{done_count}/{total_steps} steps done"
    if next_step:
        setup_str += f" (next: {next_step})"
    elif setup_completed:
        setup_str += " (complete)"

    tunnel_url = tunnel["public_url"] or "(not configured)"
    tunnel_detail = f"{tunnel['type']}: {tunnel['state']}" if tunnel["type"] != "none" else "not configured"
    if tunnel["type"] == "tailscale" and tunnel["funnel_present"] is not None:
        tunnel_detail += ", funnel " + ("ok" if tunnel["funnel_present"] else "missing")

    if browser["running"]:
        if browser["attached"]:
            br_str = f"attached on port {browser['cdp_port']} ({browser['cdp_browser']}) — running"
        else:
            br_label = browser.get("running_exe") or browser["binary"] or browser["cdp_browser"] or "browser"
            br_str = f"{br_label} (port {browser['cdp_port']}) — running"
            if browser.get("running_exe") and browser["binary"] \
                    and not _same_browser(browser["binary"], browser.get("running_exe")):
                br_str += f"; set to {browser['binary']}, run `agy-at-home browser restart` to switch"
    elif browser["binary"]:
        br_str = f"{browser['binary']} ({browser['source']}, port {browser['cdp_port']}) — not running"
    else:
        br_str = f"not found (port {browser['cdp_port']})"

    acct_str = acct if acct else "(browser default)"
    if acct and acct_src == "setup":
        acct_str += " (from setup)"

    print(f"agy-at-home {VERSION}")
    print(f"  Setup:      {setup_str}")
    print(f"  Server:     {srv['unit']} ({unit_state}), local health {local_health} (127.0.0.1:{port})")
    print(f"  Public URL: {tunnel_url} ({tunnel_detail})")
    print(f"  Browser:    {br_str}")
    print(f"  Account:    {acct_str}")
    print(f"  Model:      {model} ({model_src})")
    print(f"  Connector:  {connector}")
    return 0


# ---------------------------------------------------------------- browser


def _stop_bridge_browser() -> int:
    from agy_at_home import bridge

    port = _cdp_port()
    profile = bridge.profile_dir()
    running, cdp_label = _cdp_info(port)
    pids = _find_bridge_browser_pids(profile, port)

    if not running and not pids:
        print("Bridge browser is not running.")
        return 0
    if running and not pids:
        print(
            f"Refusing to stop browser on port {port} ({cdp_label or 'attached'}): "
            f"it was not started by AGY at Home with profile {profile}. Stop it yourself.",
            file=sys.stderr,
        )
        return 1

    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if not _find_bridge_browser_pids(profile, port) and not _cdp_info(port)[0]:
            print(f"Stopped bridge browser (port {port}).")
            return 0
        time.sleep(0.2)

    remaining = _find_bridge_browser_pids(profile, port)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    # Wait for the port and profile lock to be free, so `browser restart` can start a new one.
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not _find_bridge_browser_pids(profile, port) and not _cdp_info(port)[0]:
            print(f"Stopped bridge browser (port {port}).")
            return 0
        time.sleep(0.2)
    print(f"The bridge browser on port {port} did not exit; close it yourself.", file=sys.stderr)
    return 1


def _switch_running_browser(binary: str, restart: bool = True) -> int:
    """After `browser use`/`reset`: make the running bridge browser match the new setting.
    A browser started by AGY at Home is restarted unless a chat is using it right now."""
    from agy_at_home import bridge

    port = _cdp_port()
    running, label = _cdp_info(port)
    if not running:
        print("The bridge browser isn't running; the next chat starts it with this browser.")
        return 0
    pids = _find_bridge_browser_pids(bridge.profile_dir(), port)
    if not pids:
        print(f"Port {port} belongs to a browser AGY at Home didn't start ({label or 'unknown'}), so it keeps "
              "being used. Close it to switch.", file=sys.stderr)
        return 0
    current = _running_browser_exe(pids)
    if current and _same_browser(binary, current):
        print("The running bridge browser already is this browser.")
        return 0
    if not restart:
        print("The running bridge browser keeps going until you run: agy-at-home browser restart")
        return 0
    busy = _chats_running()
    if busy:
        print(f"{busy} chat(s) are using the bridge browser right now, so it wasn't restarted. "
              "Run `agy-at-home browser restart` when they're done.", file=sys.stderr)
        return 0
    rc = _stop_bridge_browser()
    if rc != 0:
        return rc
    try:
        bridge.ensure_browser()
    except Exception as e:
        print(f"agy-at-home browser: couldn't start {binary}: {e}", file=sys.stderr)
        return 1
    print(f"Restarted the bridge browser with {binary}.")
    print("Browsers can't read each other's saved logins, so if Gemini shows you signed out,")
    print("run `agy-at-home browser open` and sign in again.")
    return 0


def cmd_browser(argv: list[str]) -> int:
    from agy_at_home import bridge

    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []
    no_restart = sub in ("use", "reset") and "--no-restart" in rest
    if no_restart:
        rest = [a for a in rest if a != "--no-restart"]

    if sub == "show":
        if rest:
            print("usage: agy-at-home browser show", file=sys.stderr)
            return 2
        info = _browser_info()
        if info["attached"]:
            print(f"Browser:  {info['cdp_browser']} (attached on port {info['cdp_port']})")
        elif info["running_exe"]:
            print(f"Browser:  {info['running_exe']} (running)")
            if info["binary"] and not _same_browser(info["binary"], info["running_exe"]):
                print(f"Next:     {info['binary']} ({info['source']}); run `agy-at-home browser restart` to switch now")
        elif info["configured"] and not info["binary"]:
            print(f"Browser:  {info['configured']} (configured via AGY_AT_HOME_BROWSER — NOT FOUND)")
        elif info["binary"]:
            print(f"Browser:  {info['binary']} ({info['source']})")
        else:
            print("Browser:  none found (install Chrome/Chromium or run: agy-at-home browser use <name|path>)")
        print(f"Profile:  {info['profile']}")
        print(f"CDP port: {info['cdp_port']}")
        print(f"Status:   {'running' if info['running'] else 'not running'}")
        return 0

    if sub == "list":
        if rest:
            print("usage: agy-at-home browser list", file=sys.stderr)
            return 2
        installed = bridge.installed_browsers()
        active = bridge.browser_binary()
        active_real = os.path.realpath(active) if active else ""
        shown_reals: set[str] = set()
        if not installed and not active:
            print("No Chromium-based browsers found on PATH.")
            return 0
        for path in installed:
            real = os.path.realpath(path)
            shown_reals.add(real)
            in_use = bool(active_real and real == active_real)
            mark = "*" if in_use else " "
            suffix = "  (in use)" if in_use else ""
            print(f"  {mark} {path}{suffix}")
        if active and active_real not in shown_reals:
            print(f"  * {active}  (in use, configured)")
        return 0

    if sub == "use":
        if len(rest) != 1:
            print("usage: agy-at-home browser use NAME|PATH [--no-restart]", file=sys.stderr)
            return 2
        target = rest[0].strip()
        if not target or "\n" in target or "\r" in target:
            print("agy-at-home browser use: invalid browser name or path", file=sys.stderr)
            return 2
        resolved = shutil.which(os.path.expanduser(target))
        if not resolved:
            print(f"agy-at-home browser use: {target!r} not found on PATH or as an executable", file=sys.stderr)
            return 1
        config.set_config_value("AGY_AT_HOME_BROWSER", target)
        print(f"Set AGY_AT_HOME_BROWSER={target} ({resolved})")
        return _switch_running_browser(resolved, restart=not no_restart)

    if sub == "reset":
        if rest:
            print("usage: agy-at-home browser reset [--no-restart]", file=sys.stderr)
            return 2
        config.unset_config_value("AGY_AT_HOME_BROWSER")
        detected = bridge.browser_binary()
        if detected:
            print(f"Cleared AGY_AT_HOME_BROWSER (back to auto-detect: {detected}).")
        else:
            print("Cleared AGY_AT_HOME_BROWSER (back to auto-detect; no browser found on PATH).")
            return 0
        return _switch_running_browser(detected, restart=not no_restart)

    if sub == "open":
        if len(rest) > 1:
            print("usage: agy-at-home browser open [URL]", file=sys.stderr)
            return 2
        url = rest[0] if rest else "https://gemini.google.com"
        try:
            bridge.ensure_browser(interactive=True)
        except Exception as e:
            print(f"agy-at-home browser open: {e}", file=sys.stderr)
            return 1
        cmd = [*config.AGENT_BROWSER, "--session", "agyh-open", "--cdp", str(_cdp_port()), "tab", "new", url]
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=bridge._env())
        except (OSError, subprocess.SubprocessError) as e:
            print(f"agy-at-home browser open: failed to run agent-browser: {e}", file=sys.stderr)
            return 1
        if r.returncode != 0:
            detail = (r.stderr or r.stdout or "").strip()
            print(f"agy-at-home browser open: failed to open tab ({detail or f'exit {r.returncode}'})", file=sys.stderr)
            return 1
        print(f"Opened {url} in a new tab.")
        return 0

    if sub == "stop":
        if rest:
            print("usage: agy-at-home browser stop", file=sys.stderr)
            return 2
        return _stop_bridge_browser()

    if sub == "restart":
        if rest:
            print("usage: agy-at-home browser restart", file=sys.stderr)
            return 2
        port = _cdp_port()
        profile = bridge.profile_dir()
        running, _ = _cdp_info(port)
        if running:
            rc = _stop_bridge_browser()
            if rc != 0:
                return rc
        try:
            bridge.ensure_browser()
        except Exception as e:
            print(f"agy-at-home browser restart: {e}", file=sys.stderr)
            return 1
        print(f"Bridge browser restarted (port {port}, profile {profile}).")
        return 0

    print(f"unknown browser command {sub!r}; choose show, list, use, reset, open, restart or stop", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- account


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def cmd_account(argv: list[str]) -> int:
    from agy_at_home import bridge

    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []

    if sub == "show":
        if rest:
            print("usage: agy-at-home account show", file=sys.stderr)
            return 2
        configured, src = _effective_setting("AGY_AT_HOME_ACCOUNT", "")
        if configured:
            print(f"Configured: {configured} ({src})")
        else:
            print("Configured: (browser default)")
        if _cdp_info()[0]:
            try:
                detected = bridge.detect_signed_in_account()
            except Exception:
                detected = None
            # Read from the browser's active tab only (no new tab): it may not be a Gemini page.
            print(f"Signed in:  {detected or '(not detected: the active tab is not a signed-in Gemini page)'}")
        else:
            print("Signed in:  (browser not running)")
        return 0

    if sub == "use":
        if len(rest) != 1:
            print("usage: agy-at-home account use EMAIL", file=sys.stderr)
            return 2
        email = rest[0].strip()
        if not _EMAIL_RE.fullmatch(email):
            print(f"agy-at-home account use: invalid email {email!r}", file=sys.stderr)
            return 2
        verified = False
        if _cdp_info()[0]:
            try:
                res = bridge.probe_account(account=email)
                verified = True
                shown = res.get("account") or email
            except Exception as e:
                print(f"agy-at-home account use: verification failed: {e}", file=sys.stderr)
                return 1
        else:
            shown = email
        config.set_config_value("AGY_AT_HOME_ACCOUNT", email)
        if verified:
            print(f"Set AGY_AT_HOME_ACCOUNT={email} (verified in browser as {shown}).")
        else:
            print(f"Set AGY_AT_HOME_ACCOUNT={email} (browser not running; not verified live).")
        return 0

    if sub == "reset":
        if rest:
            print("usage: agy-at-home account reset", file=sys.stderr)
            return 2
        config.unset_config_value("AGY_AT_HOME_ACCOUNT")
        print("Cleared AGY_AT_HOME_ACCOUNT (using browser default account).")
        return 0

    print(f"unknown account command {sub!r}; choose show, use or reset", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- model


_MODEL_LABELS = {"best": "Neon on a paid plan, Auto otherwise; checked every chat"}


def cmd_model(argv: list[str]) -> int:
    from agy_at_home import bridge

    allowed = tuple(config.VALID_MODELS)
    if not argv:
        current, src = _effective_setting("AGY_AT_HOME_MODEL", config.DEFAULT_MODEL)
        print(f"Current model: {current} ({src})")
        if current == "best":
            acct = (os.environ.get("AGY_AT_HOME_ACCOUNT") or "").strip()
            plan = bridge.known_plan(acct) if acct else None
            if plan:
                print(f"  {acct}: {'paid plan, so Neon' if plan == 'paid' else 'no paid plan, so Auto'}")
        print("Allowed values:")
        for m in allowed:
            label = _MODEL_LABELS.get(m) or bridge.MODELS.get(m, "")
            mark = "*" if m == current else " "
            suffix = f"  ({label})" if label else ""
            print(f"  {mark} {m}{suffix}")
        return 0

    if len(argv) != 1:
        print(f"usage: agy-at-home model [{'|'.join(allowed)}]", file=sys.stderr)
        return 2

    choice = argv[0].strip().lower()
    if choice not in allowed:
        print(
            f"agy-at-home model: unknown model {choice!r}; choose one of: {', '.join(allowed)}",
            file=sys.stderr,
        )
        return 2
    config.set_config_value("AGY_AT_HOME_MODEL", choice)
    label = _MODEL_LABELS.get(choice) or bridge.MODELS.get(choice, "")
    suffix = f" ({label})" if label else ""
    print(f"Set AGY_AT_HOME_MODEL={choice}{suffix}")
    return 0


# ---------------------------------------------------------------- connector


def cmd_connector(argv: list[str]) -> int:
    sub = argv[0] if argv else "show"
    rest = argv[1:] if argv else []

    if sub == "show":
        if rest:
            print("usage: agy-at-home connector [show | name NEW]", file=sys.stderr)
            return 2
        name, _ = _effective_setting("AGY_AT_HOME_CONNECTOR", "AGY at Home")
        srv = config.server_install()
        state = setup.load_state()
        answers = state.get("answers") or {}
        pub = (srv.get("env", {}).get("PUBLIC_URL") or answers.get("public_url") or "").rstrip("/")
        mcp_url = f"{pub}/mcp" if pub else "(not configured — run: agy-at-home setup)"
        acct, _ = _effective_setting("AGY_AT_HOME_ACCOUNT", "")
        if not acct:
            acct = str(answers.get("account") or "(your Google account)")
        url_prefix = str(answers.get("url_prefix") or setup.DEFAULT_URL_PREFIX)

        print(f"Connector name: {name}")
        print(f"MCP Server URL: {mcp_url}")
        print("Passphrase:     run `agy-at-home server passphrase` to view")
        print()
        print(
            setup.format_connector_box(
                account=acct,
                url_prefix=url_prefix,
                mcp_url=mcp_url,
                passphrase="(run: agy-at-home server passphrase)",
                connector_name=name,
                opened_in_browser=False,
                copied_to_clipboard=False,
            )
        )
        return 0

    if sub == "name":
        if not rest:
            print("usage: agy-at-home connector name NEW", file=sys.stderr)
            return 2
        new_name = " ".join(rest).strip()
        if not new_name or "\n" in new_name or "\r" in new_name:
            print("agy-at-home connector name: invalid connector name", file=sys.stderr)
            return 2
        config.set_config_value("AGY_AT_HOME_CONNECTOR", new_name)
        print(f"Set AGY_AT_HOME_CONNECTOR={new_name}")
        print(
            "Note: rename the custom app to the same name in Gemini "
            "(Customize -> Connectors -> Custom apps) so the @ menu matches."
        )
        return 0

    print(f"unknown connector command {sub!r}; choose show or name", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- tunnel


def _tailscale_up(ts: str, public_url: str) -> int:
    """Bring Tailscale up without ever asking for a sudo password.

    In a terminal, `tailscale up` may print a login link and wait for the login (that's fine: the user
    is there). Without one (an agent), it never waits for a login: it prints the link and returns 1."""
    backend, dns = setup._tailscale_raw_status(ts)
    if backend == "Running" and dns:
        print(f"Tailscale is Running ({dns}).")
        return 0
    interactive = sys.stdin.isatty() and os.environ.get("AGY_AT_HOME_AGENT", "") != "1"
    me = system.current_user()
    if backend == "NeedsLogin" and not interactive:
        url = setup._tailscale_auth_url(ts)
        print("Tailscale needs a login. Tell the user: run `tailscale up` in your own terminal"
              + (f" or open {url}" if url else "") + " and sign in.", file=sys.stderr)
        return 1
    if interactive:
        rc, out = system.run_streamed([ts, "up"])
    else:
        try:
            r = subprocess.run([ts, "up", "--timeout=30s"], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=40)
            rc, out = r.returncode, (r.stdout or "") + (r.stderr or "")
        except subprocess.TimeoutExpired:
            rc, out = 1, "timed out"
    if rc != 0:
        if "access denied" in out.lower():
            print("Tailscale refused: this user may not manage it. Tell the user to run in their own terminal:\n"
                  f"  sudo tailscale set --operator={shlex.quote(me)}\n"
                  "then run `agy-at-home tunnel up` again.", file=sys.stderr)
        else:
            print(f"agy-at-home tunnel up: tailscale up failed (exit {rc}): {out.strip()[-500:]}", file=sys.stderr)
        return 1
    backend, dns = setup._poll_tailscale_running(ts)
    if backend == "Running":
        print(f"Tailscale is Running ({dns or public_url}).")
        return 0
    print(f"Tailscale state: {backend or 'unknown'}", file=sys.stderr)
    return 1


def cmd_tunnel(argv: list[str]) -> int:
    sub = argv[0] if argv else "status"
    rest = argv[1:] if argv else []

    if sub == "status":
        if rest:
            print("usage: agy-at-home tunnel status", file=sys.stderr)
            return 2
        info = _tunnel_info()
        print(f"Tunnel type: {info['type']}")
        print(f"Public URL:  {info['public_url'] or '(not configured)'}")
        print(f"State:       {info['state']}")
        if info["type"] == "tailscale":
            fp = info["funnel_present"]
            if fp is True:
                ports = ", ".join(str(p) for p in info.get("funnel_ports") or [])
                print(f"Funnel:      present (port {info['port']} -> HTTPS {ports})")
            elif fp is False:
                print(f"Funnel:      missing (no Funnel mapping for port {info['port']})")
            else:
                print("Funnel:      unknown (could not read tailscale serve status without sudo)")
        return 0

    if sub == "url":
        if rest:
            print("usage: agy-at-home tunnel url", file=sys.stderr)
            return 2
        info = _tunnel_info()
        if not info["public_url"]:
            print("agy-at-home tunnel url: public URL is not configured", file=sys.stderr)
            return 1
        print(info["public_url"])
        return 0

    if sub == "up":
        if rest:
            print("usage: agy-at-home tunnel up", file=sys.stderr)
            return 2
        info = _tunnel_info()
        t_type = info["type"]
        if t_type == "tailscale":
            ts = shutil.which("tailscale")
            if not ts:
                print("agy-at-home tunnel up: tailscale is not installed", file=sys.stderr)
                return 1
            if not setup._tailscaled_active():
                print(
                    "tailscaled is not running. Start it with:\n"
                    "  sudo systemctl enable --now tailscaled\n"
                    "Then run `agy-at-home tunnel up` again.",
                    file=sys.stderr,
                )
                return 1
            return _tailscale_up(ts, info["public_url"])
        if t_type == "cloudflare":
            unit = info["tunnel_unit"] or _tunnel_unit_name(config.server_install()["unit"])
            subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True)
            return subprocess.run(["systemctl", "--user", "restart", unit]).returncode
        print(
            f"agy-at-home tunnel up: no managed tunnel to start (type: {t_type}). "
            "Run `agy-at-home setup --from access_url` to configure one.",
            file=sys.stderr,
        )
        return 1

    print(f"unknown tunnel command {sub!r}; choose status, up or url", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- config


def print_config(client: str) -> int:
    cmd = _self_path()
    t3 = {
        "agy-at-home": {
            "driver": "acpRegistry",
            "displayName": "AGY at Home",
            "enabled": True,
            "config": {"source": "local", "commandPath": cmd, "commandArgs": ["acp"]},
        }
    }
    zed = {
        "AGY at Home": {
            "type": "custom",
            "command": cmd,
            "args": ["acp"],
            "env": {},
        }
    }
    blocks = {
        "t3": ('T3 Code: add under "providerInstances" in ~/.t3/userdata/settings.json, then restart T3 Code', t3),
        "zed": ('Zed: add under "agent_servers" in ~/.config/zed/settings.json', zed),
    }
    if client not in (*blocks, "all"):
        print(f"unknown client {client!r}; choose t3, zed or all", file=sys.stderr)
        return 2
    for name, (title, obj) in blocks.items():
        if client in (name, "all"):
            body = json.dumps(obj, indent=2)
            print(f"{title}:\n\n{body[2:-2]}\n")
    if client == "all":
        print(f"Any other ACP client: run {cmd} acp over stdio.")
    return 0


def cmd_config(argv: list[str]) -> int:
    subcommands = ("set", "get", "unset", "list", "path", "edit")
    if not argv or argv[0] not in subcommands:
        return print_config(argv[0] if argv else "all")
    sub, rest = argv[0], argv[1:]

    if sub == "set":
        if len(rest) != 2:
            print("usage: agy-at-home config set KEY VALUE", file=sys.stderr)
            return 2
        key, value = rest
        if not config.valid_config_key(key):
            print(f"agy-at-home config: invalid key {key!r} (must match AGY_AT_HOME_*)", file=sys.stderr)
            return 2
        if "\n" in value or "\r" in value:
            print("agy-at-home config: value cannot contain newlines", file=sys.stderr)
            return 2
        config.set_config_value(key, value)
        print(f"{key}={value}")
        return 0

    if sub == "get":
        if len(rest) != 1:
            print("usage: agy-at-home config get KEY", file=sys.stderr)
            return 2
        key = rest[0]
        if not config.valid_config_key(key):
            print(f"agy-at-home config: invalid key {key!r} (must match AGY_AT_HOME_*)", file=sys.stderr)
            return 2
        entries = config.read_env_file(config.CONFIG)
        if key not in entries:
            return 1
        print(entries[key])
        return 0

    if sub == "unset":
        if len(rest) != 1:
            print("usage: agy-at-home config unset KEY", file=sys.stderr)
            return 2
        key = rest[0]
        if not config.valid_config_key(key):
            print(f"agy-at-home config: invalid key {key!r} (must match AGY_AT_HOME_*)", file=sys.stderr)
            return 2
        removed = config.unset_config_value(key)
        if removed:
            print(f"Unset {key}")
        else:
            print(f"{key} was not set in {config.CONFIG}")
        return 0

    if sub == "path":
        if rest:
            print("usage: agy-at-home config path", file=sys.stderr)
            return 2
        print(str(config.CONFIG))
        return 0

    if sub == "edit":
        if rest:
            print("usage: agy-at-home config edit", file=sys.stderr)
            return 2
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR")
        if not editor:
            editor = shutil.which("nano") or shutil.which("vi")
        if not editor:
            print("agy-at-home config edit: no editor found (set $EDITOR)", file=sys.stderr)
            return 1
        config.private_dir(config.CONFIG.parent)
        return _run_foreground([*shlex.split(editor), str(config.CONFIG)])

    # sub == "list"
    if rest:
        print("usage: agy-at-home config list", file=sys.stderr)
        return 2
    entries = config.read_env_file(config.CONFIG)
    seen: set[str] = set()
    for key, default in config.DOCUMENTED_KEYS:
        seen.add(key)
        val, src = _effective_setting(key, default)
        print(f"{key}={val}  ({src})")
    for key in sorted(k for k in entries if config.valid_config_key(k) and k not in seen):
        val, src = _effective_setting(key, "")
        print(f"{key}={val}  ({src})")
    return 0


# ---------------------------------------------------------------- server


def cmd_server(argv: list[str]) -> int:
    if not argv:
        print("usage: agy-at-home server status|start|stop|restart|logs|passphrase [NEW]", file=sys.stderr)
        return 2
    sub, rest = argv[0], argv[1:]
    info = config.server_install()
    unit = info["unit"]
    tunnel = _tunnel_unit_name(unit)
    units = [unit] + (
        [tunnel]
        if subprocess.run(["systemctl", "--user", "cat", tunnel], capture_output=True).returncode == 0
        else []
    )
    if sub == "status":
        return subprocess.run(["systemctl", "--user", "status", "--no-pager", *units, *rest]).returncode
    if sub == "start":
        subprocess.run(["systemctl", "--user", "reset-failed", *units], capture_output=True)
        return subprocess.run(["systemctl", "--user", "enable", "--now", *units]).returncode
    if sub == "stop":
        return subprocess.run(["systemctl", "--user", "disable", "--now", *units]).returncode
    if sub == "restart":
        subprocess.run(["systemctl", "--user", "reset-failed", *units], capture_output=True)
        return subprocess.run(["systemctl", "--user", "restart", *units]).returncode
    if sub == "logs":
        args = [a for u in units for a in ("-u", u)]
        return subprocess.run(["journalctl", "--user", *args, "-n", "60", "--no-pager", *rest]).returncode
    if sub == "passphrase":
        state_dir = config.server_state_dir(info)
        pfile = state_dir / "passphrase"
        if rest:
            new_pass = rest[0]
            state_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(pfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
                os.write(fd, new_pass.encode("utf-8"))
            finally:
                os.close(fd)
            return subprocess.run(["systemctl", "--user", "restart", unit]).returncode
        try:
            print(pfile.read_text().strip())
            return 0
        except OSError as e:
            print(f"agy-at-home server: can't read {pfile}: {e}", file=sys.stderr)
            return 1
    print(f"unknown server command {sub!r}; choose status, start, stop, restart, logs or passphrase", file=sys.stderr)
    return 2


# ---------------------------------------------------------------- logs


def _run_foreground(cmd: list[str]) -> int:
    """Run a program attached to the terminal (an editor, `journalctl -f`, `tail -f`).
    Ctrl-C ends it quietly (exit 130); a missing program is a one-line error (exit 1)."""
    try:
        return subprocess.run(cmd).returncode
    except KeyboardInterrupt:
        print()
        return 130
    except OSError as e:
        print(f"agy-at-home: could not run {cmd[0]}: {e.strerror or e}", file=sys.stderr)
        return 1


def cmd_logs(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="agy-at-home logs", add_help=False)
    p.add_argument("target", nargs="?", default="server", choices=("server", "browser", "setup"))
    p.add_argument("-n", "--lines", type=int, default=60)
    p.add_argument("-f", "--follow", action="store_true")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    if args.lines < 0:
        print("agy-at-home logs: -n must be non-negative", file=sys.stderr)
        return 2

    if args.target == "server":
        info = config.server_install()
        unit = info["unit"]
        cmd = ["journalctl", "--user", "-u", unit, "-n", str(args.lines)]
        if args.follow:
            cmd.append("-f")
        else:
            cmd.append("--no-pager")
        return _run_foreground(cmd)

    if args.target == "browser":
        from agy_at_home import bridge

        log_path = bridge.BROWSER_LOG
        if not log_path.exists():
            print(f"No browser log found at {log_path}", file=sys.stderr)
            return 1
        if args.follow:
            return _run_foreground(["tail", "-n", str(args.lines), "-f", str(log_path)])
        for line in _tail_lines(log_path, args.lines):
            print(line)
        return 0

    # args.target == "setup"
    candidates = [
        config.CACHE_DIR / "tailscale-up.log",
        config.CACHE_DIR / "tailscale-funnel.log",
    ]
    existing = [path for path in candidates if path.exists()]
    if not existing:
        print(f"No setup tunnel logs found in {config.CACHE_DIR}", file=sys.stderr)
        return 1
    if args.follow:
        return _run_foreground(["tail", "-n", str(args.lines), "-f", *[str(x) for x in existing]])
    for i, path in enumerate(existing):
        if len(existing) > 1:
            if i:
                print()
            print(f"==> {path.name} <==")
        for line in _tail_lines(path, args.lines):
            print(line)
    return 0


# ---------------------------------------------------------------- completion


_COMPLETION_SUBCOMMANDS: dict[str, tuple[str, ...]] = {
    "setup": ("--agent", "--status", "--json", "--from", "--restart", "--yes", "--tunnel", "--account", "--port"),
    "status": ("--json",),
    "doctor": ("--live",),
    "ask": ("-C", "-m", "--model", "-c", "--continue", "--chat", "--window", "--timeout", "--account", "-q", "--quiet"),
    "acp": (),
    "bridge": ("-C", "--model", "--task", "--new", "--window", "--timeout", "--account", "--probe", "--print-prompt", "--inbox-only"),
    "config": ("t3", "zed", "all", "set", "get", "unset", "list", "path", "edit"),
    "browser": ("show", "list", "use", "reset", "open", "restart", "stop", "--no-restart"),
    "account": ("show", "use", "reset"),
    "model": config.VALID_MODELS,
    "connector": ("show", "name"),
    "server": ("status", "start", "stop", "restart", "logs", "passphrase"),
    "tunnel": ("status", "up", "url"),
    "logs": ("server", "browser", "setup", "-n", "--lines", "-f", "--follow"),
    "update": ("--check", "--to", "--main", "--force", "--yes", "--agent"),
    "completion": ("bash", "zsh", "fish"),
    "version": ("--check",),
    "uninstall": ("--yes", "-y", "--keep-config"),
    "help": (),
}


def _bash_completion(commands: list[str]) -> str:
    top = " ".join(commands)
    cases = []
    for cmd in commands:
        subs = list(_COMPLETION_SUBCOMMANDS.get(cmd, ()))
        if cmd == "help":
            subs = [c for c in commands if c != "help"]
        if subs:
            cases.append(f'        {cmd}) COMPREPLY=( $(compgen -W "{" ".join(subs)}" -- "$cur") ); return 0 ;;')
    case_block = "\n".join(cases)
    return f"""# bash completion for agy-at-home
_agy_at_home_completions() {{
    local cur prev cmd
    COMPREPLY=()
    cur="${{COMP_WORDS[COMP_CWORD]}}"
    if [[ $COMP_CWORD -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "{top}" -- "$cur") )
        return 0
    fi
    cmd="${{COMP_WORDS[1]}}"
    case "$cmd" in
{case_block}
    esac
}}
complete -F _agy_at_home_completions agy-at-home
"""


def _zsh_completion(commands: list[str]) -> str:
    top_items = " ".join(f"'{c}'" for c in commands)
    cases = []
    for cmd in commands:
        subs = list(_COMPLETION_SUBCOMMANDS.get(cmd, ()))
        if cmd == "help":
            subs = [c for c in commands if c != "help"]
        if subs:
            sub_str = " ".join(f"'{s}'" for s in subs)
            cases.append(f"            {cmd}) compadd -- {sub_str} ;;")
    case_block = "\n".join(cases)
    return f"""#compdef agy-at-home
_agy_at_home() {{
    local -a commands
    commands=({top_items})
    if (( CURRENT == 2 )); then
        compadd -- $commands
        return
    fi
    case "$words[2]" in
{case_block}
    esac
}}
compdef _agy_at_home agy-at-home
"""


def _fish_completion(commands: list[str]) -> str:
    lines = ["# fish completion for agy-at-home"]
    for cmd in commands:
        lines.append(f"complete -c agy-at-home -n '__fish_use_subcommand' -a '{cmd}'")
    for cmd in commands:
        subs = list(_COMPLETION_SUBCOMMANDS.get(cmd, ()))
        if cmd == "help":
            subs = [c for c in commands if c != "help"]
        for s in subs:
            if s.startswith("--"):
                lines.append(f"complete -c agy-at-home -n '__fish_seen_subcommand_from {cmd}' -l '{s[2:]}'")
            elif s.startswith("-") and len(s) == 2:
                lines.append(f"complete -c agy-at-home -n '__fish_seen_subcommand_from {cmd}' -s '{s[1:]}'")
            else:
                lines.append(f"complete -c agy-at-home -n '__fish_seen_subcommand_from {cmd}' -a '{s}'")
    return "\n".join(lines) + "\n"


def cmd_completion(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in ("bash", "zsh", "fish"):
        print("usage: agy-at-home completion bash|zsh|fish", file=sys.stderr)
        return 2
    shell = argv[0]
    commands = list(_COMPLETION_SUBCOMMANDS.keys())
    if shell == "bash":
        sys.stdout.write(_bash_completion(commands))
    elif shell == "zsh":
        sys.stdout.write(_zsh_completion(commands))
    else:
        sys.stdout.write(_fish_completion(commands))
    return 0


# ---------------------------------------------------------------- version


def cmd_version(argv: list[str]) -> int:
    if not argv:
        print(f"agy-at-home {VERSION}")
        return 0
    if argv == ["--check"]:
        try:
            from agy_at_home import update
        except ImportError:
            print("agy-at-home version --check: update module is not available", file=sys.stderr)
            return 1
        return int(update.main(["--check"]))
    print("usage: agy-at-home version [--check]", file=sys.stderr)
    return 2
