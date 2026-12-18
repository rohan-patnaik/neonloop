"""Project mapping for the local T3 ACP adapter."""

import hashlib
import os
from pathlib import Path

import settings

HOME = Path.home()
ART = settings.artifacts()
BASES = settings.bases()


def project(cwd):
    path = Path(cwd)
    if not path.is_absolute():
        raise ValueError("T3 must provide an absolute project directory")
    path = path.resolve(strict=True)
    if not path.is_dir() or not any(path.is_relative_to(base) for base in BASES):
        raise ValueError(f"Unsupported T3 project location: {path}")
    return path


def env_for(root, plan=False):
    root = project(root)
    key = hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    state = ART / "state/projects" / key
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    return dict(os.environ, WORKSPACE=str(root), STATE_DIR=str(state), AGY_PLAN=str(int(plan)))


def configure(server):
    root = project(server.ROOT)
    if server.FULL or server.ALLOW_NETWORK or str(root) != server.ROOT:
        raise RuntimeError("Invalid workspace configuration")
    original = server.sandbox_argv

    def command_argv(command):
        args = original(command)
        bind = args.index(str(root))
        args[bind + 1] = str(root)
        if os.getenv("AGY_PLAN") == "1":
            args[bind - 1] = "--ro-bind"
        args[args.index("--chdir") + 1] = str(root)
        args[args.index("--") : args.index("--")] = [
            "--symlink",
            str(root),
            "/workspace",
            "--bind",
            str(server.SANDBOX_HOME),
            "/tmp/agy",
            "--setenv",
            "TMPDIR",
            "/tmp/agy",
            "--setenv",
            "CARGO_TARGET_DIR",
            "/tmp/agy/target",
            "--setenv",
            "PYTHONPYCACHEPREFIX",
            "/tmp/agy/pycache",
            "--setenv",
            "XDG_CACHE_HOME",
            "/tmp/agy/cache",
        ]
        gitfile = root / ".git"
        if gitfile.is_file() and not gitfile.is_symlink() and gitfile.stat().st_size < 4096:
            ref = gitfile.read_text().strip()
            if ref.startswith("gitdir: "):
                meta = (root / ref[8:]).resolve()
                common = meta.parent.parent if meta.parent.name == "worktrees" else meta
                if (
                    common.name == ".git"
                    and common.is_dir()
                    and not common.is_relative_to(root)
                    and (
                        common.parent.parent == HOME / ".t3/projects"
                        or (
                            meta != common
                            and any(common.is_relative_to(b) for b in BASES)
                            and (meta / "gitdir").is_file()
                            and Path((meta / "gitdir").read_text().strip()).resolve() == gitfile
                        )
                    )
                ):
                    args[args.index("--") : args.index("--")] = [
                        "--setenv",
                        "GIT_OPTIONAL_LOCKS",
                        "0",
                    ]
                    args[args.index("--chdir") : args.index("--chdir")] = [
                        "--ro-bind",
                        str(common),
                        str(common),
                    ]
        return args

    server.sandbox_argv = command_argv


def normalize(root, args):
    args = dict(args)
    for field in ("path", "cwd"):
        value = args.get(field)
        if not isinstance(value, str):
            continue
        if value.startswith("/workspace/"):
            value = value[len("/workspace/") :]
        elif value == "/workspace":
            value = "."
        target = (root / value).resolve()
        args[field] = str(target.relative_to(root))
    return args
