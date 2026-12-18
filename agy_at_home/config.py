"""Configuration loading, cache paths, and MCP server discovery."""

import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

DOCS = "https://github.com/rohan-patnaik/neonloop/blob/main/docs/setup.md"
CONFIG = Path(
    os.environ.get("AGY_AT_HOME_CONFIG")
    or Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "agy-at-home/config"
).expanduser()


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=VALUE lines, shell style: '#' comments, optional 'export ', optional quotes, ~ and $VARS."""
    out: dict[str, str] = {}
    try:
        text = Path(path).expanduser().read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = (x.strip() for x in line.split("=", 1))
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
            v = v[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            out[k] = os.path.expandvars(":".join(os.path.expanduser(x) for x in v.split(":")))
    return out


# The config file fills in whatever the environment doesn't set, and everything in it (bridge
# settings too) is exported to child processes, so no wrapper script is needed. AGY_AT_HOME_PATH
# is put in front of PATH: ACP clients started from a desktop launcher often have a short PATH.
_FROM_FILE: dict[str, str] = {}      # what this process took from the config file at startup
for _k, _v in read_env_file(CONFIG).items():
    if _k not in os.environ:
        os.environ[_k] = _v
        _FROM_FILE[_k] = _v
if os.environ.get("AGY_AT_HOME_PATH"):
    os.environ["PATH"] = os.environ["AGY_AT_HOME_PATH"] + os.pathsep + os.environ.get("PATH", "")

CACHE_DIR = Path(os.environ.get("AGY_AT_HOME_CACHE") or str(Path.home() / ".cache/agy-at-home")).expanduser()
SESS_DIR = CACHE_DIR / "sessions"
ACTIVE_DIR = CACHE_DIR / "active"
CLI_LAST_DIR = CACHE_DIR / "cli-last"
AGENT_LOG = CACHE_DIR / "agent.log"

TIMEOUT = os.environ.get("AGY_AT_HOME_TIMEOUT", "3600")
WINDOW = os.environ.get("AGY_AT_HOME_WINDOW", "0")
# "best": Neon (Deeper analysis) when the signed-in account has a paid plan, Auto when it doesn't.
# The bridge checks this at the start of every chat, so switching Google accounts just works.
NEON_EFFORTS = ("neon-low", "neon-medium", "neon-high")
VALID_MODELS = ("best", *NEON_EFFORTS, "deep", "fast", "auto", "code")
FALLBACK_MODEL = "best"
_raw_model = os.environ.get("AGY_AT_HOME_MODEL", FALLBACK_MODEL).strip().lower()
DEFAULT_MODEL = _raw_model if _raw_model in VALID_MODELS else FALLBACK_MODEL
CDP_PORT = os.environ.get("AGY_AT_HOME_CDP_PORT", "9226")
AGENT_BROWSER = shlex.split(os.environ.get("AGY_AT_HOME_AGENT_BROWSER", "agent-browser"))

_DEFAULT_BRIDGE = [sys.executable, "-I", str(Path(__file__).resolve().parent / "bridge.py")]
BRIDGE_CMD = (
    shlex.split(os.environ["AGY_AT_HOME_BRIDGE"])
    if os.environ.get("AGY_AT_HOME_BRIDGE")
    else _DEFAULT_BRIDGE
)


def private_dir(path: Path) -> Path:
    """Create a folder of ours, mode 700. The cache holds files this process (which runs outside the
    server's sandbox) writes on every turn, so nothing in it may be a symlink planted by the model."""
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise OSError(f"{path} is not a plain folder")
    if path.stat().st_mode & 0o077:
        os.chmod(path, 0o700)   # folders made by older versions were group/world readable
    return path


def write_private(path: Path, text: str) -> None:
    """Replace a file atomically. os.replace swaps the name itself, so a symlink there is replaced, not followed."""
    private_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)
    os.replace(tmp, path)


def append_private(path: Path, text: str) -> None:
    private_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        os.write(fd, text.encode())
    finally:
        os.close(fd)


_CONFIG_KEY_RE = re.compile(r"AGY_AT_HOME_[A-Z][A-Z0-9_]*")


def valid_config_key(key: str) -> bool:
    """Return True if key is a valid AGY_AT_HOME_* setting name."""
    return bool(_CONFIG_KEY_RE.fullmatch(key))


