"""Guided, resumable terminal setup (`agy-at-home setup`)."""

from __future__ import annotations

import argparse
import dataclasses
import datetime
import json
import os
import platform
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from agy_at_home import VERSION, config, doctor, system

STATE_VERSION = 1
DEFAULT_PORT = system.DEFAULT_PORT
DEFAULT_CONNECTOR = "AGY at Home"
DEFAULT_URL_PREFIX = "https://gemini.google.com"
HEALTH_TIMEOUT_SECONDS = 180   # a brand-new tunnel hostname can take a couple of minutes to resolve
POLL_INTERVAL_SECONDS = 2.0
TAILSCALE_UP_TIMEOUT = 30.0
TAILSCALE_UP_POLL = 1.0
AGENT_WAIT_TIMEOUT = 10.0
AGENT_HEALTH_TIMEOUT = 60.0
AGENT_RETRY_HEALTH_TIMEOUT = 20.0   # second public check after bringing Tailscale back up
AGENT_LIVE_TEST_TIMEOUT = 100

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NEEDS_SUDO = 10
EXIT_NEEDS_HUMAN = 11
EXIT_AGENT_ERROR = 12

_PLAIN_MODE = False


class _AgentPause(Exception):
    """Raised in agent mode when setup must stop for sudo (10) or a browser action (11)."""

    def __init__(
        self,
        exit_code: int,
        summary: str,
        tell_user: list[str] | None = None,
        *,
        sudo_cmd: str = "",
    ) -> None:
        super().__init__(summary)
        self.exit_code = exit_code
        self.summary = summary
        self.tell_user = list(tell_user or [])
        self.sudo_cmd = sudo_cmd


def _use_color() -> bool:
    return (not _PLAIN_MODE) and sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _style(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _use_color() else text


def _bold(text: str) -> str:
    return _style(text, "1")


def _green(text: str) -> str:
    return _style(text, "32")


def _red(text: str) -> str:
    return _style(text, "31")


def _yellow(text: str) -> str:
    return _style(text, "33")


def _dim(text: str) -> str:
    return _style(text, "2")


def ok_line(msg: str) -> None:
    prefix = "OK:" if _PLAIN_MODE else _green("✓")
    print(f"  {prefix} {msg}")


def fail_line(msg: str, fix: str = "") -> None:
    prefix = "FAIL:" if _PLAIN_MODE else _red("✗")
    print(f"  {prefix} {msg}")
    for line in fix.splitlines():
        if line:
            print(f"    {line}")


def warn_line(msg: str) -> None:
    prefix = "WARN:" if _PLAIN_MODE else _yellow("!")
    print(f"  {prefix} {msg}")


def _config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / "agy-at-home"
    return Path.home() / ".config" / "agy-at-home"


def config_file_path() -> Path:
    override = os.environ.get("AGY_AT_HOME_CONFIG")
    if override:
        return Path(override).expanduser()
    return _config_dir() / "config"


def setup_state_path() -> Path:
    return _config_dir() / "setup.json"


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def load_state(path: Path | None = None) -> dict[str, Any]:
    target = path or setup_state_path()
    try:
        data = json.loads(target.read_text())
        if isinstance(data, dict) and isinstance(data.get("done"), list) and isinstance(data.get("answers"), dict):
            data.setdefault("version", STATE_VERSION)
            data.setdefault("completed", False)
            # Migrate 0.4 state files: access + public_url -> access_url; only access/public_url -> drop (answers kept).
            done = data["done"]
            if "access" in done or "public_url" in done:
                both = "access" in done and "public_url" in done
                new_done: list[str] = []
                inserted = False
                for name in done:
                    if name in ("access", "public_url"):
                        if both and not inserted and "access_url" not in done:
                            new_done.append("access_url")
                            inserted = True
                    else:
                        new_done.append(name)
                data["done"] = new_done
            return data
    except (OSError, ValueError):
        pass
    return {"version": STATE_VERSION, "done": [], "answers": {}, "completed": False, "updated": _now_iso()}


def save_state(state: dict[str, Any], path: Path | None = None) -> Path:
    target = path or setup_state_path()
    state["version"] = STATE_VERSION
    state["updated"] = _now_iso()
    config.write_private(target, json.dumps(state, indent=2) + "\n")
    return target


def _format_done_range(indices: list[int]) -> str:
    if not indices:
        return ""
    nums = sorted(set(indices))
    if len(nums) == 1:
        return f"step {nums[0]} done"
    ranges: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            ranges.append(f"{start}-{prev}" if start != prev else str(start))
            start = prev = n
    ranges.append(f"{start}-{prev}" if start != prev else str(start))
    return f"steps {', '.join(ranges)} done"


def _render_box(lines: list[str]) -> str:
    width = max((len(line) for line in lines), default=0)
    top = "┌" + "─" * (width + 2) + "┐"
    bot = "└" + "─" * (width + 2) + "┘"
    body = [f"│ {line.ljust(width)} │" for line in lines]
    return "\n".join([top, *body, bot])


@dataclasses.dataclass
class SetupContext:
    state: dict[str, Any]
    state_path: Path
    config_path: Path
    yes: bool = False
    agent: bool = False
    poll_interval: float = POLL_INTERVAL_SECONDS
    health_timeout: float = HEALTH_TIMEOUT_SECONDS
    input_fn: Callable[[str], str] = input
    ran_steps: set = dataclasses.field(default_factory=set)   # steps (re)done in this run

    @property
    def answers(self) -> dict[str, Any]:
        return self.state["answers"]

    def save(self) -> None:
        save_state(self.state, self.state_path)

    def ask(self, prompt: str, default: str = "") -> str:
        if self.agent:
            return default
        raw = self.input_fn(prompt).strip()
        return raw if raw else default

    def confirm(self, prompt: str, default: bool = False, safe_for_yes: bool = True) -> bool:
        if self.agent:
            return default if safe_for_yes else False
        if self.yes and safe_for_yes:
            return default
        suffix = "[Y/n]" if default else "[y/N]"
        raw = self.input_fn(f"{prompt} {suffix} ").strip().lower()
        if not raw:
            return default
        return raw in ("y", "yes")

    def wait_enter(self, prompt: str = "Press Enter to continue...") -> None:
        if self.agent:
            raise RuntimeError("cannot wait for interactive input in agent mode")
        self.input_fn(prompt)


def _agent_redactor() -> Callable[[str], str]:
    """Line filter for agent mode: drops any line that shows the server passphrase, even when an
    older server/install.sh that ignores AGY_AT_HOME_AGENT prints it."""
    def redact(line: str) -> str:
        try:
            secret = (config.server_state_dir() / "passphrase").read_text().strip()
        except (OSError, ValueError):
            secret = ""
        if line.lstrip().lower().startswith("passphrase") or (secret and secret in line):
            return "Passphrase: hidden (run 'agy-at-home server passphrase' in your own terminal to see it)\n"
        return line
    return redact


def _run_sudo(
    ctx: SetupContext | None,
    cmd: list[str],
    *,
    reason: str,
    confirm_fn: Callable[[str], bool] | None = None,
) -> int:
    if ctx is not None and ctx.agent:
        return system.run_sudo(cmd, reason=reason, confirm_fn=confirm_fn, noninteractive=True)
    return system.run_sudo(cmd, reason=reason, confirm_fn=confirm_fn)


@dataclasses.dataclass
class Step:
    name: str
    title: str
    check: Callable[[SetupContext], tuple[bool, str]]
    run: Callable[[SetupContext], None]


# ---------------------------------------------------------------------------
# Step 1: Requirements
# ---------------------------------------------------------------------------

def _is_headless() -> bool:
    return sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY") or os.environ.get("AGY_AT_HOME_DISPLAY")
    )


def _detect_pkg_manager() -> str:
    if shutil.which("apt-get") or shutil.which("apt"):
        return "apt"
    if shutil.which("dnf"):
        return "dnf"
    if shutil.which("pacman"):
        return "pacman"
    if shutil.which("zypper"):
        return "zypper"
    return "other"


