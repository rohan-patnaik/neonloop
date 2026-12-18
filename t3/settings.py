"""Settings for the optional NeonLoop T3 Code adapter.

Values come from the environment first, then a private KEY=VALUE file (by
default ``~/.config/neonloop/config``). The file is not part of this repository,
so a Google account address never ends up in a commit.

Example ``~/.config/neonloop/config`` (mode 600)::

    NEONLOOP_ACCOUNT=you@example.com
    NEONLOOP_ARTIFACTS=/path/to/runtime
    NEONLOOP_PROFILE=~/.local/share/neonloop/browser
    NEONLOOP_BROWSER=/usr/lib/chromium/chromium
    NEONLOOP_BASES=~/Work:/Code

Nothing here is required for the default AGY at Home ACP provider.
"""

import os
import re
from pathlib import Path

HOME = Path.home()
DEFAULT_BROWSER = "/usr/lib/chromium/chromium"
DEFAULT_ARTIFACTS = HOME / ".local/share/neonloop/artifacts"
DEFAULT_PROFILE = HOME / ".local/share/neonloop/browser"
DEFAULT_BASES = (
    HOME / "Work",
    Path("/Code"),
    HOME / ".t3/worktrees",
    HOME / ".local/share/codex-worktrees",
)

_cache: dict[str, str] | None = None


def config_path() -> Path:
    """The private settings file. ``NEONLOOP_CONFIG`` overrides its location."""
    configured = os.environ.get("NEONLOOP_CONFIG")
    if configured:
        return Path(configured).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
    return base / "neonloop/config"


def read_config(path: Path | str | None = None) -> dict[str, str]:
    """Read KEY=VALUE lines: comments, optional ``export``, quotes, ``~`` and ``$VARS``."""
    target = Path(path or config_path()).expanduser()
    try:
        lines = target.read_text().splitlines()
    except OSError:
        return {}
    values: dict[str, str] = {}
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            values[key] = os.path.expandvars(os.path.expanduser(value))
    return values


def _config() -> dict[str, str]:
    global _cache
    if _cache is None:
        _cache = read_config()
    return _cache


def reload() -> None:
    """Forget the cached file, for tests or after editing the config."""
    global _cache
    _cache = None


def value(name: str, default: str = "") -> str:
    if name in os.environ:
        return os.environ[name]
    return _config().get(name, default)


def account() -> str:
    """The Google account signed into the dedicated profile."""
    address = value("NEONLOOP_ACCOUNT").strip()
    if "@" not in address:
        raise RuntimeError(
            "Set NEONLOOP_ACCOUNT in " + str(config_path()) + " before prompting."
        )
    return address


def artifacts() -> Path:
    """The mounted runtime image (or any writable folder with the same layout)."""
    return Path(value("NEONLOOP_ARTIFACTS", str(DEFAULT_ARTIFACTS))).expanduser()


def profile() -> Path:
    """The dedicated Chromium profile used for the signed-in Gemini session."""
    return Path(value("NEONLOOP_PROFILE", str(DEFAULT_PROFILE))).expanduser()


def browser() -> str:
    return value("NEONLOOP_BROWSER", DEFAULT_BROWSER)


def bases() -> tuple[Path, ...]:
    """Project folders T3 may pass to this adapter."""
    raw = value("NEONLOOP_BASES")
    if raw:
        return tuple(Path(item).expanduser() for item in raw.split(os.pathsep) if item)
    return (*DEFAULT_BASES, artifacts() / "workspace")


def login_hint() -> str:
    return (
        "Run ~/.local/bin/neonloop-login, sign into the configured Gemini account "
        "and close the login window."
    )