def set_config_value(key: str, value: str, path: Path | None = None, update_env: bool = True) -> Path:
    """Atomically set KEY=VALUE in the user config file, preserving comments and other entries."""
    target = Path(path).expanduser() if path is not None else CONFIG
    try:
        existing = target.read_text()
    except OSError:
        existing = ""
    lines = existing.splitlines()
    pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if pattern.match(line):
            if not replaced:   # first occurrence is replaced; later duplicates (which would win) are dropped
                new_lines.append(f"{key}={value}")
                replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.append(f"{key}={value}")
    write_private(target, "\n".join(new_lines) + "\n")
    if update_env:
        os.environ[key] = value
        if key == "AGY_AT_HOME_MODEL" and value in VALID_MODELS:
            global DEFAULT_MODEL
            DEFAULT_MODEL = value
    return target


def unset_config_value(key: str, path: Path | None = None, update_env: bool = True) -> bool:
    """Atomically remove KEY=... from the user config file. Returns True if a line was removed."""
    target = Path(path).expanduser() if path is not None else CONFIG
    removed = False
    try:
        existing = target.read_text()
    except OSError:
        existing = ""
    if existing:
        lines = existing.splitlines()
        pattern = re.compile(rf"^\s*(?:export\s+)?{re.escape(key)}\s*=")
        new_lines: list[str] = []
        for line in lines:
            if pattern.match(line):
                removed = True
            else:
                new_lines.append(line)
        if removed:
            body = ("\n".join(new_lines) + "\n") if new_lines else ""
            write_private(target, body)
    if update_env:
        os.environ.pop(key, None)
        if key == "AGY_AT_HOME_MODEL":
            global DEFAULT_MODEL
            DEFAULT_MODEL = FALLBACK_MODEL
    return removed


def child_env() -> dict[str, str]:
    """The environment for a bridge run: os.environ, but with the config file read again.

    An ACP client (T3 Code, Zed) keeps one agent process running for hours. Without this, settings
    changed later with `agy-at-home browser use`, `account use`, `model` or `config set` wouldn't
    reach it until it restarted. Values set in the real environment still win."""
    env = dict(os.environ)
    for key, value in _FROM_FILE.items():
        if env.get(key) == value:          # came from the file at startup and wasn't changed since
            env.pop(key)
    for key, value in read_env_file(CONFIG).items():
        env.setdefault(key, value)
    return env


def current_default_model() -> str:
    """The default model as the config file says now (see child_env); "best" if unset or invalid."""
    raw = child_env().get("AGY_AT_HOME_MODEL", FALLBACK_MODEL).strip().lower()
    return raw if raw in VALID_MODELS else FALLBACK_MODEL


DOCUMENTED_KEYS: tuple[tuple[str, str], ...] = (
    ("AGY_AT_HOME_PATH", ""),
    ("AGY_AT_HOME_SERVER_UNIT", "agy-at-home-server"),
    ("AGY_AT_HOME_SERVER_DIR", ""),
    ("AGY_AT_HOME_SERVER_ENV", "~/.config/agy-at-home/server.env"),
    ("AGY_AT_HOME_ACTIVITY", "~/.local/state/agy-at-home/activity.jsonl"),
    ("AGY_AT_HOME_BRIDGE", " ".join(_DEFAULT_BRIDGE)),
    ("AGY_AT_HOME_AGENT_BROWSER", "agent-browser"),
    ("AGY_AT_HOME_ACCOUNT", ""),
    ("AGY_AT_HOME_CONNECTOR", "AGY at Home"),
    ("AGY_AT_HOME_BROWSER", "(auto-detect)"),
    ("AGY_AT_HOME_BROWSER_PROFILE", "~/.config/agy-at-home/browser-profile"),
    ("AGY_AT_HOME_CDP_PORT", "9226"),
    ("AGY_AT_HOME_DISPLAY", ""),
    ("AGY_AT_HOME_BROWSER_ARGS", ""),
    ("AGY_AT_HOME_STRIP_PROXY", ""),
    ("AGY_AT_HOME_SKIP_SERVER_CHECK", ""),
    ("AGY_AT_HOME_MODEL", "best"),
    ("AGY_AT_HOME_TIMEOUT", "3600"),
    ("AGY_AT_HOME_WINDOW", "0"),
    ("AGY_AT_HOME_PAGE_WAIT", "60"),
    ("AGY_AT_HOME_TASK_WAIT", "30"),
    ("AGY_AT_HOME_CACHE", "~/.cache/agy-at-home"),
)


