"""Self-update for AGY at Home (`agy-at-home update`).

Stdlib only. Never discards uncommitted changes or local commits in the source checkout.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from agy_at_home import VERSION, config, setup, system

REPO_OWNER = "rohan-patnaik"
REPO_NAME = "neonloop"
LEGACY_REPO_NAMES = (REPO_NAME,)
REPO_HTTPS_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}.git"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}/releases/latest"

API_TIMEOUT = 10
GIT_TIMEOUT = 60
MAX_COMMIT_LINES = 20
HEALTH_TIMEOUT_SECONDS = 15.0
HEALTH_POLL_SECONDS = 0.5

EXIT_OK = 0
EXIT_UPDATE_AVAILABLE = 1
EXIT_USAGE = 2
EXIT_NEEDS_SUDO = 10
EXIT_ERROR = 12

HELP = f"""agy-at-home update: check for and install AGY at Home updates (installed: {VERSION}).

Usage:
  agy-at-home update [options]

Options:
  --check        Check for a newer release without installing anything
  --to vX.Y.Z    Install a specific release tag (e.g. --to v0.7.0)
  --main         Update to the latest commit on the main branch
  -f, --force    Reinstall even if already on the target version
  -y, --yes      Skip the confirmation prompt
  --agent        Non-interactive agent mode (implies --yes; also AGY_AT_HOME_AGENT=1)
  -h, --help     Show this help message and exit

Examples:
  agy-at-home update --check
  agy-at-home update
  agy-at-home update --yes
  agy-at-home update --to v0.7.0
  agy-at-home update --main
  agy-at-home update --agent

Exit codes:
  0   Updated, or already up to date
  1   Update available (only with --check)
  2   Bad usage (or non-interactive stdin without --yes/--agent, or run as root)
  10  Needs sudo in agent mode (run the printed command in your own terminal)
  12  Error (network/git failure, dirty checkout, install or health check failure)