def _apt_nodejs_candidate_major() -> int | None:
    if not shutil.which("apt-cache"):
        return None
    try:
        r = subprocess.run(["apt-cache", "policy", "nodejs"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"Candidate:\s*(?:\d+:)?(\d+)\.", r.stdout)
    return int(m.group(1)) if m else None


def _npm_prefix_writable() -> bool:
    npm = shutil.which("npm")
    if not npm:
        return False
    try:
        r = subprocess.run([npm, "prefix", "-g"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    if r.returncode != 0 or not r.stdout.strip():
        return False
    prefix = Path(r.stdout.strip())
    if not os.access(prefix, os.W_OK):
        return False
    nm = prefix / "lib" / "node_modules"
    if nm.exists() and not os.access(nm, os.W_OK):
        return False
    bindir = prefix / "bin"
    if bindir.exists() and not os.access(bindir, os.W_OK):
        return False
    return True


def _is_snap_browser(binary: str | None) -> bool:
    if not binary:
        return False
    if "/snap/" in binary:
        return True
    try:
        resolved = os.path.realpath(binary)
        if "/snap/" in resolved:
            return True
    except OSError:
        pass
    return False


def _check_node() -> tuple[bool, str]:
    node = shutil.which("node")
    if not node:
        return False, "node not found (need Node.js 18+)"
    try:
        out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"node failed: {e}"
    m = re.match(r"v?(\d+)\.", out)
    if not m or int(m.group(1)) < 18:
        return False, f"node {out or '?'} is too old (need 18+)"
    if not shutil.which("npm") and not shutil.which(config.AGENT_BROWSER[0]):
        return False, f"node {out} found, but npm is missing"
    return True, f"node {out} ({node})"


def _check_uv() -> tuple[bool, str]:
    uv = shutil.which("uv")
    if not uv:
        candidate = Path.home() / ".local" / "bin" / "uv"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            uv = str(candidate)
    if not uv:
        return False, "uv not found"
    try:
        out = subprocess.run([uv, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    return True, f"{out or 'uv'} ({uv})"


def _check_bwrap() -> tuple[bool, str]:
    bw = shutil.which("bwrap")
    if not bw:
        return False, "bubblewrap (bwrap) not found"
    return True, f"bubblewrap ({bw})"


def _check_systemd_user() -> tuple[bool, str]:
    sc = shutil.which("systemctl")
    if not sc:
        return False, "systemctl not found (Linux with systemd is required)"
    try:
        r = subprocess.run([sc, "--user", "show-environment"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"systemd user session check failed: {e}"
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip().splitlines()[0] if (r.stderr or r.stdout).strip() else "unavailable"
        return False, f"systemd user session not active ({detail})"
    return True, "systemd user session active"


def _check_agent_browser() -> tuple[bool, str]:
    ab = shutil.which(config.AGENT_BROWSER[0])
    if not ab:
        return False, f"{config.AGENT_BROWSER[0]} not found on PATH"
    try:
        ver = subprocess.run([ab, "--version"], capture_output=True, text=True, timeout=15).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        ver = ""
    return True, f"agent-browser {ver} ({ab})" if ver else f"agent-browser ({ab})"


def _check_browser() -> tuple[bool, str]:
    code, body = doctor._get(f"http://127.0.0.1:{config.CDP_PORT}/json/version", timeout=2)
    if code == 200:
        try:
            name = json.loads(body).get("Browser", "browser")
        except ValueError:
            name = "browser"
        return True, f"Browser: attached to a browser already listening on port {config.CDP_PORT} ({name})"
    binary = doctor._browser_binary()
    if not binary:
        configured = (os.environ.get("AGY_AT_HOME_BROWSER") or "").strip()
        if configured:
            return False, f"configured browser {configured!r} (AGY_AT_HOME_BROWSER) was not found"
        return False, "no Chromium-based browser found (Chrome, Chromium, Brave, Edge, or Vivaldi)"
    from agy_at_home import bridge
    others = [p for p in bridge.installed_browsers() if os.path.realpath(p) != os.path.realpath(binary)]
    msg = f"Browser: {binary}"
    if others:
        names = ", ".join(Path(p).name for p in others)
        msg += f"\n    Other browsers installed ({names}); to pick another: agy-at-home config set AGY_AT_HOME_BROWSER <name>"
    return True, msg


def _check_xvfb() -> tuple[bool, str]:
    xv = shutil.which("Xvfb") or shutil.which("xvfb-run")
    if not xv:
        return False, "Xvfb not found (needed for headless browser)"
    return True, f"Xvfb ({xv})"


def _collect_requirements() -> list[tuple[str, bool, str, bool, str]]:
    """Return list of (id, ok, detail, is_blocker, manual_hint)."""
    py_ok = sys.version_info >= (3, 10)
    py_ver = sys.version.split()[0]
    py_hint = "Install Python 3.10+ using your distribution's package manager or pyenv, then rerun setup."

    sd_ok, sd_msg = _check_systemd_user()
    sd_hint = (
        "AGY at Home requires a Linux systemd user session (XDG_RUNTIME_DIR set, user bus running). "
        "Log in via SSH or a normal login shell (not `su` or `sudo`)."
    )

    node_ok, node_msg = _check_node()
    ab_ok, ab_msg = _check_agent_browser()
    uv_ok, uv_msg = _check_uv()
    bw_ok, bw_msg = _check_bwrap()
    br_ok, br_msg = _check_browser()

    items: list[tuple[str, bool, str, bool, str]] = [
        ("python", py_ok, f"python {py_ver}" if py_ok else f"python {py_ver} (need 3.10+)", True, py_hint),
        ("systemd", sd_ok, sd_msg, True, sd_hint),
        ("node", node_ok, node_msg, False, "install Node.js 18+ and npm"),
        ("agent-browser", ab_ok, ab_msg, False, "npm install -g agent-browser"),
        ("uv", uv_ok, uv_msg, False, "curl -LsSf https://astral.sh/uv/install.sh | sh"),
        ("bubblewrap", bw_ok, bw_msg, False, "install bubblewrap via your package manager"),
        ("browser", br_ok, br_msg, False, "install Google Chrome or Chromium (or set AGY_AT_HOME_BROWSER)"),
    ]
    if _is_headless():
        xv_ok, xv_msg = _check_xvfb()
        items.append(("xvfb", xv_ok, xv_msg, False, "install Xvfb (xvfb / xorg-x11-server-Xvfb / xorg-server-xvfb)"))
    return items


def check_requirements(ctx: SetupContext) -> tuple[bool, str]:
    items = _collect_requirements()
    missing = [name for name, ok, *_ in items if not ok]
    if missing:
        return False, f"missing: {', '.join(missing)}"
    return True, "all requirements met"


def _ensure_snap_profile_config(ctx: SetupContext) -> None:
    """Snap Chromium cannot access dotfiles under ~/.config; save ~/agy-at-home-browser."""
    if os.environ.get("AGY_AT_HOME_BROWSER_PROFILE"):
        return
    conf = config.read_env_file(ctx.config_path)
    if conf.get("AGY_AT_HOME_BROWSER_PROFILE"):
        return
    config.set_config_value("AGY_AT_HOME_BROWSER_PROFILE", "~/agy-at-home-browser", path=ctx.config_path)
    ok_line("Saved AGY_AT_HOME_BROWSER_PROFILE=~/agy-at-home-browser (for snap/arm64 Chromium)")


@dataclasses.dataclass
class _InstallAction:
    display: str
    uses_sudo: bool
    run: Callable[[], int]
    shell_cmd: str = ""


def _build_install_actions(ctx: SetupContext, missing: set[str], pm: str) -> tuple[list[_InstallAction], list[str]]:
    """Return (auto_actions, manual_lines) for the missing non-blocker requirements."""
    actions: list[_InstallAction] = []
    manual: list[str] = []

    arch = platform.machine().lower()
    is_x86_64 = arch in ("x86_64", "amd64")
    need_nodesource = (
        pm == "apt"
        and "node" in missing
        and ((_apt_nodejs_candidate_major() or 0) < 18)
    )
    need_chrome_deb = pm == "apt" and "browser" in missing and is_x86_64
    need_curl = not shutil.which("curl") and ("uv" in missing or need_nodesource or need_chrome_deb)

    sys_pkgs: list[str] = []
    if need_curl:
        sys_pkgs.append("curl")
    if "bubblewrap" in missing:
        sys_pkgs.append("bubblewrap")
    if "xvfb" in missing:
        xv_pkg = {"apt": "xvfb", "dnf": "xorg-x11-server-Xvfb", "pacman": "xorg-server-xvfb", "zypper": "xvfb-run"}.get(pm)
        if xv_pkg:
            sys_pkgs.append(xv_pkg)
    if "node" in missing and not need_nodesource:
        sys_pkgs.extend(["nodejs", "npm"])
    if "browser" in missing and not need_chrome_deb:
        if pm in ("apt", "dnf", "pacman", "zypper"):
            sys_pkgs.append("chromium")

    if pm == "apt":
        if sys_pkgs or need_nodesource or need_chrome_deb:
            actions.append(_InstallAction(
                display="sudo apt-get update",
                uses_sudo=True,
                run=lambda: _run_sudo(ctx, ["apt-get", "update"], reason="refresh apt package lists"),
                shell_cmd="sudo apt-get update",
            ))
        if need_nodesource:
            # Ensure curl is installed before downloading NodeSource if missing.
            if need_curl:
                actions.append(_InstallAction(
                    display="sudo apt-get install -y curl",
                    uses_sudo=True,
                    run=lambda: _run_sudo(ctx, ["apt-get", "install", "-y", "curl"], reason="install curl"),
                    shell_cmd="sudo apt-get install -y curl",
                ))
                sys_pkgs = [p for p in sys_pkgs if p != "curl"]

            def _run_nodesource() -> int:
                with tempfile.TemporaryDirectory(prefix="agy-nodesource-") as td:
                    script = Path(td) / "setup_22.x"
                    dl = _curl_run(["curl", "-fsSL", "https://deb.nodesource.com/setup_22.x", "-o", str(script)])
                    if dl.returncode != 0:
                        return dl.returncode
                    return _run_sudo(ctx, ["bash", str(script)], reason="add NodeSource 22.x apt repository")

            actions.append(_InstallAction(
                display="curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -",
                uses_sudo=True,
                run=_run_nodesource,
                shell_cmd="curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -",
            ))
            sys_pkgs.append("nodejs")

        if sys_pkgs:
            pkgs_copy = list(dict.fromkeys(sys_pkgs))
            save_arm_profile = "browser" in missing and not is_x86_64

            def _run_apt_pkgs(pkgs: list[str] = pkgs_copy, arm_prof: bool = save_arm_profile) -> int:
                rc = _run_sudo(ctx, ["apt-get", "install", "-y", *pkgs], reason="install required system packages")
                if rc == 0 and arm_prof:
                    _ensure_snap_profile_config(ctx)
                return rc

            cmd_str = "sudo apt-get install -y " + " ".join(pkgs_copy)
            actions.append(_InstallAction(
                display=cmd_str,
                uses_sudo=True,
                run=_run_apt_pkgs,
                shell_cmd=cmd_str,
            ))

        if need_chrome_deb:
            def _run_chrome_deb() -> int:
                with tempfile.TemporaryDirectory(prefix="agy-chrome-") as td:
                    deb = Path(td) / "google-chrome-stable_current_amd64.deb"
                    dl = _curl_run([
                        "curl", "-fsSL",
                        "https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb",
                        "-o", str(deb),
                    ])
                    if dl.returncode != 0:
                        return dl.returncode
                    os.chmod(td, 0o755)
                    os.chmod(deb, 0o644)
                    return _run_sudo(ctx, ["apt-get", "install", "-y", str(deb)], reason="install Google Chrome")

            actions.append(_InstallAction(
                display="download Google Chrome .deb and run sudo apt-get install -y ./google-chrome-stable_current_amd64.deb",
                uses_sudo=True,
                run=_run_chrome_deb,
                shell_cmd=(
                    'd=$(mktemp -d) && chmod 755 "$d" && '
                    "curl -fsSL https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb "
                    '-o "$d/chrome.deb" && chmod 644 "$d/chrome.deb" && '
                    'sudo apt-get install -y "$d/chrome.deb" && rm -rf "$d"'
                ),
            ))

    elif pm == "dnf" and sys_pkgs:
        pkgs_copy = list(dict.fromkeys(sys_pkgs))
        cmd_str = "sudo dnf install -y " + " ".join(pkgs_copy)
        actions.append(_InstallAction(
            display=cmd_str,
            uses_sudo=True,
            run=lambda pkgs=pkgs_copy: _run_sudo(ctx, ["dnf", "install", "-y", *pkgs], reason="install required system packages"),
            shell_cmd=cmd_str,
        ))

    elif pm == "pacman" and sys_pkgs:
        pkgs_copy = list(dict.fromkeys(sys_pkgs))

        def _run_pacman(pkgs: list[str] = pkgs_copy) -> int:
            rc = _run_sudo(ctx, ["pacman", "-S", "--needed", "--noconfirm", *pkgs], reason="install required system packages")
            if rc != 0:
                fail_line(
                    "pacman could not install the packages.",
                    "If pacman reported a 404 or out-of-date database, run `sudo pacman -Syu` and retry.",
                )
            return rc

        cmd_str = "sudo pacman -S --needed --noconfirm " + " ".join(pkgs_copy)
        actions.append(_InstallAction(
            display=cmd_str,
            uses_sudo=True,
            run=_run_pacman,
            shell_cmd=cmd_str,
        ))

    elif pm == "zypper" and sys_pkgs:
        pkgs_copy = list(dict.fromkeys(sys_pkgs))
        cmd_str = "sudo zypper --non-interactive install " + " ".join(pkgs_copy)
        actions.append(_InstallAction(
            display=cmd_str,
            uses_sudo=True,
            run=lambda pkgs=pkgs_copy: _run_sudo(ctx, ["zypper", "--non-interactive", "install", *pkgs], reason="install required system packages"),
            shell_cmd=cmd_str,
        ))

    elif pm == "other":
        if "node" in missing:
            manual.append("Install Node.js 18+ and npm via your package manager or https://nodejs.org")
        if "bubblewrap" in missing:
            manual.append("Install bubblewrap (bwrap) via your package manager")
        if "browser" in missing:
            manual.append("Install Google Chrome or Chromium (or set AGY_AT_HOME_BROWSER)")
        if "xvfb" in missing:
            manual.append("Install Xvfb via your package manager")
        if need_curl:
            manual.append("Install curl via your package manager")

    if "agent-browser" in missing:
        npm_writable = _npm_prefix_writable() if "node" not in missing else False

        def _run_agent_browser() -> int:
            if _npm_prefix_writable():
                return subprocess.run(["npm", "install", "-g", "agent-browser"]).returncode
            return _run_sudo(ctx, ["npm", "install", "-g", "agent-browser"], reason="install agent-browser globally")

        actions.append(_InstallAction(
            display=("npm install -g agent-browser" if npm_writable else "sudo npm install -g agent-browser (sudo only if npm global prefix isn't writable)"),
            uses_sudo=not npm_writable,
            run=_run_agent_browser,
            shell_cmd=("npm install -g agent-browser" if npm_writable else "sudo npm install -g agent-browser"),
        ))

    if "uv" in missing:
        def _run_uv() -> int:
            with tempfile.TemporaryDirectory(prefix="agy-uv-") as td:
                script = Path(td) / "install.sh"
                dl = _curl_run(["curl", "-LsSf", "https://astral.sh/uv/install.sh", "-o", str(script)])
                if dl.returncode != 0:
                    return dl.returncode
                r = subprocess.run(["sh", str(script)])
            local_bin = str(Path.home() / ".local" / "bin")
            if local_bin not in os.environ.get("PATH", "").split(os.pathsep):
                os.environ["PATH"] = local_bin + os.pathsep + os.environ.get("PATH", "")
            return r.returncode

        actions.append(_InstallAction(
            display="curl -LsSf https://astral.sh/uv/install.sh | sh",
            uses_sudo=False,
            run=_run_uv,
            shell_cmd="curl -LsSf https://astral.sh/uv/install.sh | sh",
        ))

    return actions, manual


def run_requirements(ctx: SetupContext) -> None:
    prev_missing: set[str] | None = None
    prev_had_error = False
    while True:
        items = _collect_requirements()
        blockers: list[tuple[str, str, str]] = []
        missing: set[str] = set()
        for name, ok, detail, is_blocker, hint in items:
            if ok:
                ok_line(detail)
                if name == "browser" and _is_snap_browser(doctor._browser_binary()):
                    _ensure_snap_profile_config(ctx)
            else:
                fail_line(detail, hint if is_blocker else "")
                if is_blocker:
                    blockers.append((name, detail, hint))
                else:
                    missing.add(name)

        if blockers:
            names = ", ".join(b[0] for b in blockers)
            raise RuntimeError(f"cannot continue until resolved: {names}")

        if not missing:
            return

        if prev_missing is not None and (prev_had_error or not (missing < prev_missing)):
            if ctx.agent or not ctx.confirm("Check again?", default=True, safe_for_yes=False):
                raise RuntimeError(f"missing requirements: {', '.join(sorted(missing))}")
            prev_missing = None
            prev_had_error = False

        pm = _detect_pkg_manager()
        actions, manual = _build_install_actions(ctx, missing, pm)

        if ctx.agent:
            sudo_actions = [a for a in actions if a.uses_sudo]
            non_sudo_actions = [a for a in actions if not a.uses_sudo]
            if sudo_actions and not system.can_sudo_noninteractive():
                # Run any non-sudo actions that don't depend on missing curl first.
                for act in non_sudo_actions:
                    if shutil.which("curl") or "curl" not in (act.shell_cmd or act.display):
                        act.run()
                cmds = [a.shell_cmd or a.display for a in sudo_actions]
                raise _AgentPause(
                    EXIT_NEEDS_SUDO,
                    "install missing packages",
                    sudo_cmd=" && ".join(cmds),
                )
            if actions:
                had_error = False
                for act in actions:
                    rc = act.run()
                    if rc != 0:
                        fail_line(f"Command failed (exit {rc}): {act.display}")
                        had_error = True
                prev_missing = set(missing)
                prev_had_error = had_error
                continue
            if manual:
                raise RuntimeError(f"missing requirements (install manually): {', '.join(sorted(missing))}")
            raise RuntimeError(f"missing requirements: {', '.join(sorted(missing))}")

        if manual:
            print("\nInstall these manually:")
            for line in manual:
                print(f"  {line}")

        if actions:
            print("\nCommands to install what's missing:")
            for act in actions:
                tag = "[sudo] " if act.uses_sudo else "       "
                print(f"  {tag}{act.display}")
            if ctx.confirm("Install what's missing now?", default=True):
                had_error = False
                for act in actions:
                    rc = act.run()
                    if rc != 0:
                        fail_line(f"Command failed (exit {rc}): {act.display}")
                        had_error = True
                print("\nRe-checking requirements...")
                prev_missing = set(missing)
                prev_had_error = had_error
                continue
            else:
                print("\nRun the commands above yourself to install what's missing.")
                if not ctx.confirm("Check again?", default=True, safe_for_yes=False):
                    raise RuntimeError(f"missing requirements: {', '.join(sorted(missing))}")
                prev_missing = None
                prev_had_error = False
                continue
        else:
            if not ctx.confirm("Check again?", default=True, safe_for_yes=False):
                raise RuntimeError(f"missing requirements: {', '.join(sorted(missing))}")
            prev_missing = None
            prev_had_error = False


# ---------------------------------------------------------------------------
# Step 2: Access & public URL
# ---------------------------------------------------------------------------

def check_access(ctx: SetupContext) -> tuple[bool, str]:
    mode = ctx.answers.get("access_mode")
    if mode == "full":
        return True, "full access"
    if mode == "sandbox":
        ws = ctx.answers.get("workspace", "")
        if ws and Path(ws).expanduser().is_dir():
            return True, f"sandbox ({ws})"
        return False, f"sandbox folder missing: {ws}"
    return False, "access mode not chosen"


def run_access(ctx: SetupContext) -> None:
    print("Choose how much of this machine the model can access:")
    print("  1) Full access (default)")
    print("     The model can read/edit files and run commands anywhere your user can")
    print("     (no sudo; ~/.config/agy-at-home and server/ stay hidden). Best on a VM.")
    print("  2) Sandbox folder")
    print("     The model is restricted to one folder only (via bubblewrap).")

    if ctx.yes:
        choice = "1"
    else:
        default_choice = "2" if ctx.answers.get("access_mode") == "sandbox" else "1"
        choice = ctx.ask(f"Choice [{default_choice}]: ", default=default_choice)

    if choice in ("2", "sandbox"):
        while True:
            prev = ctx.answers.get("workspace", "")
            prompt = f"Sandbox folder path [{prev}]: " if prev else "Sandbox folder path: "
            raw = ctx.ask(prompt, default=prev)
            if not raw:
                fail_line("Please enter an existing folder path.")
                continue
            p = Path(raw).expanduser().resolve()
            if not p.is_dir():
                fail_line(f"Folder does not exist: {p}")
                continue
            ctx.answers["access_mode"] = "sandbox"
            ctx.answers["workspace"] = str(p)
            ok_line(f"Sandbox folder: {p}")
            return
    else:
        ctx.answers["access_mode"] = "full"
        ctx.answers["workspace"] = ""
        ok_line("Access mode: full")


def _current_port(ctx: SetupContext) -> int:
    if ctx.answers.get("port"):
        try:
            return int(ctx.answers["port"])
        except (TypeError, ValueError):
            pass
    info = config.server_install()
    raw = info.get("env", {}).get("PORT")
    if raw:
        try:
            return int(raw)
        except ValueError:
            pass
    return DEFAULT_PORT


def parse_tailscale_status(raw_json: str) -> tuple[bool, str, str]:
    """Parse `tailscale status --json`. Returns (logged_in, dns_name_no_dot, detail)."""
    try:
        data = json.loads(raw_json)
    except ValueError as e:
        return False, "", f"invalid JSON from tailscale: {e}"
    backend = data.get("BackendState", "")
    self_node = data.get("Self") or {}
    dns = (self_node.get("DNSName") or "").rstrip(".")
    if backend != "Running" or not dns:
        return False, "", f"tailscale state is {backend or 'unknown'}"
    return True, dns, f"https://{dns}"


def _tailscale_status_json(ts: str) -> dict[str, Any]:
    """Return parsed JSON dict from `tailscale status --json`, or {} on error."""
    try:
        r = subprocess.run([ts, "status", "--json"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return {}
    if not r.stdout:
        return {}
    try:
        data = json.loads(r.stdout)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _tailscale_raw_status(ts: str) -> tuple[str, str]:
    """Return (BackendState, dns_no_dot) from `tailscale status --json`."""
    data = _tailscale_status_json(ts)
    backend = str(data.get("BackendState") or "")
    self_node = data.get("Self") or {}
    dns = str(self_node.get("DNSName") or "").rstrip(".") if isinstance(self_node, dict) else ""
    return backend, dns


def _tailscale_auth_url(ts: str) -> str:
    """Return AuthURL from `tailscale status --json`, or '' if unset."""
    data = _tailscale_status_json(ts)
    return str(data.get("AuthURL") or "").strip()


def _poll_tailscale_running(
    ts: str,
    *,
    timeout_s: float | None = None,
    poll_s: float | None = None,
    wait_on_needs_login: bool = False,
) -> tuple[str, str]:
    """Poll `_tailscale_raw_status(ts)` until BackendState is 'Running' and DNSName is set."""
    t_out = TAILSCALE_UP_TIMEOUT if timeout_s is None else timeout_s
    p_int = TAILSCALE_UP_POLL if poll_s is None else poll_s
    deadline = time.monotonic() + max(0.0, t_out)
    while True:
        backend, dns = _tailscale_raw_status(ts)
        if backend == "Running" and dns:
            return backend, dns
        if backend == "NeedsLogin" and not wait_on_needs_login:
            return backend, dns
        if time.monotonic() >= deadline:
            return backend, dns
        # Keep waiting while Starting, Running (waiting for DNSName), or NeedsLogin (when requested)
        if backend not in ("Starting", "Running", "NeedsLogin", "NoState", ""):
            return backend, dns
        time.sleep(min(p_int, max(0.01, deadline - time.monotonic())))


class _Detached:
    """A detached `tailscale` command started by an earlier or this agent-mode run.

    Agent mode exits while `tailscale up` / `tailscale funnel` waits for the user, and the agent
    reruns setup later. A rerun must not start a second command (that would replace the login or
    approval link the user is already using), so the pid is kept next to the log and reused."""

    def __init__(self, pid: int, log_path: Path, proc: subprocess.Popen | None = None) -> None:
        self.pid = pid
        self.log_path = log_path
        self.proc = proc
        self.reused = proc is None

    def poll(self) -> int | None:
        """Exit code, or None while running. A reused process's exit code is unknown: 0 then,
        since callers check Tailscale's own state afterwards anyway."""
        if self.proc is not None:
            return self.proc.poll()
        return None if _detached_alive(self.pid) else 0

    def stop(self) -> None:
        try:
            if self.proc is not None:
                self.proc.terminate()
            elif _detached_alive(self.pid):
                os.kill(self.pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            self.log_path.with_suffix(".pid").unlink()
        except OSError:
            pass


def _detached_alive(pid: int) -> bool:
    """True if pid is a live tailscale process (not a reused pid of something else)."""
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"tailscale" in cmdline


def _start_detached_logged(cmd: list[str], log_path: Path) -> _Detached:
    """Start `cmd` detached in a new session, writing stdout+stderr to `log_path`, or reuse the
    one an earlier run started if it is still running (its log is kept)."""
    pid_path = log_path.with_suffix(".pid")
    try:
        old_pid = int(pid_path.read_text().strip())
    except (OSError, ValueError):
        old_pid = 0
    if old_pid and _detached_alive(old_pid):
        return _Detached(old_pid, log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = open(log_path, "w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    finally:
        log_file.close()
    try:
        config.write_private(pid_path, f"{proc.pid}\n")
    except OSError:
        pass
    return _Detached(proc.pid, log_path, proc)


def _extract_tailscale_url(text: str) -> str:
    m = re.search(r"https://login\.tailscale\.com/\S+", text)
    return m.group(0).rstrip(".,);]") if m else ""


def ensure_tailscale_running(
    ts: str,
    *,
    use_sudo: bool = False,
    ctx: SetupContext | None = None,
    timeout_s: float | None = None,
    poll_s: float | None = None,
    check_daemon: bool = True,
) -> tuple[str, str]:
    """Ensure tailscaled is active and Tailscale BackendState is 'Running'.

    - Starts tailscaled via sudo if inactive.
    - If Stopped (or NoState), runs `tailscale up` and polls until Running + DNSName.
    - If NeedsLogin, prints the login URL (AuthURL) and waits until Running (or pauses with exit 11 in agent mode).
    Returns (BackendState, dns_no_dot).
    """
    is_agent = bool(ctx and ctx.agent)
    me = system.current_user()
    t_out = TAILSCALE_UP_TIMEOUT if timeout_s is None else timeout_s
    p_int = TAILSCALE_UP_POLL if poll_s is None else poll_s

    if check_daemon and not _tailscaled_active():
        if is_agent and not system.can_sudo_noninteractive():
            raise _AgentPause(
                EXIT_NEEDS_SUDO,
                "start tailscaled",
                sudo_cmd="sudo systemctl enable --now tailscaled",
            )
        rc = _run_sudo(ctx, ["systemctl", "enable", "--now", "tailscaled"], reason="start tailscaled")
        if rc != 0:
            raise RuntimeError(f"failed to start tailscaled (exit {rc})")
        _wait_tailscaled(ts)

    backend, dns = _tailscale_raw_status(ts)
    if backend == "Starting":
        backend, dns = _poll_tailscale_running(ts, timeout_s=t_out, poll_s=p_int)
    if backend == "Running" and dns:
        return backend, dns

    if is_agent:
        if backend == "Running":
            return backend, dns
        auth_url = _tailscale_auth_url(ts) if backend == "NeedsLogin" else ""
        if backend == "NeedsLogin" and auth_url:
            raise _AgentPause(
                EXIT_NEEDS_HUMAN,
                "sign in to Tailscale",
                tell_user=[f"open {auth_url} and sign in."],
            )
        if use_sudo and not system.can_sudo_noninteractive():
            raise _AgentPause(
                EXIT_NEEDS_SUDO,
                "set Tailscale operator",
                sudo_cmd=f"sudo tailscale set --operator={shlex.quote(me)}",
            )
        sudo = shutil.which("sudo") if use_sudo else None
        up_cmd = [sudo, "-n", ts, "up"] if (use_sudo and sudo) else [ts, "up"]
        log_path = config.CACHE_DIR / "tailscale-up.log"
        proc = _start_detached_logged(up_cmd, log_path)
        deadline = time.monotonic() + min(AGENT_WAIT_TIMEOUT, t_out)
        step_poll = min(0.5, p_int)
        while True:
            backend, dns = _tailscale_raw_status(ts)
            if backend == "Running" and dns:
                return backend, dns
            try:
                log_text = log_path.read_text(errors="replace")
            except OSError:
                log_text = ""
            if "access denied" in log_text.lower():
                proc.stop()
                raise _AgentPause(
                    EXIT_NEEDS_SUDO,
                    "set Tailscale operator",
                    sudo_cmd=f"sudo tailscale set --operator={shlex.quote(me)}",
                )
            if "requires mentioning all non-default flags" in log_text.lower():
                proc.stop()
                raise RuntimeError(
                    "tailscale up requires your existing non-default flags. "
                    "Run the `tailscale up` command with your flags, then rerun setup."
                )
            auth_url = _tailscale_auth_url(ts) or _extract_tailscale_url(log_text)
            if auth_url:
                raise _AgentPause(
                    EXIT_NEEDS_HUMAN,
                    "sign in to Tailscale",
                    tell_user=[f"open {auth_url} and sign in."],
                )
            rc_poll = proc.poll()
            if rc_poll is not None and rc_poll != 0:
                raise RuntimeError(f"tailscale up failed (exit {rc_poll})")
            if time.monotonic() >= deadline:
                break
            time.sleep(min(step_poll, max(0.01, deadline - time.monotonic())))
        if backend == "Running":
            return backend, dns
        proc.stop()
        raise _AgentPause(
            EXIT_NEEDS_HUMAN,
            "sign in to Tailscale",
            tell_user=["run `tailscale up` in your own terminal and sign in to Tailscale."],
        )

    # Interactive mode: `tailscale up` prints the login link itself (also when NeedsLogin) and blocks
    # until the user has signed in, so there is no time limit on the login.
    if backend != "Running":
        print("If a login link appears, open it in a browser and sign in; setup continues by itself.")
        if use_sudo:
            sudo = _ensure_sudo_for_streamed("run tailscale up")
            up_cmd = [sudo, ts, "up"]
        else:
            up_cmd = [ts, "up"]
        rc, out = system.run_streamed(up_cmd)
        if rc != 0 and "access denied" in out.lower() and not use_sudo:
            op_rc = _run_sudo(ctx, [ts, "set", f"--operator={me}"], reason=f"let {me} manage Tailscale without sudo")
            if op_rc == 0:
                rc, out = system.run_streamed([ts, "up"])
        if rc != 0 and "requires mentioning all non-default flags" in out.lower():
            raise RuntimeError(
                "tailscale up requires your existing non-default flags. "
                "Run the command Tailscale printed above, then rerun `agy-at-home setup`."
            )
        if rc != 0:
            raise RuntimeError(f"tailscale up failed (exit {rc})")
        backend, dns = _poll_tailscale_running(ts, timeout_s=t_out, poll_s=p_int)
        if backend == "NeedsLogin":
            auth_url = _tailscale_auth_url(ts)
            if auth_url:
                warn_line(f"Tailscale needs login: {auth_url}")
                raise RuntimeError(f"Tailscale needs login — open {auth_url} and sign in, then rerun setup.")
            raise RuntimeError("Tailscale needs login — run `tailscale up` and sign in, then rerun setup.")

    return backend, dns


def _tailscale_operator(ts: str) -> str:
    try:
        r = subprocess.run([ts, "debug", "prefs"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            return ""
        data = json.loads(r.stdout)
        return str(data.get("OperatorUser") or "")
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _tailscaled_active() -> bool:
    sc = shutil.which("systemctl")
    if not sc:
        return False
    try:
        r = subprocess.run([sc, "is-active", "tailscaled"], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def _owned_local_ports(ctx: SetupContext, dns: str) -> set[int]:
    owned: set[int] = set()
    if ctx.answers.get("tunnel_type") == "tailscale" or ctx.answers.get("funnel_https_port"):
        for key in ("prev_port", "port"):
            val = ctx.answers.get(key)
            if val:
                try:
                    owned.add(int(val))
                except (TypeError, ValueError):
                    pass
    info = config.server_install()
    s_env = info.get("env") or {}
    pub = (s_env.get("PUBLIC_URL") or "").strip()
    if pub:
        try:
            host = (urllib.parse.urlsplit(pub).hostname or "").rstrip(".").lower()
        except ValueError:
            host = ""
        if host and host == dns.rstrip(".").lower():
            try:
                owned.add(int(s_env.get("PORT") or DEFAULT_PORT))
            except ValueError:
                pass
    return owned


def _wait_tailscaled(ts: str, timeout_s: float = 5.0) -> None:
    """Wait briefly for tailscaled to answer after `systemctl enable --now tailscaled`."""
    deadline = time.monotonic() + timeout_s
    while True:
        backend, _ = _tailscale_raw_status(ts)
        if backend:
            return
        if time.monotonic() >= deadline:
            return
        time.sleep(0.25)


def _curl_run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a curl download; exit 127 with a clear message if curl isn't installed."""
    if not shutil.which(cmd[0]):
        fail_line(f"{cmd[0]} is not installed; install it (e.g. with your package manager) and run setup again.")
        return subprocess.CompletedProcess(cmd, 127)
    return subprocess.run(cmd)


def _ensure_sudo_for_streamed(reason: str) -> str:
    """Authenticate sudo with the terminal attached before invoking `run_streamed(['sudo', ...])`."""
    sudo = shutil.which("sudo")
    if not sudo:
        raise RuntimeError(f"sudo is not installed (needed to {reason})")
    rc = system.run_sudo(["-v"], reason=reason)
    if rc != 0:
        raise RuntimeError(f"sudo authentication failed (exit {rc})")
    return sudo


def _describe_funnel_port(fp: system.FunnelPort) -> str:
    if fp.tcp_non_https:
        return "raw TCP forward"
    if not fp.handlers:
        return "free"
    parts = []
    for path, h in fp.handlers.items():
        target = h.get("Proxy") or h.get("Path") or h.get("Text") or str(h)
        parts.append(f"{path} -> {target}")
    return ", ".join(parts)


def _setup_tailscale(ctx: SetupContext, port: int) -> str | None:
    me = system.current_user()
    ts = shutil.which("tailscale")
    ts_active = _tailscaled_active()
    # Only query operator up front if tailscaled is already running; otherwise wait until it starts.
    operator = _tailscale_operator(ts) if (ts and ts_active) else ""

    use_sudo_for_ts = False
    other_operator = bool(operator and operator != me)
    replace_operator = False
    if other_operator:
        if ctx.agent:
            use_sudo_for_ts = True
        elif ctx.confirm(f"Tailscale operator is currently '{operator}'. Replace it with '{me}'?", default=False):
            replace_operator = True
        else:
            use_sudo_for_ts = True

    want_operator = (not operator) or replace_operator
    root_steps: list[str] = []
    if not ts:
        root_steps.append("install Tailscale")
    if not ts_active:
        root_steps.append("start tailscaled")
    if want_operator:
        root_steps.append(f"let {me} manage Tailscale without sudo")

    if root_steps:
        if ctx.agent:
            if not system.can_sudo_noninteractive():
                cmds: list[str] = []
                if not ts:
                    pm = _detect_pkg_manager()
                    if pm == "pacman":
                        cmds.append("sudo pacman -S --needed --noconfirm tailscale")
                    else:
                        if not shutil.which("curl"):
                            curl_install = {
                                "apt": "sudo apt-get update && sudo apt-get install -y curl",
                                "dnf": "sudo dnf install -y curl",
                                "zypper": "sudo zypper --non-interactive install curl",
                            }.get(pm)
                            if not curl_install:
                                raise RuntimeError("curl is not installed (needed to download Tailscale). Install curl, then rerun setup.")
                            cmds.append(curl_install)
                        cmds.append("curl -fsSL https://tailscale.com/install.sh | sh")
                if not ts_active:
                    cmds.append("sudo systemctl enable --now tailscaled")
                if want_operator:
                    cmds.append(f"sudo tailscale set --operator={shlex.quote(me)}")
                raise _AgentPause(
                    EXIT_NEEDS_SUDO,
                    "install and enable Tailscale",
                    sudo_cmd=" && ".join(cmds),
                )
        else:
            prompt = f"Tailscale needs: {', '.join(root_steps)}. Run these with sudo now?"
            if not ctx.confirm(prompt, default=True):
                raise RuntimeError("Tailscale setup cancelled")
        if not ts:
            if _detect_pkg_manager() == "pacman":
                rc = _run_sudo(ctx, ["pacman", "-S", "--needed", "--noconfirm", "tailscale"], reason="install Tailscale")
            else:
                if not shutil.which("curl"):
                    raise RuntimeError("curl is not installed (required to download Tailscale). Install curl and rerun setup.")
                with tempfile.TemporaryDirectory(prefix="agy-tailscale-") as td:
                    script = Path(td) / "install.sh"
                    print("  Downloading https://tailscale.com/install.sh ...")
                    dl = _curl_run(["curl", "-fsSL", "https://tailscale.com/install.sh", "-o", str(script)])
                    if dl.returncode != 0:
                        raise RuntimeError(f"Tailscale download failed (curl exit {dl.returncode})")
                    # Agent mode: no stdin, so a sudo inside the installer can't sit waiting for a password.
                    rc = subprocess.run(["sh", str(script)],
                                        stdin=subprocess.DEVNULL if ctx.agent else None).returncode
            if rc != 0:
                raise RuntimeError(f"Tailscale install failed (exit {rc})")
            ts = shutil.which("tailscale")
            if not ts:
                raise RuntimeError("tailscale binary not found after installation")
        if not ts_active:
            rc = _run_sudo(ctx, ["systemctl", "enable", "--now", "tailscaled"], reason="start tailscaled")
            if rc != 0:
                raise RuntimeError(f"failed to start tailscaled (exit {rc})")
            _wait_tailscaled(ts)
            # Now that tailscaled is running, check if another operator was already configured.
            operator = _tailscale_operator(ts)
            if operator == me:
                want_operator = False
            elif operator and operator != me:
                if not ctx.agent and ctx.confirm(f"Tailscale operator is currently '{operator}'. Replace it with '{me}'?", default=False):
                    want_operator = True
                else:
                    want_operator = False
                    use_sudo_for_ts = True
        if want_operator:
            rc = _run_sudo(ctx, [ts, "set", f"--operator={me}"], reason=f"let {me} manage Tailscale without sudo")
            if rc != 0:
                warn_line("Could not set Tailscale operator; using sudo for Tailscale commands.")
                use_sudo_for_ts = True

    assert ts is not None
    backend, dns = ensure_tailscale_running(ts, use_sudo=use_sudo_for_ts, ctx=ctx, check_daemon=False)

    while backend == "Running" and not dns:
        if ctx.agent:
            raise _AgentPause(
                EXIT_NEEDS_HUMAN,
                "enable MagicDNS and HTTPS Certificates in Tailscale",
                tell_user=["open https://login.tailscale.com/admin/dns and enable MagicDNS and HTTPS Certificates."],
            )
        warn_line("Tailscale is running, but MagicDNS / HTTPS certificates are off.")
        print("  Enable MagicDNS and HTTPS Certificates at: https://login.tailscale.com/admin/dns")
        ctx.wait_enter("Press Enter after enabling MagicDNS and HTTPS to re-check... ")
        backend, dns = _tailscale_raw_status(ts)

    if backend != "Running" or not dns:
        raise RuntimeError(f"Tailscale is not ready (state: {backend or 'unknown'})")

    ok_line(f"Tailscale machine: {dns}")

    if ctx.agent:
        raw_serve = system.tailscale_serve_status(use_sudo=use_sudo_for_ts)
        if not raw_serve.strip() and not use_sudo_for_ts:
            raw_serve = system.tailscale_serve_status(use_sudo=True)
        if not raw_serve.strip() and not system.can_sudo_noninteractive():
            raise _AgentPause(
                EXIT_NEEDS_SUDO,
                "read Tailscale serve status",
                sudo_cmd=f"sudo tailscale set --operator={shlex.quote(me)}",
            )
    else:
        if use_sudo_for_ts:
            _ensure_sudo_for_streamed("read Tailscale's serve status")
            raw_serve = system.tailscale_serve_status(use_sudo=True)
        else:
            raw_serve = system.tailscale_serve_status()
        if not raw_serve.strip() and not use_sudo_for_ts and shutil.which("sudo"):
            _ensure_sudo_for_streamed("read Tailscale's serve status")
            raw_serve = system.tailscale_serve_status(use_sudo=True)
    if not raw_serve.strip():
        raise RuntimeError(
            "Could not read `tailscale serve status --json`; refusing to assume Funnel ports are free."
        )
    try:
        json.loads(raw_serve)
    except ValueError as e:
        raise RuntimeError(f"Invalid JSON from `tailscale serve status --json`: {e}") from e
    parsed = system.parse_funnel_config(raw_serve, dns)
    owned = _owned_local_ports(ctx, dns)
    prev_hp = ctx.answers.get("funnel_https_port")
    if prev_hp is not None:
        try:
            prev_hp = int(prev_hp)
        except (TypeError, ValueError):
            prev_hp = None

    hp, action = system.choose_funnel_https_port(parsed, port, owned, prev_hp)
    if hp is None or action == "none":
        fail_line("All three Tailscale Funnel HTTPS ports (443, 8443, 10000) are already in use:")
        for p in system.FUNNEL_HTTPS_PORTS:
            print(f"    :{p}  {_describe_funnel_port(parsed[p])}")
        print("  Setup will not reset your existing Tailscale Funnel/Serve config.")
        if ctx.agent:
            raise RuntimeError("no free Tailscale Funnel HTTPS port (443, 8443, 10000)")
        choice = ctx.ask("Type c to choose another tunnel option (or press Enter to stop): ", default="").lower()
        if choice in ("c", "choose"):
            return None
        raise RuntimeError("no free Tailscale Funnel HTTPS port (443, 8443, 10000)")

    url = system.funnel_url(dns, hp)
    if action == "reuse":
        ok_line(f"Tailscale Funnel already on -> {url}")
    elif ctx.agent:
        if use_sudo_for_ts and not system.can_sudo_noninteractive():
            raise _AgentPause(
                EXIT_NEEDS_SUDO,
                "enable Tailscale Funnel",
                sudo_cmd=f"sudo tailscale set --operator={shlex.quote(me)}",
            )
        sudo = shutil.which("sudo") if use_sudo_for_ts else None
        f_cmd = [sudo, "-n", ts, "funnel", "--bg", f"--https={hp}", str(port)] if (use_sudo_for_ts and sudo) else [ts, "funnel", "--bg", f"--https={hp}", str(port)]
        log_path = config.CACHE_DIR / "tailscale-funnel.log"
        proc = _start_detached_logged(f_cmd, log_path)
        deadline = time.monotonic() + AGENT_WAIT_TIMEOUT
        while True:
            rc_f = proc.poll()
            try:
                log_text = log_path.read_text(errors="replace")
            except OSError:
                log_text = ""
            if rc_f == 0:
                ok_line(f"Tailscale Funnel enabled -> {url}")
                break
            if "access denied" in log_text.lower():
                proc.stop()
                raise _AgentPause(
                    EXIT_NEEDS_SUDO,
                    "set Tailscale operator",
                    sudo_cmd=f"sudo tailscale set --operator={shlex.quote(me)}",
                )
            funnel_url_link = _extract_tailscale_url(log_text)
            if funnel_url_link:
                raise _AgentPause(
                    EXIT_NEEDS_HUMAN,
                    "enable Tailscale Funnel",
                    tell_user=[f"open {funnel_url_link} and approve Tailscale Funnel."],
                )
            if rc_f is not None:
                raise RuntimeError(f"tailscale funnel failed (exit {rc_f})")
            if time.monotonic() >= deadline:
                raise _AgentPause(
                    EXIT_NEEDS_HUMAN,
                    "enable Tailscale Funnel",
                    tell_user=[f"enable Tailscale Funnel for your tailnet (or check {log_path})."],
                )
            time.sleep(min(0.5, max(0.01, deadline - time.monotonic())))
    else:
        print("If Tailscale prints a link to enable Funnel for your tailnet, open it and approve; setup continues by itself.")
        print(_dim("  (An admin may need to approve; if you can't, Ctrl+C and run `agy-at-home setup --from access_url`, type c, and pick another option.)"))
        if use_sudo_for_ts:
            sudo = _ensure_sudo_for_streamed("enable Tailscale Funnel")
            f_cmd = [sudo, ts, "funnel", "--bg", f"--https={hp}", str(port)]
        else:
            f_cmd = [ts, "funnel", "--bg", f"--https={hp}", str(port)]
        rc, out = system.run_streamed(f_cmd)
        if rc != 0 and "access denied" in out.lower() and not use_sudo_for_ts:
            op_rc = _run_sudo(ctx, [ts, "set", f"--operator={me}"], reason=f"let {me} manage Tailscale without sudo")
            if op_rc == 0:
                rc, out = system.run_streamed([ts, "funnel", "--bg", f"--https={hp}", str(port)])
        if rc != 0:
            raise RuntimeError(f"tailscale funnel failed (exit {rc})")
        ok_line(f"Tailscale Funnel enabled -> {url}")

    # Turn off our previous Funnel mapping if we moved to a different HTTPS port and it only pointed at our port.
    if prev_hp and prev_hp != hp and prev_hp in parsed:
        old_fp = parsed[prev_hp]
        if old_fp.allow_funnel and not old_fp.tcp_non_https and set(old_fp.handlers.keys()) == {"/"}:
            old_target = system.proxy_target_port(old_fp.handlers["/"])
            if old_target is not None and (old_target in owned or old_target == port):
                if use_sudo_for_ts:
                    rc_off = _run_sudo(
                        ctx,
                        [ts, "funnel", f"--https={prev_hp}", "off"],
                        reason=f"turn off previous Tailscale Funnel on :{prev_hp}",
                    )
                    if rc_off != 0:
                        warn_line(f"Could not turn off previous Tailscale Funnel on :{prev_hp} (exit {rc_off}).")
                else:
                    try:
                        r_off = subprocess.run([ts, "funnel", f"--https={prev_hp}", "off"], capture_output=True, text=True, timeout=15)
                        if r_off.returncode != 0:
                            warn_line(f"Could not turn off previous Tailscale Funnel on :{prev_hp} (exit {r_off.returncode}).")
                    except (OSError, subprocess.SubprocessError) as e:
                        warn_line(f"Could not turn off previous Tailscale Funnel on :{prev_hp}: {e}")

    if hp != 443:
        warn_line(f"Using HTTPS port {hp} ({url}); non-443 addresses are less tested with Gemini.")

    ctx.answers["funnel_https_port"] = hp
    return url


def _setup_cloudflare_named(ctx: SetupContext, port: int) -> tuple[str, str]:
    if ctx.agent:
        if not shutil.which("cloudflared"):
            raise _AgentPause(
                EXIT_NEEDS_HUMAN,
                "install cloudflared",
                tell_user=[
                    "install cloudflared from https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/",
                ],
            )
        cf_dir = Path.home() / ".cloudflared"
        cfg_path = Path(ctx.answers.get("tunnel_config") or (cf_dir / "agy-at-home.yml"))
        if cfg_path.is_file():
            text = cfg_path.read_text(errors="replace")
            m = re.search(r"hostname:\s*(\S+)", text)
            if m:
                host = m.group(1).strip()
                updated = re.sub(r"service:\s*http://127\.0\.0\.1:\d+", f"service: http://127.0.0.1:{port}", text)
                if updated != text:
                    config.write_private(cfg_path, updated)
                url = f"https://{host}"
                ok_line(f"Using Cloudflare tunnel config {cfg_path} ({url})")
                return url, str(cfg_path)
        raise _AgentPause(
            EXIT_NEEDS_HUMAN,
            "configure Cloudflare named tunnel",
            tell_user=[
                "run: cloudflared tunnel login && cloudflared tunnel create agy-at-home && cloudflared tunnel route dns agy-at-home <your-hostname>",
                f"and create {cf_dir / 'agy-at-home.yml'} pointing at http://127.0.0.1:{port} (see docs/server.md).",
            ],
        )

    while not shutil.which("cloudflared"):
        fail_line(
            "cloudflared is not installed",
            "Install from: https://developers.cloudflare.com/cloudflare-one/connections/connect-networks/downloads/",
        )
        ctx.wait_enter("Press Enter after installing cloudflared... ")

    print("\nRun these commands (needs a domain on Cloudflare):")
    print("  1. cloudflared tunnel login")
    print("  2. cloudflared tunnel create agy-at-home")
    print("  3. cloudflared tunnel route dns agy-at-home <your-hostname>")
    print()

    cf_dir = Path.home() / ".cloudflared"
    detected_id = ""
    if cf_dir.is_dir():
        creds = sorted(cf_dir.glob("*.json"))
        if creds:
            detected_id = creds[0].stem

    while True:
        prev_host = ctx.answers.get("public_url", "").removeprefix("https://").removeprefix("http://")
        host = ctx.ask(f"Hostname (e.g. mcp.yourdomain.com){f' [{prev_host}]' if prev_host else ''}: ", default=prev_host)
        host = host.removeprefix("https://").removeprefix("http://").rstrip("/").removesuffix("/mcp")
        if host and "." in host and " " not in host:
            break
        fail_line("Enter a valid hostname like mcp.yourdomain.com")

    while True:
        tid_prompt = f"Tunnel ID (from `cloudflared tunnel create`){f' [{detected_id}]' if detected_id else ''}: "
        tid = ctx.ask(tid_prompt, default=detected_id)
        if tid:
            break
        fail_line("Tunnel ID is required.")

    creds_path = cf_dir / f"{tid}.json"
    if not creds_path.is_file():
        warn_line(f"{creds_path} doesn't exist yet: run `cloudflared tunnel create agy-at-home` first, "
                  "or check the tunnel ID.")
    cfg_path = cf_dir / "agy-at-home.yml"
    yml = (
        f"tunnel: {tid}\n"
        f"credentials-file: {creds_path}\n"
        f"ingress:\n"
        f"  - hostname: {host}\n"
        f"    service: http://127.0.0.1:{port}\n"
        f"  - service: http_status:404\n"
    )
    config.write_private(cfg_path, yml)
    url = f"https://{host}"
    ok_line(f"Wrote {cfg_path}")
    return url, str(cfg_path)


def _setup_ngrok(ctx: SetupContext, port: int) -> tuple[str, str]:
    warn_line("Note: the ngrok path is less tested than Tailscale Funnel or Cloudflare.")
    while not shutil.which("ngrok"):
        fail_line("ngrok is not installed", "Install from: https://ngrok.com/download")
        ctx.wait_enter("Press Enter after installing ngrok... ")

    while True:
        r = subprocess.run([shutil.which("ngrok") or "ngrok", "config", "check"], capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            ok_line("ngrok config looks valid")
            break
        fail_line(
            "ngrok config check failed (missing authtoken?)",
            "Run: ngrok config add-authtoken <your-token>",
        )
        ctx.wait_enter("Press Enter after adding your ngrok authtoken... ")

    while True:
        prev = ctx.answers.get("ngrok_domain", "")
        domain = ctx.ask(f"Your static ngrok domain (e.g. my-app.ngrok-free.app){f' [{prev}]' if prev else ''}: ", default=prev)
        domain = domain.removeprefix("https://").removeprefix("http://").rstrip("/").removesuffix("/mcp")
        if domain and "." in domain and " " not in domain:
            break
        fail_line("Enter a valid domain name.")

    url = f"https://{domain}"
    ok_line(f"ngrok static domain: {url} (will run as agy-at-home-tunnel.service on port {port})")
    return url, domain


def _setup_custom_url(ctx: SetupContext, port: int) -> str:
    print(f"Make sure your reverse proxy forwards HTTPS traffic to http://127.0.0.1:{port}.")
    while True:
        prev = ctx.answers.get("public_url", "")
        raw = ctx.ask(f"Public HTTPS URL (e.g. https://mcp.yourdomain.com){f' [{prev}]' if prev else ''}: ", default=prev)
        url = raw.rstrip("/").removesuffix("/mcp")
        if url.startswith("https://") and len(url) > len("https://"):
            ok_line(f"Using {url}")
            return url
        fail_line("URL must start with https://")


def _setup_cloudflare_quick(ctx: SetupContext, port: int) -> str | None:
    print()
    print(_bold("WARNING: Cloudflare quick tunnel URLs change on every restart."))
    print(_bold("You will have to re-add the connector in Gemini each time. Use for testing only."))
    print()
    if not ctx.confirm("Continue with a temporary quick tunnel?", default=False, safe_for_yes=False):
        return None
    print(f"Start the quick tunnel in another terminal:\n  cloudflared tunnel --url http://127.0.0.1:{port}")
    while True:
        raw = ctx.ask("Paste the https://....trycloudflare.com URL: ")
        url = raw.rstrip("/").removesuffix("/mcp")
        if url.startswith("https://") and len(url) > len("https://"):
            ok_line(f"Using temporary URL {url}")
            return url
        fail_line("URL must start with https://")


def check_public_url(ctx: SetupContext) -> tuple[bool, str]:
    url = ctx.answers.get("public_url", "")
    if not url.startswith("https://"):
        return False, "public URL not configured"
    tunnel_type = ctx.answers.get("tunnel_type", "")
    if tunnel_type == "cloudflare":
        cfg = ctx.answers.get("tunnel_config", "")
        if not cfg or not Path(cfg).is_file():
            return False, f"cloudflared config missing: {cfg}"
    elif tunnel_type == "tailscale":
        ts = shutil.which("tailscale")
        if not ts:
            return False, "tailscale is not installed"
        backend, dns = _tailscale_raw_status(ts)
        if backend != "Running":
            return False, f"Tailscale is {backend or 'not running'} (run `tailscale up`)"
        if not dns:
            return False, "Tailscale has no DNSName (enable MagicDNS / HTTPS)"
        raw_serve = system.tailscale_serve_status(use_sudo=False)
        if not raw_serve.strip():
            raw_serve = system.tailscale_serve_status(use_sudo=True)   # uses sudo -n, never prompts
        if raw_serve.strip():
            port = _current_port(ctx)
            if not system.find_our_funnel_ports(raw_serve, dns, port):
                return False, f"Tailscale Funnel mapping for port {port} is missing"
    return True, url


def _choose_tunnel(ctx: SetupContext, port: int) -> None:
    while True:
        print(f"Choose how Google's servers will reach this machine (local port {port}):")
        print("  1) Tailscale Funnel (recommended) — free, URL never changes (https://<machine>.<tailnet>.ts.net)")
        print("  2) Cloudflare named tunnel — requires a domain on Cloudflare")
        print("  3) ngrok static domain — free account gives one static domain (less tested)")
        print("  4) My own URL / reverse proxy — you already route an https:// URL here")
        print("  5) Cloudflare quick tunnel — testing only (URL changes on every restart)")

        default_map = {"tailscale": "1", "cloudflare": "2", "ngrok": "3", "custom": "4", "cloudflare_quick": "5"}
        prev_choice = default_map.get(ctx.answers.get("tunnel_type", ""), "1")
        choice = prev_choice if ctx.yes else ctx.ask(f"Choice [{prev_choice}]: ", default=prev_choice)

        if choice == "1":
            url = _setup_tailscale(ctx, port)
            if url is not None:
                ctx.answers.update({"tunnel_type": "tailscale", "public_url": url, "tunnel_config": "", "ngrok_domain": ""})
                return
            continue
        if choice == "2":
            url, cfg_path = _setup_cloudflare_named(ctx, port)
            ctx.answers.update({"tunnel_type": "cloudflare", "public_url": url, "tunnel_config": cfg_path, "ngrok_domain": ""})
            return
        if choice == "3":
            url, domain = _setup_ngrok(ctx, port)
            ctx.answers.update({"tunnel_type": "ngrok", "public_url": url, "tunnel_config": "", "ngrok_domain": domain})
            return
        if choice == "4":
            url = _setup_custom_url(ctx, port)
            ctx.answers.update({"tunnel_type": "custom", "public_url": url, "tunnel_config": "", "ngrok_domain": ""})
            return
        if choice == "5":
            url = _setup_cloudflare_quick(ctx, port)
            if url is not None:
                ctx.answers.update({"tunnel_type": "cloudflare_quick", "public_url": url, "tunnel_config": "", "ngrok_domain": ""})
                return
        else:
            fail_line("Please choose 1, 2, 3, 4, or 5.")


def _reapply_tunnel_for_port(ctx: SetupContext, new_port: int) -> None:
    tunnel_type = ctx.answers.get("tunnel_type", "")
    if tunnel_type == "tailscale":
        url = _setup_tailscale(ctx, new_port)
        if url is None:
            _choose_tunnel(ctx, new_port)
        else:
            ctx.answers["public_url"] = url
    elif tunnel_type == "cloudflare":
        cfg_path_str = ctx.answers.get("tunnel_config", "")
        if cfg_path_str and Path(cfg_path_str).is_file():
            p = Path(cfg_path_str)
            text = p.read_text()
            updated = re.sub(r"service:\s*http://127\.0\.0\.1:\d+", f"service: http://127.0.0.1:{new_port}", text)
            config.write_private(p, updated)
            ok_line(f"Updated {p} to port {new_port}")
    elif tunnel_type == "ngrok":
        pass   # server/install.sh uses PORT env for ngrok
    elif tunnel_type in ("custom", "cloudflare_quick"):
        warn_line(f"Port changed to {new_port}. Update your reverse proxy or re-run your quick tunnel for http://127.0.0.1:{new_port}.")


def check_access_url(ctx: SetupContext) -> tuple[bool, str]:
    ok_a, msg_a = check_access(ctx)
    if not ok_a:
        return False, msg_a
    ok_u, msg_u = check_public_url(ctx)
    if not ok_u:
        return False, msg_u
    return True, f"{msg_a}, {msg_u}"


def run_access_url(ctx: SetupContext) -> None:
    prev_saved = ctx.answers.get("port")
    preferred = _current_port(ctx)
    choice = system.pick_port(preferred)
    if choice.changed:
        warn_line(f"Port {preferred} is in use by {choice.occupied_by}; using {choice.port} instead.")
        if prev_saved:
            try:
                prev_int = int(prev_saved)
                if prev_int != choice.port:
                    ctx.answers["prev_port"] = prev_int
            except (TypeError, ValueError):
                pass
    ctx.answers["port"] = choice.port
    port = choice.port

    prev_mode = ctx.answers.get("access_mode")
    prev_tunnel = ctx.answers.get("tunnel_type")

    if ctx.agent:
        if not prev_mode:
            ctx.answers["access_mode"] = "full"
            ctx.answers["workspace"] = ""
        tunnel = prev_tunnel or "tailscale"
        if tunnel == "cloudflare":
            url, cfg_path = _setup_cloudflare_named(ctx, port)
            ctx.answers.update({"tunnel_type": "cloudflare", "public_url": url, "tunnel_config": cfg_path, "ngrok_domain": ""})
        else:
            url = _setup_tailscale(ctx, port)
            if url is None:
                raise RuntimeError("no free Tailscale Funnel HTTPS port (443, 8443, 10000)")
            ctx.answers.update({"tunnel_type": "tailscale", "public_url": url, "tunnel_config": "", "ngrok_domain": ""})
        return

    has_non_default = bool((prev_mode and prev_mode != "full") or (prev_tunnel and prev_tunnel != "tailscale"))

    if has_non_default:
        mode_desc = f"sandbox ({ctx.answers.get('workspace', '')})" if prev_mode == "sandbox" else "full access"
        tunnel_desc = prev_tunnel or "tailscale"
        if ctx.answers.get("public_url"):
            tunnel_desc = f"{tunnel_desc} ({ctx.answers['public_url']})"
        print(f"Saved choice: {mode_desc} + {tunnel_desc}")
        pick = "" if ctx.yes else ctx.ask("Press Enter to keep this, or type c to choose: ", default="").lower()
        if pick in ("c", "choose"):
            run_access(ctx)
            _choose_tunnel(ctx, port)
            return
        ok_a, _ = check_access(ctx)
        if not ok_a:
            run_access(ctx)
        ok_u, _ = check_public_url(ctx)
        if not ok_u:
            _choose_tunnel(ctx, port)
        elif choice.changed or prev_tunnel == "tailscale":
            _reapply_tunnel_for_port(ctx, port)
        return

    print("Recommended: full access (the model can read/edit files and run commands as you, never sudo)")
    print("             + Tailscale Funnel (free, permanent HTTPS address)")
    pick = "" if ctx.yes else ctx.ask("Press Enter to use this, or type c to choose: ", default="").lower()
    if pick in ("c", "choose"):
        run_access(ctx)
        _choose_tunnel(ctx, port)
        return

    ctx.answers["access_mode"] = "full"
    ctx.answers["workspace"] = ""
    url = _setup_tailscale(ctx, port)
    if url is None:
        _choose_tunnel(ctx, port)
    else:
        ctx.answers.update({"tunnel_type": "tailscale", "public_url": url, "tunnel_config": "", "ngrok_domain": ""})


# ---------------------------------------------------------------------------
# Step 3: MCP Server
# ---------------------------------------------------------------------------

def _find_server_dir(ctx: SetupContext) -> Path | None:
    candidates: list[Path] = []
    if ctx.answers.get("server_dir"):
        candidates.append(Path(ctx.answers["server_dir"]).expanduser())
    info = config.server_install()
    if info.get("dir"):
        candidates.append(Path(info["dir"]).expanduser())
    candidates.append(Path(__file__).resolve().parent.parent / "server")
    for c in candidates:
        if (c / "install.sh").is_file():
            return c.resolve()
    return None


def _get_server_journal(lines: int = 30, since: str | None = None) -> str:
    cmd = ["journalctl", "--user", "-u", "agy-at-home-server", "-u", "agy-at-home-tunnel",
           "-n", str(lines), "--no-pager"]
    if since:
        cmd += ["--since", since]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return (r.stdout or r.stderr).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _show_server_journal(lines: int = 20) -> None:
    out = _get_server_journal(lines)
    if out:
        print(f"\nLast {lines} journal lines:")
        for line in out.splitlines()[-lines:]:
            print(f"  {line}")


def _wait_health(url: str, proxy: bool, timeout_s: float, poll_s: float) -> tuple[bool, int, str]:
    deadline = time.monotonic() + timeout_s
    last_code, last_body = 0, ""
    first = True
    while True:
        code, body = doctor._get(url, proxy=proxy, timeout=5)
        last_code, last_body = code, body
        if code == 200:
            if not first:
                print()
            return True, code, body
        if time.monotonic() >= deadline:
            if not first:
                print()
            return False, last_code, last_body
        if first:
            sys.stdout.write(f"  Waiting for {url} ")
            first = False
        sys.stdout.write(".")
        sys.stdout.flush()
        time.sleep(min(poll_s, max(0.05, deadline - time.monotonic())))


def _unit_active(unit: str = "agy-at-home-server") -> bool:
    try:
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() == "active"
    except (OSError, subprocess.SubprocessError):
        return False


def check_server(ctx: SetupContext) -> tuple[bool, str]:
    if not _unit_active():
        return False, "agy-at-home-server.service is not running"
    port = _current_port(ctx)
    url = ctx.answers.get("public_url", "").rstrip("/")
    local_code, _ = doctor._get(f"http://127.0.0.1:{port}/health", timeout=3)
    if local_code != 200:
        return False, f"local server not healthy on port {port}"
    if url:
        pub_code, _ = doctor._get(f"{url}/health", proxy=True, timeout=5)
        if pub_code != 200:
            return False, f"public URL {url}/health returned {pub_code}"
    return True, f"healthy on 127.0.0.1:{port} and {url}"


def _build_server_install_cmd(ctx: SetupContext, server_dir: Path) -> list[str]:
    public_url = ctx.answers["public_url"]
    mode_arg = "full" if ctx.answers.get("access_mode", "full") == "full" else ctx.answers["workspace"]
    cmd = [str(server_dir / "install.sh"), public_url, mode_arg]
    tunnel_type = ctx.answers.get("tunnel_type", "")
    if tunnel_type == "cloudflare" and ctx.answers.get("tunnel_config"):
        cmd += ["--tunnel", ctx.answers["tunnel_config"]]
    elif tunnel_type == "ngrok" and ctx.answers.get("ngrok_domain"):
        cmd += ["--ngrok", ctx.answers["ngrok_domain"]]
    else:
        cmd += ["--no-tunnel"]
    return cmd


def run_server(ctx: SetupContext) -> None:
    server_dir = _find_server_dir(ctx)
    while server_dir is None:
        if ctx.agent:
            raise RuntimeError("server/ folder not found; set AGY_AT_HOME_SERVER_DIR in ~/.config/agy-at-home/config")
        raw = ctx.ask("Path to the agy-at-home server/ folder: ")
        cand = Path(raw).expanduser()
        if (cand / "install.sh").is_file():
            server_dir = cand.resolve()
        else:
            fail_line(f"install.sh not found in {cand}")

    ctx.answers["server_dir"] = str(server_dir)
    config.set_config_value("AGY_AT_HOME_SERVER_DIR", str(server_dir), path=ctx.config_path)

    prev_saved = ctx.answers.get("port")
    preferred = _current_port(ctx)
    choice = system.pick_port(preferred)
    ctx.answers["port"] = choice.port
    if choice.changed:
        warn_line(f"Port {preferred} is in use by {choice.occupied_by}; using {choice.port} instead.")
        if prev_saved:
            try:
                prev_int = int(prev_saved)
                if prev_int != choice.port:
                    ctx.answers["prev_port"] = prev_int
            except (TypeError, ValueError):
                pass
        _reapply_tunnel_for_port(ctx, choice.port)
    port = choice.port

    auto_retries = 0
    while True:
        public_url = ctx.answers["public_url"]
        cmd = _build_server_install_cmd(ctx, server_dir)
        print(f"Running: {' '.join(cmd)}")
        env = dict(os.environ, PORT=str(port), AGY_AT_HOME_SETUP="1")
        if ctx.agent:
            env["AGY_AT_HOME_AGENT"] = "1"   # server/install.sh then hides the passphrase
        local_bin = str(Path.home() / ".local" / "bin")   # where uv's installer puts it, maybe not on PATH yet
        if local_bin not in env.get("PATH", "").split(":"):
            env["PATH"] = local_bin + ":" + env.get("PATH", "")
        attempt_since = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if ctx.agent:
            rc, out = system.run_streamed(cmd, env=env, redact=_agent_redactor())
        else:
            rc, out = system.run_streamed(cmd, env=env)
        if rc != 0:
            journal = _get_server_journal(30, since=attempt_since)
            port_conflict = (
                "is used by another program" in out.lower()
                or "address already in use" in journal.lower()
            )
            if port_conflict and auto_retries < 3:
                auto_retries += 1
                next_choice = system.pick_port(port + 1)
                warn_line(f"Port {port} is in use; switching to {next_choice.port} and retrying ({auto_retries}/3)...")
                if ctx.answers.get("tunnel_type") == "tailscale" or ctx.answers.get("funnel_https_port"):
                    ctx.answers["prev_port"] = port
                port = next_choice.port
                ctx.answers["port"] = port
                _reapply_tunnel_for_port(ctx, port)
                continue
            fail_line(f"server/install.sh exited {rc}")
            _show_server_journal(20)
            if not ctx.confirm("Retry server install?", default=True, safe_for_yes=False):
                raise RuntimeError("server install failed")
            continue

        time.sleep(min(2.0, ctx.poll_interval * 2))
        if not _unit_active():
            journal = _get_server_journal(30, since=attempt_since)
            if "address already in use" in journal.lower() and auto_retries < 3:
                auto_retries += 1
                next_choice = system.pick_port(port + 1)
                warn_line(f"Port {port} is in use; switching to {next_choice.port} and retrying ({auto_retries}/3)...")
                if ctx.answers.get("tunnel_type") == "tailscale" or ctx.answers.get("funnel_https_port"):
                    ctx.answers["prev_port"] = port
                port = next_choice.port
                ctx.answers["port"] = port
                _reapply_tunnel_for_port(ctx, port)
                continue
            fail_line("agy-at-home-server.service isn't running.",
                      f"If another server (an older install) already uses port {port}, stop it first, "
                      "or set a different PORT in ~/.config/agy-at-home/server.env.")
            _show_server_journal(20)
            if ctx.confirm("Retry server install?", default=True, safe_for_yes=False):
                continue
            raise RuntimeError("agy-at-home-server.service is not running")

        local_url = f"http://127.0.0.1:{port}/health"
        ok_local, code, body = _wait_health(local_url, proxy=False, timeout_s=min(15.0, ctx.health_timeout), poll_s=min(1.0, ctx.poll_interval))
        if ok_local:
            ok_line(f"Local server healthy ({local_url})")
        else:
            fail_line(f"Local server did not answer on {local_url} ({code or body})", "Check `agy-at-home server logs` and PORT in server.env.")
            _show_server_journal(20)
            if ctx.confirm("Retry server check?", default=True, safe_for_yes=False):
                continue
            raise RuntimeError("local server health check failed")

        if ctx.answers.get("tunnel_type") == "tailscale":
            ts = shutil.which("tailscale")
            if ts:
                ensure_tailscale_running(ts, ctx=ctx)

        pub_health = f"{public_url.rstrip('/')}/health"
        pub_timeout = min(ctx.health_timeout, AGENT_HEALTH_TIMEOUT) if ctx.agent else ctx.health_timeout
        ts_retried = False
        while True:   # the server is fine at this point; only the public route is retried
            ok_pub, code, body = _wait_health(pub_health, proxy=True, timeout_s=pub_timeout,
                                              poll_s=ctx.poll_interval)
            if ok_pub:
                ok_line(f"Public URL healthy ({pub_health})")
                break
            if ctx.answers.get("tunnel_type") == "tailscale" and not ts_retried:
                ts = shutil.which("tailscale")
                if ts:
                    backend, _ = _tailscale_raw_status(ts)
                    if backend != "Running":
                        ts_retried = True
                        if ctx.agent:   # keep the whole run inside an agent's command time limit
                            pub_timeout = min(pub_timeout, AGENT_RETRY_HEALTH_TIMEOUT)
                        warn_line(f"Tailscale is {backend or 'not running'}; bringing it up and retrying public URL check...")
                        ensure_tailscale_running(ts, ctx=ctx)
                        continue
            fail_line(
                f"Public URL did not answer at {pub_health} ({code or body})",
                "Check that your tunnel or reverse proxy is running and DNS has propagated.",
            )
            if ctx.agent or not ctx.confirm("Retry the public URL check?", default=True, safe_for_yes=False):
                raise RuntimeError("public URL health check failed")
        break

    # Enable loginctl linger via sudo so the server survives logout / reboot.
    user = system.current_user()
    linger_on = False
    if user and shutil.which("loginctl"):
        try:
            lr = subprocess.run(["loginctl", "show-user", user, "-p", "Linger"], capture_output=True, text=True, timeout=5)
            linger_on = "yes" in lr.stdout.lower()
        except (OSError, subprocess.SubprocessError):
            pass
    if linger_on:
        ok_line("systemd linger is enabled (server stays running after logout/reboot)")
    elif user and shutil.which("loginctl"):
        if ctx.agent and not system.can_sudo_noninteractive():
            raise _AgentPause(
                EXIT_NEEDS_SUDO,
                "enable systemd linger",
                sudo_cmd=f"sudo loginctl enable-linger {shlex.quote(user)}",
            )
        rc = _run_sudo(
            ctx,
            ["loginctl", "enable-linger", user],
            reason="keep the server running after you log out or reboot",
            confirm_fn=None if ctx.agent else (lambda prompt: ctx.confirm(prompt, default=True)),
        )
        if rc == 0:
            ok_line("systemd linger enabled (server stays running after logout/reboot)")
        elif rc == -1:
            warn_line("Skipped systemd linger (the server will stop when you log out).")
        else:
            warn_line(f"Could not enable linger (exit {rc}); you can run `sudo loginctl enable-linger {user}` later.")


# ---------------------------------------------------------------------------
# Step 4: Google sign-in in the bridge browser
# ---------------------------------------------------------------------------

def _print_vnc_hint(display: str = system.DISPLAY_NUM) -> None:
    print("  On a headless machine, view the virtual display over VNC:")
    print(f"    # on this machine:  x11vnc -display {display} -localhost -nopw -once &")
    print("    # on your laptop:   ssh -L 5900:127.0.0.1:5900 you@this-machine")
    print("    # then open a VNC viewer at localhost:5900")


def _x_display_socket(display_num: int) -> Path:
    return Path(f"/tmp/.X11-unix/X{display_num}")


def _x_display_lock(display_num: int) -> Path:
    return Path(f"/tmp/.X{display_num}-lock")


def _x_display_answers(display_num: int) -> bool:
    sock_path = _x_display_socket(display_num)
    if not sock_path.exists():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(1.0)
        s.connect(str(sock_path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _ensure_headless_display(ctx: SetupContext, *, timeout_s: float = 10.0) -> str:
    """Start (or reuse) a virtual Xvfb display via systemd user unit `system.DISPLAY_UNIT`.
    Saves AGY_AT_HOME_DISPLAY in config and os.environ and returns the display string (e.g. ':99')."""
    base_num = int(system.DISPLAY_NUM.lstrip(":"))

    if _x_display_answers(base_num):
        display = f":{base_num}"
        os.environ["AGY_AT_HOME_DISPLAY"] = display
        config.set_config_value("AGY_AT_HOME_DISPLAY", display, path=ctx.config_path)
        return display

    display_num = base_num
    if _x_display_socket(display_num).exists() or _x_display_lock(display_num).exists():
        chosen = None
        for cand in range(base_num + 1, base_num + 101):
            if not _x_display_socket(cand).exists() and not _x_display_lock(cand).exists():
                chosen = cand
                break
        if chosen is None:
            raise RuntimeError(f"no free X display number between :{base_num} and :{base_num + 100}")
        display_num = chosen

    xvfb = shutil.which("Xvfb")
    if not xvfb:
        raise RuntimeError("Xvfb is not installed (needed to start a virtual display on a headless machine)")

    display = f":{display_num}"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    unit_dir = (Path(xdg).expanduser() if xdg else Path.home() / ".config") / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_path = unit_dir / system.DISPLAY_UNIT
    unit_text = (
        "[Unit]\n"
        "Description=AGY at Home virtual display (Xvfb)\n"
        "\n"
        "[Service]\n"
        f"ExecStart={xvfb} {display} -screen 0 1280x800x24 -nolisten tcp\n"
        "Restart=on-failure\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    unit_path.write_text(unit_text)

    sc = shutil.which("systemctl") or "systemctl"
    subprocess.run([sc, "--user", "daemon-reload"], capture_output=True, text=True, timeout=15)
    subprocess.run([sc, "--user", "reset-failed", system.DISPLAY_UNIT], capture_output=True, text=True, timeout=15)
    r = subprocess.run([sc, "--user", "enable", system.DISPLAY_UNIT], capture_output=True, text=True, timeout=15)
    if r.returncode == 0:   # restart, not start: an already-running unit may have had a different display number
        r = subprocess.run([sc, "--user", "restart", system.DISPLAY_UNIT], capture_output=True, text=True, timeout=15)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"failed to start {system.DISPLAY_UNIT} (exit {r.returncode}): {detail}")

    deadline = time.monotonic() + timeout_s
    while not _x_display_answers(display_num):
        if time.monotonic() >= deadline:
            raise RuntimeError(f"virtual display {display} did not start within {int(timeout_s)}s ({system.DISPLAY_UNIT})")
        time.sleep(0.2)

    os.environ["AGY_AT_HOME_DISPLAY"] = display
    config.set_config_value("AGY_AT_HOME_DISPLAY", display, path=ctx.config_path)
    return display


def _saved_display_dead() -> bool:
    """A saved AGY_AT_HOME_DISPLAY (no real DISPLAY/WAYLAND_DISPLAY) whose X server isn't answering,
    e.g. after a reboot: start the virtual display again instead of failing to launch the browser."""
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return False
    m = re.fullmatch(r":(\d+)(?:\.\d+)?", os.environ.get("AGY_AT_HOME_DISPLAY", "").strip())
    return bool(m) and not _x_display_answers(int(m.group(1)))


def check_sign_in(ctx: SetupContext) -> tuple[bool, str]:
    acct = ctx.answers.get("account") or os.environ.get("AGY_AT_HOME_ACCOUNT")
    if not acct:
        return False, "Google account not configured"
    conf = config.read_env_file(ctx.config_path)
    if conf.get("AGY_AT_HOME_ACCOUNT") != acct:
        return False, f"AGY_AT_HOME_ACCOUNT not saved in {ctx.config_path}"
    return True, f"account {acct}"


def run_sign_in(ctx: SetupContext) -> None:
    from agy_at_home import bridge

    connector = ctx.answers.get("connector") or os.environ.get("AGY_AT_HOME_CONNECTOR") or DEFAULT_CONNECTOR
    headless_display = ""
    while True:
        if _is_headless() or _saved_display_dead():
            warn_line("No display detected (headless machine); using a virtual display for the bridge browser.")
            try:
                headless_display = _ensure_headless_display(ctx)
                ok_line(f"Virtual display ready on {headless_display}")
                if not ctx.agent:
                    _print_vnc_hint(headless_display)
            except Exception as e:
                if ctx.agent:
                    raise RuntimeError(f"Could not start virtual display: {e}") from e
                fail_line(f"Could not start virtual display: {e}")
                ctx.wait_enter("Fix the display issue and press Enter to retry... ")
                continue

        try:
            bridge.ensure_browser(interactive=True)
            ok_line("Bridge browser is running")
        except Exception as e:
            if ctx.agent:
                raise RuntimeError(f"Could not start the bridge browser: {e}") from e
            fail_line(f"Could not start the bridge browser: {e}")
            if headless_display or _is_headless():
                _print_vnc_hint(headless_display or system.DISPLAY_NUM)
            ctx.wait_enter("Fix the browser issue and press Enter to retry... ")
            continue

        _open_url_in_bridge_browser("https://gemini.google.com")
        detected = bridge.detect_signed_in_account()

        if ctx.agent:
            preferred = ctx.answers.get("account") or os.environ.get("AGY_AT_HOME_ACCOUNT", "")
            email = preferred or (detected or "")
            if not email or not detected:
                tell = [
                    "sign in to Google in the browser window that just opened (https://gemini.google.com).",
                    "Use a personal Google account (18+, US, Gemini Apps History on, English).",
                ]
                if headless_display or _is_headless():
                    disp = headless_display or os.environ.get("AGY_AT_HOME_DISPLAY") or system.DISPLAY_NUM
                    tell.append(
                        f"Headless display {disp}: run `x11vnc -display {disp} -localhost -nopw -once &` "
                        "and tunnel port 5900 over SSH to view it."
                    )
                raise _AgentPause(EXIT_NEEDS_HUMAN, "sign in to Google", tell_user=tell)
            print(f"Using Google account: {email} (to change, rerun with --account EMAIL)")
            try:
                probe = bridge.probe_account(email, connector)
            except Exception as e:
                raise _AgentPause(
                    EXIT_NEEDS_HUMAN,
                    "sign in to Google",
                    tell_user=[
                        f"sign in to {email} in the browser window (https://gemini.google.com).",
                        f"(Account check failed: {e})",
                    ],
                ) from e
            shown = probe.get("account") or email
            ok_line(f"Verified Google account: {shown}")
            ctx.answers["account"] = email
            ctx.answers["probe"] = probe
            config.set_config_value("AGY_AT_HOME_ACCOUNT", email, path=ctx.config_path)
            return

        email = ""
        if detected:
            if ctx.confirm(f"Signed in as {detected}. Use this account?", default=True):
                email = detected

        if not email:
            print("\nSign in to Google in the bridge browser window (https://gemini.google.com).")
            print("Use a personal Google account (18+, US, Gemini Apps History on, English).")
            ctx.wait_enter("Press Enter once you have signed in... ")
            detected2 = bridge.detect_signed_in_account()
            if detected2 and detected2.lower() != (detected or "").lower():
                email = detected2
            else:
                default_acct = ctx.answers.get("account") or os.environ.get("AGY_AT_HOME_ACCOUNT", "")
                prompt = f"Google account email to use{f' [{default_acct}]' if default_acct else ''}: "
                email = default_acct if (ctx.yes and default_acct) else ctx.ask(prompt, default=default_acct)
                if not email or "@" not in email:
                    fail_line("Please enter a valid email address.")
                    continue

        print(f"Checking account {email or 'default'} in the bridge browser...")
        try:
            probe = bridge.probe_account(email or "", connector)
        except Exception as e:
            fail_line(f"Account check failed: {e}", "Make sure you signed in to that account in the bridge browser.")
            continue

        shown = probe.get("account") or email
        ok_line(f"Verified Google account: {shown}")
        ctx.answers["account"] = email
        ctx.answers["probe"] = probe
        config.set_config_value("AGY_AT_HOME_ACCOUNT", email, path=ctx.config_path)
        return


# ---------------------------------------------------------------------------
# Step 5: Plan check
# ---------------------------------------------------------------------------

def check_plan(ctx: SetupContext) -> tuple[bool, str]:
    model = ctx.answers.get("model")
    if model in config.VALID_MODELS:
        return True, f"default model: {model}"
    return False, "plan not checked yet"


def run_plan(ctx: SetupContext) -> None:
    from agy_at_home import bridge

    probe = ctx.answers.get("probe")
    fresh = "sign_in" in getattr(ctx, "ran_steps", set())   # sign-in probed the account moments ago
    if not fresh or not isinstance(probe, dict) or "modes" not in probe:
        account = ctx.answers.get("account") or os.environ.get("AGY_AT_HOME_ACCOUNT", "")
        connector = ctx.answers.get("connector") or os.environ.get("AGY_AT_HOME_CONNECTOR") or DEFAULT_CONNECTOR
        probe = bridge.probe_account(account, connector)
        ctx.answers["probe"] = probe

    modes = probe.get("modes") or {}
    task_mode = bool(probe.get("task_mode"))

    avail = [m for m in ("deep", "code", "fast", "auto") if modes.get(m)]
    unavail = [m for m in ("deep", "code", "fast", "auto") if not modes.get(m)]
    ok_line(f"Available modes: {', '.join(avail) if avail else 'none'}")
    if unavail:
        warn_line(f"Unavailable modes: {', '.join(unavail)}")
    if task_mode:
        ok_line("Task mode: yes")
    else:
        warn_line("Task mode: no")

    paid = bool(modes.get("deep"))
    try:
        bridge.remember_plan(probe.get("account") or ctx.answers.get("account") or "", paid)
    except Exception:
        pass
    print()
    if paid:
        print("This account has a paid plan, so chats will use Neon (Deeper analysis).")
    else:
        print("Accounts without a paid Google AI plan only get Auto mode and no Task mode,")
        print("so chats on this account will use Auto.")
    print("The default model is \"best\": every chat checks the signed-in account and uses Neon on a")
    print("paid plan, Auto otherwise. If you switch Google accounts later, it adapts on its own.")
    chosen_model = "best"

    ctx.answers["model"] = chosen_model
    config.set_config_value("AGY_AT_HOME_MODEL", chosen_model, path=ctx.config_path)
    ok_line(f"Saved AGY_AT_HOME_MODEL={chosen_model} in {ctx.config_path}")


def migrate_model_default(config_path: Path | None = None, state_path: Path | None = None) -> bool:
    """Up to 0.7, setup saved AGY_AT_HOME_MODEL=deep (paid plan) or auto (free) once, so a later switch
    to another Google account broke chats. Turn that saved value into "best", once. A model the user
    picked themselves (different from what setup saved, or set after this ran) is left alone."""
    cfg = config_path or config_file_path()
    try:
        state = load_state(state_path)
        saved = state["answers"].get("model")
        if saved not in ("deep", "auto"):
            return False
        if config.read_env_file(cfg).get("AGY_AT_HOME_MODEL", "").strip().lower() != saved:
            return False
        config.set_config_value("AGY_AT_HOME_MODEL", "best", path=cfg, update_env=False)
        if os.environ.get("AGY_AT_HOME_MODEL") == saved and config._FROM_FILE.get("AGY_AT_HOME_MODEL") == saved:
            os.environ["AGY_AT_HOME_MODEL"] = "best"
            config._FROM_FILE["AGY_AT_HOME_MODEL"] = "best"
            config.DEFAULT_MODEL = "best"
        state["answers"]["model"] = "best"
        save_state(state, state_path)
        return True
    except (OSError, KeyError, TypeError, AttributeError):
        return False


# ---------------------------------------------------------------------------
# Step 6: Connect Gemini (your part)
# ---------------------------------------------------------------------------

def _read_oauth_ids(oauth_path: Path) -> tuple[set[str], set[str]]:
    """Return (refresh_token_ids, ids of clients that hold a refresh token) from <STATE_DIR>/oauth.json.

    A refresh token is replaced every time any connection renews, so a new token alone doesn't mean
    a new connector. Adding a custom app registers a new OAuth client, so setup watches client ids."""
    try:
        data = json.loads(oauth_path.read_text())
    except (OSError, ValueError):
        return set(), set()
    if not isinstance(data, dict):
        return set(), set()
    refresh = data.get("refresh")
    if not isinstance(refresh, dict):
        return set(), set()
    clients = {v.get("client_id") for v in refresh.values() if isinstance(v, dict) and v.get("client_id")}
    return set(refresh.keys()), clients


def _read_passphrase(state_dir: Path) -> str:
    try:
        return (state_dir / "passphrase").read_text().strip()
    except OSError:
        return "(run `agy-at-home server passphrase` to view)"


def _copy_to_clipboard(text: str) -> bool:
    cmd: list[str] | None = None
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        cmd = ["wl-copy"]
    elif os.environ.get("DISPLAY") and shutil.which("xclip"):
        cmd = ["xclip", "-selection", "clipboard"]
    elif os.environ.get("DISPLAY") and shutil.which("xsel"):
        cmd = ["xsel", "--clipboard", "--input"]
    if not cmd:
        return False
    try:
        r = subprocess.run(cmd, input=text.encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def format_connector_box(
    account: str,
    url_prefix: str,
    mcp_url: str,
    passphrase: str,
    connector_name: str,
    *,
    opened_in_browser: bool = True,
    copied_to_clipboard: bool = False,
) -> str:
    prefix = (url_prefix or DEFAULT_URL_PREFIX).rstrip("/")
    step2_note = '       (copied to the clipboard)  then "Next"' if copied_to_clipboard else '       then "Next"'
    open_line = (
        "The Connectors page is open in the browser window."
        if opened_in_browser
        else f"Open: {prefix}/customize/connectors"
    )
    lines = [
        f"Connect Gemini (your part), account {account}",
        open_line,
        '  1. Click "+" (Create custom app) at the top right',
        f'  2. MCP Server URL:  {mcp_url}',
        step2_note,
        '  3. Tick "I understand and accept…", then "Connect"',
        '  4. Google: "Link your Google Account and …": click "Agree and continue"',
        '  5. "Authorize AGY at Home" page from this machine:',
        f'       Passphrase:  {passphrase}      then "Authorize"',
        f'  6. "Save your custom app": App name:  {connector_name}     then "Connect"',
    ]
    return _render_box(lines)


def format_permissions_hint(url_prefix: str, connector_name: str) -> str:
    return _render_box([
        "Optional: let AGY at Home run tools without asking every time",
        "On the same Connectors page:",
        f'  Custom apps → {connector_name} → Available actions:',
        '  set "Read only" and "Write / delete" to "Allow"',
        '  (otherwise you\'ll be asked, and AGY at Home clicks "Allow once" for you)',
    ])


def _open_url_in_bridge_browser(url: str) -> bool:
    from agy_at_home import bridge
    # A new tab: "open" would navigate whatever tab is active, which may be one the user is working in.
    cmd = [*config.AGENT_BROWSER, "--session", "agyh-setup", "--cdp", str(config.CDP_PORT), "--pin-tab", "tab", "new", url]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=bridge._env())
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _verify_connector_name(ctx: SetupContext, account: str, connector_name: str) -> str:
    from agy_at_home import bridge

    while True:
        try:
            probe = bridge.probe_account(account, connector_name)
            ctx.answers["probe"] = probe
        except Exception as e:
            fail_line(f"Could not verify connector in Gemini: {e}")
            if not ctx.confirm("Retry verification?", default=True, safe_for_yes=False):
                return connector_name
            continue

        if probe.get("connector"):
            ok_line(f'"{connector_name}" is connected in Gemini')
            ctx.answers["connector"] = connector_name
            return connector_name

        fail_line(
            f'Connector "{connector_name}" was not found in Gemini\'s @ menu.',
            f'Either rename it to "{connector_name}" in Gemini, or enter the exact name you gave it.',
        )
        new_name = ctx.ask(f'Connector name (leave empty to re-check "{connector_name}"): ', default="")
        if new_name:
            connector_name = new_name
            ctx.answers["connector"] = connector_name
            config.set_config_value("AGY_AT_HOME_CONNECTOR", connector_name, path=ctx.config_path)
            ok_line(f"Saved AGY_AT_HOME_CONNECTOR={connector_name}")


def check_connector(ctx: SetupContext) -> tuple[bool, str]:
    state_dir = config.server_state_dir()
    refresh_ids, _ = _read_oauth_ids(state_dir / "oauth.json")
    if refresh_ids:
        return True, f"OAuth connected ({len(refresh_ids)} token(s))"
    return False, "no OAuth refresh token in oauth.json yet"


def run_connector(ctx: SetupContext) -> None:
    from agy_at_home import bridge

    state_dir = config.server_state_dir()
    oauth_path = state_dir / "oauth.json"
    account = ctx.answers.get("account") or os.environ.get("AGY_AT_HOME_ACCOUNT", "")
    connector_name = ctx.answers.get("connector") or os.environ.get("AGY_AT_HOME_CONNECTOR") or DEFAULT_CONNECTOR
    probe = ctx.answers.get("probe") or {}
    url_prefix = probe.get("url_prefix") or DEFAULT_URL_PREFIX
    public_url = ctx.answers.get("public_url") or config.server_install().get("env", {}).get("PUBLIC_URL", "")
    mcp_url = f"{public_url.rstrip('/')}/mcp"
    connectors_url = f"{url_prefix.rstrip('/')}/customize/connectors"

    initial_refresh, initial_clients = _read_oauth_ids(oauth_path)

    if ctx.agent:
        baseline = ctx.answers.get("connector_baseline_clients")
        has_new_client = isinstance(baseline, list) and bool(initial_clients - set(baseline))
        if has_new_client or (initial_refresh and baseline is None):
            try:
                checked = bridge.probe_account(account, connector_name)
                ctx.answers["probe"] = checked
            except Exception as e:
                checked = {}
                warn_line(f"Could not verify connector in Gemini ({e})")
            if checked.get("connector"):
                ok_line(f'"{connector_name}" is connected in Gemini')
                ctx.answers["connector"] = connector_name
                ctx.answers.pop("connector_baseline_clients", None)
                return
            if has_new_client:
                raise _AgentPause(
                    EXIT_NEEDS_HUMAN,
                    "finish adding the connector in Gemini",
                    tell_user=[
                        f'Gemini authorized your server, but "{connector_name}" was not found in Gemini\'s @ menu yet.',
                        f'Open {connectors_url} and make sure the custom app is saved with App name: {connector_name}',
                    ],
                )

        if baseline is None:
            ctx.answers["connector_baseline_clients"] = sorted(initial_clients)
            ctx.save()

        opened = _open_url_in_bridge_browser(connectors_url)
        copied = _copy_to_clipboard(mcp_url)
        open_note = (
            f"the Connectors page is open in the browser window ({connectors_url})."
            if opened
            else f"open {connectors_url} in the bridge browser (account {account})."
        )
        url_note = f"{mcp_url} (copied to clipboard)" if copied else mcp_url
        raise _AgentPause(
            EXIT_NEEDS_HUMAN,
            "add the custom connector in Gemini",
            tell_user=[
                open_note,
                '1. Click "+" (Create custom app) at the top right.',
                f'2. MCP Server URL: {url_note}, then click "Next".',
                '3. Tick "I understand and accept...", then click "Connect".',
                '4. Click "Agree and continue".',
                '5. Passphrase: run `agy-at-home server passphrase` in your own terminal to view it, enter it, then click "Authorize".',
                f'6. App name: {connector_name}, then click "Connect".',
                f'Optional: under Custom apps -> {connector_name} -> Available actions, set "Read only" and "Write / delete" to "Allow".',
            ],
        )

    passphrase = _read_passphrase(state_dir)
    if initial_refresh:
        if ctx.confirm("Gemini is already connected to this server. Keep it?", default=True):
            try:
                checked = bridge.probe_account(account, connector_name)
                ctx.answers["probe"] = checked
            except Exception as e:
                warn_line(f"Could not verify existing connector ({e}); continuing with the full flow.")
                checked = {}
            if checked.get("connector"):
                ok_line(f'"{connector_name}" is connected in Gemini')
                ctx.answers["connector"] = connector_name
                return
            warn_line(f'"{connector_name}" was not found in Gemini; continuing with the full connection flow.')

    opened = _open_url_in_bridge_browser(connectors_url)
    copied = _copy_to_clipboard(mcp_url)

    print()
    print(format_connector_box(
        account, url_prefix, mcp_url, passphrase, connector_name,
        opened_in_browser=opened, copied_to_clipboard=copied,
    ))
    print()

    start = time.monotonic()
    while True:
        _, cur_clients = _read_oauth_ids(oauth_path)
        if cur_clients - initial_clients:
            print()
            ok_line("Gemini authorized your server")
            ctx.wait_enter(f'Finish step 6 (name it "{connector_name}", click "Connect"), then press Enter... ')
            break
        elapsed = int(time.monotonic() - start)
        if sys.stdout.isatty():
            sys.stdout.write(f"\r  Waiting for Gemini… {elapsed}s (Ctrl+C to pause) ")
            sys.stdout.flush()
        time.sleep(ctx.poll_interval)

    connector_name = _verify_connector_name(ctx, account, connector_name)
    print()
    print(format_permissions_hint(url_prefix, connector_name))
    if not ctx.yes:
        ctx.wait_enter("Press Enter to continue... ")


# ---------------------------------------------------------------------------
# Step 7: Live test
# ---------------------------------------------------------------------------

def check_live_test(ctx: SetupContext) -> tuple[bool, str]:
    if "live_test" in ctx.state.get("done", []):
        return True, "live test passed"
    return False, "not run yet"


def run_live_test(ctx: SetupContext) -> None:
    while True:
        print("Running live end-to-end test (same as `agy-at-home doctor --live`)...")
        report = doctor.Report()
        doctor.live_test(report, bridge_ok=True, timeout=AGENT_LIVE_TEST_TIMEOUT if ctx.agent else 300)
        if report.fails == 0:
            ok_line("Live test passed!")
            break
        fail_line(
            "Live test failed.",
            'If Gemini kept asking for permission, set the app\'s "Available actions" to "Allow" '
            '(Customize → Connectors → Custom apps → the app).',
        )
        if ctx.agent or not ctx.confirm("Retry live test?", default=True, safe_for_yes=False):
            raise RuntimeError("live test failed")

    print()
    print(_bold("Setup complete!"))
    print(f"  Public URL:  {ctx.answers.get('public_url', '')}")
    print(f"  Access mode: {ctx.answers.get('access_mode', 'full')}")
    print(f"  Account:     {ctx.answers.get('account', '')}")
    print(f"  Model:       {ctx.answers.get('model', config.DEFAULT_MODEL)}")
    print(f"  Connector:   {ctx.answers.get('connector', DEFAULT_CONNECTOR)}")
    print()
    print("Next steps:")
    print('  agy-at-home ask "summarize this repo"')

    from agy_at_home import cli
    has_t3 = (Path.home() / ".t3" / "userdata" / "settings.json").is_file()
    has_zed = (Path.home() / ".config" / "zed" / "settings.json").is_file()
    if has_t3:
        print()
        cli.print_config("t3")
    if has_zed:
        print()
        cli.print_config("zed")
    if not has_t3 and not has_zed:
        print("  agy-at-home config t3      # T3 Code settings snippet")
        print("  agy-at-home config zed     # Zed settings snippet")


STEPS: list[Step] = [
    Step("requirements", "Requirements", check_requirements, run_requirements),
    Step("access_url", "Access & public URL", check_access_url, run_access_url),
    Step("server", "MCP server", check_server, run_server),
    Step("sign_in", "Google sign-in", check_sign_in, run_sign_in),
    Step("plan", "Plan check", check_plan, run_plan),
    Step("connector", "Connect Gemini (your part)", check_connector, run_connector),
    Step("live_test", "Live test", check_live_test, run_live_test),
]

_STEP_ALIASES = {
    "access": "access_url",
    "public_url": "access_url",
}


def _resolve_step_index(token: str) -> int | None:
    if token.isdigit():
        idx = int(token) - 1
        if 0 <= idx < len(STEPS):
            return idx
        return None
    low = token.strip().lower()
    low = _STEP_ALIASES.get(low, low)
    for i, step in enumerate(STEPS):
        if step.name == low:
            return i
    return None


def _step_needs_human(step_name: str, done: bool) -> bool:
    if done:
        return False
    if step_name in ("access_url", "sign_in", "connector"):
        return True
    if step_name == "requirements":
        return not system.can_sudo_noninteractive()
    return False


def build_status_dict(state: dict[str, Any], state_path: Path, config_path: Path) -> dict[str, Any]:
    """Build machine-readable setup status for `--status --json`."""
    ctx = SetupContext(state=state, state_path=state_path, config_path=config_path, agent=True)
    state_done = set(state.get("done") or [])
    steps_out: list[dict[str, Any]] = []
    next_step: str | None = None
    next_needs_human = False

    for i, step in enumerate(STEPS, 1):
        try:
            passed, msg = step.check(ctx)
        except Exception as e:
            passed, msg = False, str(e)
        is_done = (step.name in state_done) and bool(passed)
        needs_human = _step_needs_human(step.name, is_done)
        steps_out.append({
            "index": i,
            "name": step.name,
            "title": step.title,
            "done": is_done,
            "message": msg,
            "needs_human": needs_human,
        })
        if next_step is None and not is_done:
            next_step = step.name
            next_needs_human = needs_human

    answers = state.get("answers") or {}
    safe_answers = {
        k: answers[k]
        for k in ("access_mode", "workspace", "tunnel_type", "public_url", "port", "account", "model", "connector")
        if answers.get(k) not in (None, "")
    }
    return {
        "version": VERSION,
        "completed": next_step is None and bool(state.get("completed")),
        "steps": steps_out,
        "next_step": next_step,
        "needs_human": next_needs_human,
        "answers": safe_answers,
    }


def print_status_json(state: dict[str, Any], state_path: Path, config_path: Path) -> None:
    print(json.dumps(build_status_dict(state, state_path, config_path), indent=2))


def print_status(state: dict[str, Any]) -> None:
    done = set(state.get("done") or [])
    print(f"agy-at-home {VERSION} setup status:")
    for i, step in enumerate(STEPS, 1):
        mark = _green("✓") if step.name in done else " "
        label = "done" if step.name in done else "pending"
        print(f"  [{mark}] {i}. {step.title:<26} ({step.name}) — {label}")
    answers = state.get("answers") or {}
    if answers.get("public_url"):
        print(f"\n  Public URL: {answers['public_url']}")
    if answers.get("account"):
        print(f"  Account:    {answers['account']}")
    if answers.get("model"):
        print(f"  Model:      {answers['model']}")


def _print_overview() -> None:
    print(f"AGY at Home {VERSION} setup (about 5 minutes)")
    print("Setup installs what's missing, gives this machine a public HTTPS address and starts the server.")
    print("It asks for your sudo password when a step needs root. Press Enter to accept each default.")
    print("You only do three things yourself, in a browser:")
    print("  • sign in to Tailscale (and approve Funnel if Tailscale asks)")
    print("  • sign in to Google in the browser window setup opens")
    print("  • add the connector in Gemini (setup shows each click)")
    print('Ctrl+C any time; run "agy-at-home setup" again to continue.')


def _print_agent_pause(idx: int, total: int, step: Step, pause: _AgentPause) -> None:
    print()
    if pause.exit_code == EXIT_NEEDS_SUDO:
        print("AGY-AT-HOME SETUP: NEEDS SUDO")
        print(f"Step {idx}/{total} {step.name}: {pause.summary}")
        print("Tell the user: run this command in your own terminal:")
        print(pause.sudo_cmd)
    else:
        print("AGY-AT-HOME SETUP: WAITING FOR YOU")
        print(f"Step {idx}/{total} {step.name}: {pause.summary}")
        if pause.tell_user:
            print(f"Tell the user: {pause.tell_user[0]}")
            for extra in pause.tell_user[1:]:
                print(f"  {extra}")
    print("Then run again: agy-at-home setup --agent")


def _print_agent_error(idx: int, total: int, step: Step, err: Exception) -> None:
    print()
    print("AGY-AT-HOME SETUP: ERROR")
    print(f"Step {idx}/{total} {step.name}: {err}")
    print("Run: agy-at-home doctor")


def _env_agent_enabled() -> bool:
    return os.environ.get("AGY_AT_HOME_AGENT", "").strip().lower() in ("1", "true", "yes")


def run_setup(
    *,
    restart: bool = False,
    from_step: str | None = None,
    status_only: bool = False,
    status_json: bool = False,
    yes: bool = False,
    agent: bool | None = None,
    tunnel: str | None = None,
    account: str | None = None,
    port: int | None = None,
    state_path: Path | None = None,
    config_path: Path | None = None,
    poll_interval: float = POLL_INTERVAL_SECONDS,
    health_timeout: float = HEALTH_TIMEOUT_SECONDS,
    input_fn: Callable[[str], str] = input,
    is_tty: bool | None = None,
) -> int:
    root_rc = system.refuse_root("agy-at-home setup")
    if root_rc is not None:
        return root_rc

    s_path = state_path or setup_state_path()
    c_path = config_path or config_file_path()
    state = load_state(s_path)

    if status_only:
        if status_json:
            print_status_json(state, s_path, c_path)
        else:
            print_status(state)
        return 0

    agent_mode = _env_agent_enabled() if agent is None else bool(agent)

    if not agent_mode:
        tty = sys.stdin.isatty() if is_tty is None else is_tty
        if not tty:
            print_status(state)
            print('\nRun "agy-at-home setup" in an interactive terminal (or pass --agent for non-interactive mode).', file=sys.stderr)
            return 2

    if restart:
        state = {"version": STATE_VERSION, "done": [], "answers": {}, "completed": False, "updated": _now_iso()}
        save_state(state, s_path)

    if from_step is not None:
        start_idx = _resolve_step_index(from_step)
        if start_idx is None:
            names = ", ".join(s.name for s in STEPS)
            print(f"Unknown step {from_step!r}. Valid steps (or 1-{len(STEPS)}): {names}", file=sys.stderr)
            return 2
        keep = {s.name for s in STEPS[:start_idx]}
        state["done"] = [name for name in state.get("done", []) if name in keep]
        state["completed"] = False
        save_state(state, s_path)

    # Apply explicit CLI overrides (--tunnel, --account, --port).
    answers = state["answers"]
    if tunnel is not None:
        if answers.get("tunnel_type") != tunnel:
            answers["tunnel_type"] = tunnel
            state["done"] = [n for n in state.get("done", []) if n == "requirements"]
            state["completed"] = False
    if port is not None:
        if answers.get("port") != port:
            answers["port"] = port
            state["done"] = [n for n in state.get("done", []) if n == "requirements"]
            state["completed"] = False
    if account is not None:
        if answers.get("account") != account:
            answers["account"] = account
            keep_before_sign_in = {"requirements", "access_url", "server"}
            state["done"] = [n for n in state.get("done", []) if n in keep_before_sign_in]
            state["completed"] = False

    ctx = SetupContext(
        state=state,
        state_path=s_path,
        config_path=c_path,
        yes=yes or agent_mode,
        agent=agent_mode,
        poll_interval=poll_interval,
        health_timeout=min(health_timeout, AGENT_HEALTH_TIMEOUT) if agent_mode else health_timeout,
        input_fn=input_fn,
    )

    global _PLAIN_MODE
    prev_plain = _PLAIN_MODE
    if agent_mode:
        _PLAIN_MODE = True

    try:
        done_indices = [i for i, s in enumerate(STEPS, 1) if s.name in state.get("done", [])]
        if agent_mode:
            print(f"AGY at Home {VERSION} setup (agent mode)")
        elif done_indices:
            summary = _format_done_range(done_indices)
            print(f'Resuming setup ({summary}). Press Ctrl+C any time; run "agy-at-home setup" again to continue.')
        else:
            _print_overview()

        total = len(STEPS)
        ran = ctx.ran_steps
        for idx, step in enumerate(STEPS, 1):
            try:
                # Once a step is (re)done, later steps may depend on what changed: redo them too.
                if step.name in state["done"] and not ran:
                    passed, detail = step.check(ctx)
                    if passed:
                        ok_line(f"Step {idx} of {total}: {step.title} — {detail}")
                        continue
                    warn_line(f"Step {idx} of {total}: {step.title} needs attention ({detail}) — re-running.")
                later = {s.name for s in STEPS[idx - 1:]}
                state["done"] = [n for n in state["done"] if n not in later]
                ctx.save()
                ran.add(step.name)

                if agent_mode:
                    print(f"\nStep {idx}/{total} {step.name}: {step.title}")
                else:
                    print(f"\n{_bold(f'Step {idx} of {total}: {step.title}')}")
                step.run(ctx)
                if step.name not in state["done"]:
                    state["done"].append(step.name)
                ctx.save()
            except _AgentPause as pause:
                ctx.save()
                _print_agent_pause(idx, total, step, pause)
                return pause.exit_code
            except (KeyboardInterrupt, EOFError):
                ctx.save()
                print(f'\nSetup paused at step {idx} ({step.title}). Run "agy-at-home setup" to continue.')
                return 130
            except Exception as e:   # a step gave up (e.g. server install failed): keep progress, no traceback
                ctx.save()
                if agent_mode:
                    _print_agent_error(idx, total, step, e)
                    return EXIT_AGENT_ERROR
                fail_line(f"Step {idx} of {total} ({step.title}) stopped: {e}",
                          'Fix the problem above, then run "agy-at-home setup" to continue from this step.')
                return 1

        state["completed"] = True
        ctx.save()
        if agent_mode:
            print("\nAGY-AT-HOME SETUP: DONE")
        return 0
    finally:
        _PLAIN_MODE = prev_plain


def main(argv: list[str] | None = None) -> int:
    epilog = (
        "Exit codes (agent mode / --agent or AGY_AT_HOME_AGENT=1):\n"
        "  0   All setup steps completed.\n"
        "  2   Bad flags (or interactive setup run without a TTY).\n"
        "  10  Needs sudo: user must run the printed command in their own terminal, then rerun.\n"
        "  11  Needs a human action in a browser (Tailscale login/Funnel, Google sign-in, connector), then rerun.\n"
        "  12  Error during setup (run `agy-at-home doctor`).\n"
    )
    p = argparse.ArgumentParser(
        prog="agy-at-home setup",
        description="Guided, resumable setup from a fresh install to a working connector.",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--restart", action="store_true", help="forget saved answers and start over")
    p.add_argument("--from", dest="from_step", default=None, metavar="STEP",
                   help="redo setup starting from STEP (name or number 1-7)")
    p.add_argument("--status", action="store_true", help="print step status and exit")
    p.add_argument("--json", dest="status_json", action="store_true",
                   help="with --status, print machine-readable JSON status")
    p.add_argument("--yes", "-y", action="store_true", help="accept defaults where safe (still waits for human-only actions)")
    p.add_argument("--agent", action="store_true",
                   help="non-interactive agent mode (no TTY, no input(), exits 10/11/12/0; also AGY_AT_HOME_AGENT=1)")
    p.add_argument("--tunnel", choices=("tailscale", "cloudflare"), default=None,
                   help="tunnel type to use (default: tailscale)")
    p.add_argument("--account", default=None, metavar="EMAIL",
                   help="Google account email to use")
    p.add_argument("--port", type=int, default=None, metavar="N",
                   help=f"local MCP server port (default: {DEFAULT_PORT})")
    try:
        args = p.parse_args(argv)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else 2

    if args.status_json and not args.status:
        print("agy-at-home setup: --json requires --status", file=sys.stderr)
        return 2
    if args.port is not None and not (1 <= args.port <= 65535):
        print("agy-at-home setup: --port must be between 1 and 65535", file=sys.stderr)
        return 2

    agent_flag = True if args.agent else None
    return run_setup(
        restart=args.restart,
        from_step=args.from_step,
        status_only=args.status,
        status_json=args.status_json,
        yes=args.yes,
        agent=agent_flag,
        tunnel=args.tunnel,
        account=args.account,
        port=args.port,
    )