def debug(msg: str) -> None:
    try:
        append_private(AGENT_LOG, f"{time.strftime('%F %T')} [{os.getpid()}] {msg}\n")
    except OSError:
        pass


SANDBOX_PATH = "/workspace"   # where a sandboxed server shows its folder to the model (server.py)
_SANDBOX_ROOT: list = []


def sandbox_root() -> str | None:
    """The host folder a sandboxed server exposes as /workspace, or None for a full-access server."""
    if not _SANDBOX_ROOT:
        env = server_install().get("env", {})
        ws = env.get("WORKSPACE")
        _SANDBOX_ROOT.append(None if env.get("ACCESS") == "full" or not ws
                             else os.path.realpath(os.path.expanduser(ws)))
    return _SANDBOX_ROOT[0]


def to_model_path(host: str) -> str | None:
    """How the model sees a host path: unchanged in full mode, /workspace/... in a sandbox, None if hidden."""
    root = sandbox_root()
    if root is None:
        return host
    host = os.path.realpath(host)
    if host == root:
        return SANDBOX_PATH
    if host.startswith(root + "/"):
        return SANDBOX_PATH + host[len(root):]
    return None


def to_host_path(path: str) -> str:
    """The host path for a path the model used (/workspace/... or relative in a sandbox)."""
    root = sandbox_root()
    if root is None:
        return path
    if path == SANDBOX_PATH or path.startswith(SANDBOX_PATH + "/"):
        return root + path[len(SANDBOX_PATH):]
    if not path.startswith("/"):
        return os.path.join(root, path)
    return path


def server_install() -> dict:
    """Locate the MCP server through its systemd user unit: folder, env file, settings.

    AGY_AT_HOME_SERVER_UNIT names the unit (default agy-at-home-server);
    AGY_AT_HOME_SERVER_DIR and AGY_AT_HOME_SERVER_ENV override the folder and env file.
    """
    unit = os.environ.get("AGY_AT_HOME_SERVER_UNIT", "agy-at-home-server")
    info: dict = {"unit": unit, "unit_found": False, "dir": None, "env_file": None}
    unit_env: dict[str, str] = {}
    try:
        r = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "LoadState",
             "-p", "WorkingDirectory", "-p", "EnvironmentFiles", "-p", "Environment"],
            capture_output=True, text=True, timeout=5,
        )
        props = dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
        if props.get("LoadState") == "loaded":
            info["unit_found"] = True
            info["dir"] = props.get("WorkingDirectory") or None
            if props.get("EnvironmentFiles"):
                info["env_file"] = props["EnvironmentFiles"].split()[0].lstrip("-")
            # Settings written into the unit itself (Environment=), as older installs did
            for item in shlex.split(props.get("Environment", "")):
                key, sep, value = item.partition("=")
                if sep:
                    unit_env[key] = value
    except (OSError, subprocess.SubprocessError):
        pass
    if os.environ.get("AGY_AT_HOME_SERVER_DIR"):
        info["dir"] = os.path.expanduser(os.environ["AGY_AT_HOME_SERVER_DIR"])
    if os.environ.get("AGY_AT_HOME_SERVER_ENV"):
        info["env_file"] = os.path.expanduser(os.environ["AGY_AT_HOME_SERVER_ENV"])
    conf = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    info["env_file"] = info["env_file"] or str(conf / "agy-at-home/server.env")
    info["env"] = {**unit_env, **read_env_file(Path(info["env_file"]))}   # systemd: the file wins
    return info


def server_state_dir(info: dict | None = None) -> Path:
    """Server STATE_DIR from server.env, defaulting to ~/.local/state/agy-at-home."""
    if info is None:
        info = server_install()
    raw = info["env"].get("STATE_DIR")
    if raw:
        p = Path(raw).expanduser()
        if p.is_absolute() or not info.get("dir"):
            return p
        return Path(info["dir"]) / p
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state_home / "agy-at-home"


_activity: Path | None = None


def activity_path() -> Path:
    """Server activity log: $AGY_AT_HOME_ACTIVITY, else <server STATE_DIR>/activity.jsonl."""
    global _activity
    if _activity is None:
        if os.environ.get("AGY_AT_HOME_ACTIVITY"):
            _activity = Path(os.path.expanduser(os.environ["AGY_AT_HOME_ACTIVITY"]))
        else:
            _activity = server_state_dir() / "activity.jsonl"
    return _activity