"""

_VERSION_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)$")
_TAG_REF_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
_INIT_VERSION_RE = re.compile(r'^VERSION\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)


def _env_agent_enabled() -> bool:
    return os.environ.get("AGY_AT_HOME_AGENT", "").strip().lower() in ("1", "true", "yes")


def _shell_single_quote(value: str) -> str:
    """POSIX single-quoted shell literal."""
    return "'" + value.replace("'", "'\\''") + "'"


def parse_version(tag: str) -> tuple[int, ...] | None:
    """Parse 'v0.6.0' or '0.6.0' into a numeric tuple (0, 6, 0), or None if invalid."""
    if not isinstance(tag, str):
        return None
    m = _VERSION_RE.fullmatch(tag.strip())
    if not m:
        return None
    return tuple(int(part) for part in m.group(1).split("."))


def compare_versions(a: str, b: str) -> int:
    """Compare two version strings numerically. Returns -1 if a < b, 0 if a == b, 1 if a > b."""
    va = parse_version(a)
    vb = parse_version(b)
    if va is None:
        raise ValueError(f"invalid version: {a!r}")
    if vb is None:
        raise ValueError(f"invalid version: {b!r}")
    width = max(len(va), len(vb))
    pa = va + (0,) * (width - len(va))
    pb = vb + (0,) * (width - len(vb))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def normalize_tag(raw: str) -> str | None:
    """Validate and normalize a release tag like 'v0.7.0' or '0.7.0' -> 'v0.7.0'."""
    if not isinstance(raw, str):
        return None
    m = _TAG_REF_RE.fullmatch(raw.strip())
    if not m:
        return None
    return f"v{m.group(1)}"


def is_agy_remote_url(url: str) -> bool:
    """True if url is an HTTPS or SSH remote for rohan-patnaik/neonloop."""
    if not isinstance(url, str):
        return False
    raw = url.strip()
    if not raw:
        return False
    # SCP-style SSH URL: git@github.com:rohan-patnaik/neonloop.git
    scp_m = re.fullmatch(r"(?:[^@/\s]+@)?([^:/\s]+):(.+)", raw)
    if scp_m and "://" not in raw:
        host = scp_m.group(1).lower()
        path = scp_m.group(2)
    else:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("https", "http", "ssh", "git"):
            return False
        host = (parsed.hostname or "").lower()
        path = parsed.path
    if host != "github.com":
        return False
    clean = path.strip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    parts = clean.split("/")
    if len(parts) != 2:
        return False
    owner, repo = parts[0].lower(), parts[1].lower()
    return owner == REPO_OWNER.lower() and repo in LEGACY_REPO_NAMES


def _default_clone_dir() -> Path:
    data_home = os.environ.get("XDG_DATA_HOME")
    base = Path(data_home).expanduser() if data_home else Path.home() / ".local/share"
    return base / "agy-at-home" / "src"


def _run_git(args: list[str], *, cwd: Path | None = None, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if cwd is not None:
        cmd.extend(["-C", str(cwd)])
    cmd.extend(args)
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _is_valid_clone(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        inside = _run_git(["rev-parse", "--is-inside-work-tree"], cwd=path, timeout=10)
        if inside.returncode != 0 or inside.stdout.strip() != "true":
            return False
        remote = _run_git(["remote", "get-url", "origin"], cwd=path, timeout=10)
        if remote.returncode != 0:
            return False
        return is_agy_remote_url(remote.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return False


def find_source_clone() -> Path | None:
    """Locate the local agy-at-home git checkout via AGY_AT_HOME_SERVER_DIR or default src dir."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add_server_dir(raw: str | None) -> None:
        if not raw:
            return
        sp = Path(raw).expanduser()
        for cand in (sp.parent, sp):
            if cand not in seen:
                seen.add(cand)
                candidates.append(cand)

    _add_server_dir(os.environ.get("AGY_AT_HOME_SERVER_DIR"))
    conf_entries = config.read_env_file(config.CONFIG)
    _add_server_dir(conf_entries.get("AGY_AT_HOME_SERVER_DIR"))
    try:
        info = config.server_install()
        _add_server_dir(info.get("dir"))
    except Exception:
        pass

    default_dir = _default_clone_dir()
    if default_dir not in seen:
        candidates.append(default_dir)

    for cand in candidates:
        if _is_valid_clone(cand):
            return cand
    return None


def ensure_source_clone() -> Path:
    """Return an existing source clone, or clone the repo into ~/.local/share/agy-at-home/src."""
    existing = find_source_clone()
    if existing is not None:
        return existing

    if not shutil.which("git"):
        raise RuntimeError("git is not installed; install git to update AGY at Home.")

    dest = _default_clone_dir()
    if dest.exists():
        if any(dest.iterdir()):
            raise RuntimeError(
                f"{dest} already exists and is not an agy-at-home git checkout. "
                f"Move or remove it, or set AGY_AT_HOME_SERVER_DIR to your clone's server/ folder."
            )
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"Cloning {REPO_HTTPS_URL} into {dest}...")
    try:
        r = _run_git(["clone", REPO_HTTPS_URL, str(dest)], timeout=180)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"git clone failed: {e}") from e
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"git clone failed: {err}")

    server_dir = dest / "server"
    config.set_config_value("AGY_AT_HOME_SERVER_DIR", str(server_dir))
    return dest


def fetch_latest_release_api(timeout: float = API_TIMEOUT) -> str:
    """Fetch the latest release tag from the GitHub API (honours proxy env vars)."""
    req = urllib.request.Request(
        LATEST_RELEASE_URL,
        headers={
            "User-Agent": f"agy-at-home/{VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
    data = json.loads(raw)
    tag = str(data.get("tag_name") or "").strip()
    if not tag or parse_version(tag) is None:
        raise ValueError(f"unexpected tag_name from GitHub API: {tag!r}")
    return tag


def parse_ls_remote_tags(output: str) -> str | None:
    """Extract the highest numeric vX.Y.Z release tag from `git ls-remote --tags` output."""
    best_tag: str | None = None
    best_ver: tuple[int, ...] | None = None
    for line in output.splitlines():
        parts = line.strip().split()
        if len(parts) < 2:
            continue
        ref = parts[1]
        if not ref.startswith("refs/tags/") or ref.endswith("^{}"):
            continue
        tag = ref[len("refs/tags/"):]
        if not _TAG_REF_RE.fullmatch(tag):
            continue
        ver = parse_version(tag)
        if ver is None:
            continue
        if best_ver is None or ver > best_ver:
            best_ver = ver
            best_tag = tag
    return best_tag


def fetch_latest_release_ls_remote(clone_dir: Path | None = None) -> str:
    """Fallback: find the latest release tag via `git ls-remote --tags`."""
    if clone_dir is not None:
        r = _run_git(["ls-remote", "--tags", "origin"], cwd=clone_dir, timeout=15)
    else:
        r = _run_git(["ls-remote", "--tags", REPO_HTTPS_URL], timeout=15)
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        raise RuntimeError(f"git ls-remote failed: {err}")
    tag = parse_ls_remote_tags(r.stdout)
    if not tag:
        raise RuntimeError("no release tags found on remote")
    return tag


def get_latest_release(clone_dir: Path | None = None) -> tuple[str, str]:
    """Return (latest_tag, source) where source is 'api' or 'git'. Raises RuntimeError on failure."""
    try:
        return fetch_latest_release_api(), "api"
    except Exception as api_err:
        try:
            return fetch_latest_release_ls_remote(clone_dir), "git"
        except Exception as git_err:
            raise RuntimeError(
                f"could not check latest release (GitHub API: {api_err}; git ls-remote: {git_err})"
            ) from git_err


def _ref_exists(clone_dir: Path, ref: str) -> bool:
    r = _run_git(["rev-parse", "--verify", "--quiet", ref], cwd=clone_dir, timeout=10)
    return r.returncode == 0


def check_clone_clean(clone_dir: Path) -> str | None:
    """Return an actionable error message if the clone has dirty tracked files or unsafe local commits."""
    qdir = _shell_single_quote(str(clone_dir))
    try:
        status = _run_git(["status", "--porcelain", "--untracked-files=no"], cwd=clone_dir, timeout=10)
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not inspect git status in {clone_dir}: {e}"
    if status.returncode != 0:
        return f"git status failed in {clone_dir}: {(status.stderr or status.stdout).strip()}"
    if status.stdout.strip():
        return (
            f"Refusing to update: {clone_dir} has uncommitted changes to tracked files.\n"
            f"Save or discard them first, then re-run `agy-at-home update`:\n"
            f"  git -C {qdir} status\n"
            f"  git -C {qdir} stash"
        )

    sym = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=clone_dir, timeout=10)
    if sym.returncode == 0:
        branch = sym.stdout.strip()
        if branch != "main":
            # Never move someone off their own branch, even one with no commits of its own yet.
            return (
                f"Refusing to update: {clone_dir} is on branch '{branch}', not main.\n"
                f"Switch back to main first (your branch is kept), then re-run `agy-at-home update`:\n"
                f"  git -C {qdir} checkout main"
            )
        local_commits = _count_local_commits(clone_dir)
        if local_commits > 0:
            return (
                f"Refusing to update: main in {clone_dir} has {local_commits} commit(s) that are not on "
                f"GitHub.\n"
                f"Move them to a branch first, then re-run `agy-at-home update`:\n"
                f"  git -C {qdir} log --oneline -n {min(local_commits, 10)}\n"
                f"  git -C {qdir} branch my-local-changes && git -C {qdir} reset --keep origin/main"
            )
    else:
        # Detached HEAD: allow if it points at a v* release tag or has no local-only commits.
        tags = _run_git(["tag", "--points-at", "HEAD"], cwd=clone_dir, timeout=10)
        on_release_tag = any(
            parse_version(t.strip()) is not None
            for t in tags.stdout.splitlines()
            if t.strip()
        )
        if not on_release_tag:
            local_commits = _count_local_commits(clone_dir)
            if local_commits > 0:
                return (
                    f"Refusing to update: {clone_dir} is on a detached HEAD with {local_commits} "
                    f"local commit(s) not on any release tag or remote branch.\n"
                    f"Save your commits on a branch first:\n"
                    f"  git -C {qdir} checkout -b my-local-changes"
                )
    return None


def _count_local_commits(clone_dir: Path) -> int:
    """Count commits on HEAD not reachable from origin/main, main, or remote/tag refs."""
    if _ref_exists(clone_dir, "refs/remotes/origin/main"):
        r = _run_git(["rev-list", "--count", "refs/remotes/origin/main..HEAD"], cwd=clone_dir, timeout=10)
    elif _ref_exists(clone_dir, "refs/heads/main"):
        r = _run_git(["rev-list", "--count", "refs/heads/main..HEAD"], cwd=clone_dir, timeout=10)
    else:
        r = _run_git(["rev-list", "--count", "HEAD", "--not", "--remotes", "--tags"], cwd=clone_dir, timeout=10)
    if r.returncode != 0:
        return 0
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def detect_install_prefix(package_dir: Path | None = None) -> str | None:
    """Detect PREFIX from where agy_at_home is installed.

    Returns None for the default /usr/local root-owned install (or a direct source checkout),
    and the PREFIX path string (e.g. '/home/user/.local') for a custom-PREFIX install.
    """
    pkg = (package_dir if package_dir is not None else Path(__file__).resolve().parent).resolve()
    # Layout created by install.sh: <PREFIX>/lib/agy-at-home/agy_at_home
    if pkg.parent.name == "agy-at-home" and pkg.parent.parent.name == "lib":
        prefix = pkg.parent.parent.parent
        if prefix == Path("/usr/local"):
            return None
        return str(prefix)
    return None


def _read_checkout_version(clone_dir: Path, fallback: str) -> str:
    init_py = clone_dir / "agy_at_home" / "__init__.py"
    try:
        m = _INIT_VERSION_RE.search(init_py.read_text(encoding="utf-8", errors="replace"))
        if m:
            return m.group(1)
    except OSError:
        pass
    return fallback.lstrip("vV")


def _commit_subjects(
    clone_dir: Path, old_sha: str, new_sha: str, *, limit: int = MAX_COMMIT_LINES
) -> tuple[list[str], int]:
    if not old_sha or not new_sha or old_sha == new_sha:
        return [], 0
    r = _run_git(["log", "--format=%h %s", f"{old_sha}..{new_sha}"], cwd=clone_dir, timeout=15)
    if r.returncode != 0:
        return [], 0
    lines = [line for line in r.stdout.splitlines() if line.strip()]
    if len(lines) <= limit:
        return lines, 0
    return lines[:limit], len(lines) - limit


def _reinstall(clone_dir: Path, prefix: str | None, *, agent: bool) -> int:
    install_sh = clone_dir / "install.sh"
    if not install_sh.is_file():
        print(f"error: installer not found at {install_sh}", file=sys.stderr)
        return EXIT_ERROR

    env = dict(os.environ)
    if prefix is None:
        env.pop("PREFIX", None)
        if agent and not system.can_sudo_noninteractive():
            qdir = _shell_single_quote(str(clone_dir))
            print("AGY-AT-HOME UPDATE: NEEDS SUDO")
            unit = shlex.quote(_server_unit())
            print("Tell the user: run this command in your own terminal:")
            # try-restart only restarts the server if it is running, so the new code is live.
            print(f"cd {qdir} && ./install.sh --yes && systemctl --user try-restart {unit}")
            print("Then run again: agy-at-home update --agent")
            return EXIT_NEEDS_SUDO
        if agent:
            env["AGY_AT_HOME_AGENT"] = "1"
    else:
        env["PREFIX"] = prefix

    try:
        r = subprocess.run([str(install_sh), "--yes"], cwd=str(clone_dir), env=env)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"error: failed to run {install_sh}: {e}", file=sys.stderr)
        return EXIT_ERROR

    if r.returncode == EXIT_NEEDS_SUDO:
        return EXIT_NEEDS_SUDO
    if r.returncode != 0:
        print(f"error: install.sh failed (exit {r.returncode})", file=sys.stderr)
        return EXIT_ERROR
    return EXIT_OK


def _server_unit(info: dict | None = None) -> str:
    """The server's systemd unit: AGY_AT_HOME_SERVER_UNIT if set, else agy-at-home-server.service."""
    if info is None:
        info = config.server_install()
    unit = str(info.get("unit") or system.SERVER_UNIT)
    return unit if unit.endswith(".service") else unit + ".service"


def _restart_server_if_active(
    *,
    health_timeout: float = HEALTH_TIMEOUT_SECONDS,
    health_poll: float = HEALTH_POLL_SECONDS,
) -> tuple[bool, bool]:
    """If agy-at-home-server.service is active, restart it and wait for local /health.

    Returns (restarted, ok).
    """
    info = config.server_install()
    unit = _server_unit(info)
    if not shutil.which("systemctl") or not setup._unit_active(unit):
        return False, True

    print(f"Restarting {unit}...")
    try:
        r = subprocess.run(
            ["systemctl", "--user", "restart", unit],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as e:
        print(f"FAIL: could not restart {unit}: {e}", file=sys.stderr)
        return True, False

    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        print(f"FAIL: systemctl --user restart {unit} failed: {err}", file=sys.stderr)
        return True, False

    raw_port = info.get("env", {}).get("PORT", str(system.DEFAULT_PORT))
    try:
        port = int(str(raw_port).strip())
    except ValueError:
        port = system.DEFAULT_PORT

    url = f"http://127.0.0.1:{port}/health"
    ok, code, body = setup._wait_health(url, proxy=False, timeout_s=health_timeout, poll_s=health_poll)
    if ok:
        print(f"OK: MCP server healthy on {url}")
        return True, True
    print(f"FAIL: MCP server did not answer on {url} ({code or body})", file=sys.stderr)
    return True, False


def run_check() -> int:
    root_rc = system.refuse_root("agy-at-home update")
    if root_rc is not None:
        return root_rc

    clone_dir = find_source_clone()
    try:
        latest_tag, _ = get_latest_release(clone_dir)
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    try:
        cmp = compare_versions(VERSION, latest_tag)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    print(f"Installed: {VERSION}")
    if cmp < 0:
        print(f"Latest:    {latest_tag} (update available)")
        print("Run: agy-at-home update")
        return EXIT_UPDATE_AVAILABLE
    print(f"Latest:    {latest_tag} (up to date)")
    return EXIT_OK


def run_update(
    *,
    to_tag: str | None = None,
    main_branch: bool = False,
    force: bool = False,
    yes: bool = False,
    agent: bool | None = None,
    input_fn: Callable[[str], str] = input,
    package_dir: Path | None = None,
) -> int:
    root_rc = system.refuse_root("agy-at-home update")
    if root_rc is not None:
        return root_rc

    agent_mode = _env_agent_enabled() if agent is None else bool(agent)
    auto_yes = yes or agent_mode

    # Resolve target version before mutating anything.
    target_tag: str | None = None
    if not main_branch:
        if to_tag is not None:
            target_tag = normalize_tag(to_tag)
            if target_tag is None:
                print(f"agy-at-home update: invalid release tag {to_tag!r} (expected vX.Y.Z)", file=sys.stderr)
                return EXIT_USAGE
        else:
            try:
                target_tag, _ = get_latest_release(find_source_clone())
            except RuntimeError as e:
                print(f"error: {e}", file=sys.stderr)
                return EXIT_ERROR

        # Already on target release?
        try:
            cmp = compare_versions(VERSION, target_tag)
        except ValueError as e:
            print(f"error: {e}", file=sys.stderr)
            return EXIT_ERROR
        already = (cmp >= 0) if to_tag is None else (cmp == 0)
        if already and not force:
            print(f"Already up to date (agy-at-home {VERSION}, target {target_tag}).")
            return EXIT_OK

    target_display = "main" if main_branch else (target_tag.lstrip("vV") if target_tag else "")

    if not auto_yes:
        if not sys.stdin.isatty():
            print(f"Would update agy-at-home {VERSION} -> {target_display}.")
            print("Not a terminal; re-run with --yes or --agent to proceed.", file=sys.stderr)
            return EXIT_USAGE
        try:
            ans = input_fn(f"Update {VERSION} -> {target_display}? [Y/n] ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nCancelled.")
            return EXIT_OK
        if ans not in ("", "y", "yes"):
            print("Cancelled.")
            return EXIT_OK

    # Step 1: find or clone the source repo.
    try:
        clone_dir = ensure_source_clone()
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_ERROR

    # Step 2: refuse dirty tracked files or unsafe local branch/commits.
    dirty_err = check_clone_clean(clone_dir)
    if dirty_err is not None:
        print(dirty_err, file=sys.stderr)
        return EXIT_ERROR

    # Step 3: fetch and check out target.
    old_sha_r = _run_git(["rev-parse", "HEAD"], cwd=clone_dir, timeout=10)
    old_sha = old_sha_r.stdout.strip() if old_sha_r.returncode == 0 else ""

    try:
        fetch_r = _run_git(["fetch", "--tags", "origin"], cwd=clone_dir, timeout=GIT_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"error: git fetch failed: {e}", file=sys.stderr)
        return EXIT_ERROR
    if fetch_r.returncode != 0:
        err = (fetch_r.stderr or fetch_r.stdout).strip()
        print(f"error: git fetch --tags origin failed: {err}", file=sys.stderr)
        return EXIT_ERROR

    if main_branch:
        sym = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=clone_dir, timeout=10)
        on_main = sym.returncode == 0 and sym.stdout.strip() == "main"
        origin_main = _run_git(["rev-parse", "refs/remotes/origin/main"], cwd=clone_dir, timeout=10)
        if origin_main.returncode != 0:
            print("error: origin/main not found in source clone", file=sys.stderr)
            return EXIT_ERROR
        target_sha = origin_main.stdout.strip()
        if on_main and old_sha == target_sha and not force:
            print(f"Already up to date on main ({old_sha[:7]}).")
            return EXIT_OK
        if not on_main:
            co = _run_git(["checkout", "main"], cwd=clone_dir, timeout=30)
            if co.returncode != 0:
                err = (co.stderr or co.stdout).strip()
                print(f"error: git checkout main failed: {err}", file=sys.stderr)
                return EXIT_ERROR
        pull = _run_git(["merge", "--ff-only", "refs/remotes/origin/main"], cwd=clone_dir, timeout=GIT_TIMEOUT)
        if pull.returncode != 0:
            err = (pull.stderr or pull.stdout).strip()
            print(f"error: git pull --ff-only failed: {err}", file=sys.stderr)
            return EXIT_ERROR
    else:
        assert target_tag is not None
        if not _ref_exists(clone_dir, f"refs/tags/{target_tag}"):
            print(f"error: release tag {target_tag} not found on origin", file=sys.stderr)
            return EXIT_ERROR
        # On main and the tag is ahead of it: fast-forward main to the tag, so the clone stays on main
        # and a later `git pull` still works. Otherwise check out the tag itself (detached).
        sym_now = _run_git(["symbolic-ref", "--quiet", "--short", "HEAD"], cwd=clone_dir, timeout=10)
        on_main = sym_now.returncode == 0 and sym_now.stdout.strip() == "main"
        ff_ok = on_main and _run_git(
            ["merge-base", "--is-ancestor", "HEAD", f"refs/tags/{target_tag}"], cwd=clone_dir, timeout=10
        ).returncode == 0
        if ff_ok:
            co = _run_git(["merge", "--ff-only", f"refs/tags/{target_tag}"], cwd=clone_dir, timeout=30)
            what = f"git merge --ff-only {target_tag}"
        else:
            co = _run_git(["checkout", "--detach", target_tag], cwd=clone_dir, timeout=30)
            what = f"git checkout --detach {target_tag}"
        if co.returncode != 0:
            err = (co.stderr or co.stdout).strip()
            print(f"error: {what} failed: {err}", file=sys.stderr)
            return EXIT_ERROR

    new_sha_r = _run_git(["rev-parse", "HEAD"], cwd=clone_dir, timeout=10)
    new_sha = new_sha_r.stdout.strip() if new_sha_r.returncode == 0 else ""
    new_version = _read_checkout_version(clone_dir, target_tag or VERSION)

    print(f"Updating {VERSION} -> {new_version}")
    subjects, more = _commit_subjects(clone_dir, old_sha, new_sha)
    if subjects:
        print("Changes:")
        for line in subjects:
            print(f"  {line}")
        if more:
            print(f"  ... and {more} more commit(s)")

    # Step 4: reinstall with the same PREFIX.
    prefix = detect_install_prefix(package_dir)
    rc = _reinstall(clone_dir, prefix, agent=agent_mode)
    if rc != EXIT_OK:
        return rc

    # Step 5: restart MCP server if active and wait for /health.
    _, server_ok = _restart_server_if_active()
    if not server_ok:
        return EXIT_ERROR

    # Step 6: summary and doctor hint.
    print(f"Updated to {new_version}")
    print("Run `agy-at-home doctor` to verify your setup.")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args_list = sys.argv[1:] if argv is None else list(argv)
    if any(a in ("-h", "--help") for a in args_list):
        print(HELP, end="")
        return EXIT_OK

    p = argparse.ArgumentParser(
        prog="agy-at-home update",
        add_help=False,
        description="Check for and install AGY at Home updates.",
    )
    p.add_argument("--check", action="store_true", help="check for updates without installing")
    p.add_argument("--to", dest="to_tag", default=None, metavar="vX.Y.Z", help="install a specific release tag")
    p.add_argument("--main", dest="main_branch", action="store_true", help="update to the latest main branch")
    p.add_argument("-f", "--force", action="store_true", help="reinstall even if already on the target version")
    p.add_argument("-y", "--yes", action="store_true", help="skip confirmation prompt")
    p.add_argument("--agent", action="store_true", help="non-interactive agent mode (implies --yes)")
    try:
        args = p.parse_args(args_list)
    except SystemExit as e:
        return int(e.code) if isinstance(e.code, int) else EXIT_USAGE

    if args.to_tag is not None and args.main_branch:
        print("agy-at-home update: cannot combine --to and --main", file=sys.stderr)
        return EXIT_USAGE
    if args.check and (args.to_tag is not None or args.main_branch or args.force):
        print("agy-at-home update: --check cannot be combined with --to, --main, or --force", file=sys.stderr)
        return EXIT_USAGE

    if args.check:
        return run_check()

    agent_flag = True if args.agent else None
    return run_update(
        to_tag=args.to_tag,
        main_branch=args.main_branch,
        force=args.force,
        yes=args.yes,
        agent=agent_flag,
    )
