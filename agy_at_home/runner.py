"""Turn runner shared by the ACP agent and the terminal CLI."""

import asyncio
import json
import os
import re
import signal
import subprocess
import urllib.request
from pathlib import Path

from agy_at_home import config

EXIT_HINTS = {
    1: "timeout, browser or account error",
    3: "Gemini reported no tools in this chat after a retry (connector off, tool-call limit, or server restarted)",
    4: "no live session (--inbox-only)",
    5: "plan or mode not available for this account",
    6: "connector missing in this account",
    7: "usage limit reached",
    8: "MCP server or tunnel is down",
}
SAVED = ("cwd", "model", "started", "chat", "qids")
HISTORY_KEEP = 6
SCOPE_NOTE = (
    "(Follow this question's own instructions about changing files; they replace any "
    "earlier question's limits in this session.)\n\n"
)
ABS_PATH = re.compile(r"(?<![\w.~-])(/[\w.@+-]+(?:/[\w.@+-]+)*)")


# bridge.py reads its settings when imported, so import it only after config.py has loaded the config file.
def _state_folder() -> str:
    from agy_at_home import bridge
    return bridge.STATE_FOLDER


def _browser_session(project: Path) -> str:
    from agy_at_home import bridge
    return bridge.browser_session(project)


def valid_sid(sid) -> bool:
    """Session ids become file names under SESS_DIR; refuse anything that could leave it."""
    return isinstance(sid, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", sid) is not None


class Session:
    """Persistent conversation state plus runtime handles for an active turn."""

    def __init__(
        self,
        id: str,
        cwd: str,
        model: str = "",
        started: bool = False,
        chat: str | None = None,
        qids: list[str] | None = None,
        *,
        task: bool = True,
        window: str | None = None,
        timeout: str | None = None,
        account: str | None = None,
    ) -> None:
        if not valid_sid(id):
            raise ValueError(f"invalid session id: {id!r}")
        self.id = id
        self.cwd = cwd or os.getcwd()
        self.model = model or config.DEFAULT_MODEL
        self.started = started
        self.chat = chat
        self.qids: list[str] = list(qids or [])
        self.task = task
        self.window = window
        self.timeout = timeout
        self.account = account
        self.proc: asyncio.subprocess.Process | None = None
        self.cancelled = False
        self.run_key = ""

    def save(self) -> None:
        payload = {k: getattr(self, k) for k in SAVED}
        config.write_private(config.SESS_DIR / f"{self.id}.json", json.dumps(payload))

    @classmethod
    def exists(cls, sid: str) -> bool:
        return valid_sid(sid) and (config.SESS_DIR / f"{sid}.json").exists()

    @classmethod
    def load(cls, sid: str, cwd: str | None = None) -> "Session":
        """Restore session state from disk (ACP clients may spawn a fresh agent per turn)."""
        if not valid_sid(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        try:
            data = json.loads((config.SESS_DIR / f"{sid}.json").read_text())
        except (OSError, ValueError):
            data = {"cwd": cwd, "model": config.current_default_model(), "started": True}  # loaded => it ran before
        resolved_cwd = cwd or data.get("cwd") or os.getcwd()
        return cls(
            id=sid,
            cwd=resolved_cwd,
            model=data.get("model") or config.current_default_model(),
            started=bool(data.get("started", False)),
            chat=data.get("chat"),
            qids=data.get("qids") or [],
        )


class Sink:
    """Callback interface that receives live turn events from run_turn()."""

    async def progress(self, line: str) -> None:
        pass

    async def tool_start(self, rec: dict) -> None:
        pass

    async def tool_end(self, rec: dict) -> None:
        pass

    async def answer(self, text: str, chat: str | None) -> None:
        pass

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        pass


def history_note(session: Session) -> str:
    qids = (session.qids or [])[-HISTORY_KEEP:]
    if not qids:
        return ""
    d = Path(session.cwd) / _state_folder()
    files = ", ".join(f"{d}/questions/{q}.md + {d}/answers/{q}.md" for q in qids)
    return (
        "(This is a follow-up in an ongoing conversation. Earlier questions and your answers, "
        f"oldest first: {files}. Read the ones you need for context with read_file before answering.)\n\n"
    )


def close_tab(session: Session) -> None:
    """Close the browser tab this turn opened (one-shot mode), so tabs don't pile up."""
    from agy_at_home import bridge
    if bridge.cdp_up():
        try:
            bridge._require_headless()
        except RuntimeError:
            return  # never close tabs in a visible login or unrelated browser
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    m = re.search(r"/app/([0-9a-f]+)", session.chat or "")
    if m:
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            base = f"http://127.0.0.1:{config.CDP_PORT}/json"
            tabs = json.load(opener.open(f"{base}/list", timeout=3))
            hits = [t for t in tabs if t.get("type") == "page" and f"/app/{m.group(1)}" in t.get("url", "")]
            for t in hits:
                opener.open(f"{base}/close/{t['id']}", timeout=3).read()
            if hits:
                config.debug(f"closed {len(hits)} tab(s) for {m.group(0)}")
                return
        except (OSError, ValueError) as e:
            config.debug(f"close tab via CDP: {e}")
    # No chat id yet (failed or cancelled early): close the bridge's pinned tab for this folder.
    bsess = _browser_session(Path(session.cwd))
    try:
        subprocess.run(
            [*config.AGENT_BROWSER, "--session", bsess, "--cdp", str(config.CDP_PORT), "--pin-tab", "tab", "close"],
            capture_output=True, timeout=30, cwd="/tmp", env=env,
        )
        config.debug(f"closed pinned tab of {bsess}")
    except (OSError, subprocess.SubprocessError) as e:
        config.debug(f"close tab via agent-browser: {e}")


def evidence_paths(rec: dict) -> list[str]:
    """Absolute paths a tool call touches: path/cwd args plus absolute paths in a command."""
    a = rec.get("args") or {}
    sandboxed = config.sandbox_root() is not None   # there, relative paths are relative to /workspace
    out = [v for k in ("path", "cwd") if isinstance(v := a.get(k), str) and (v.startswith("/") or sandboxed)]
    if isinstance(a.get("command"), str):
        out += ABS_PATH.findall(a["command"])
    return [os.path.normpath(config.to_host_path(x)) for x in out]


def under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def active_runs() -> dict[str, str]:
    """run key -> cwd for every live agy-at-home turn on this machine (stale entries dropped)."""
    runs: dict[str, str] = {}
    for f in config.ACTIVE_DIR.glob("*"):
        try:
            pid = int(f.name.split("-", 1)[0])
            os.kill(pid, 0)
            runs[f.name] = os.path.normpath(f.read_text())
        except (ValueError, ProcessLookupError, PermissionError, OSError):
            f.unlink(missing_ok=True)
    return runs


def belongs_to(rec: dict, me: str, my_cwd: str) -> bool:
    """Attribute a server tool call to one of the concurrently running sessions."""
    runs = active_runs()
    runs.setdefault(me, os.path.normpath(my_cwd))
    paths = evidence_paths(rec)
    best, best_len = None, -1
    for path in paths:
        for key, cwd in runs.items():
            if under(path, cwd) and len(cwd) > best_len:
                best, best_len = key, len(cwd)
    if best is not None:
        return best == me
    return len(runs) == 1  # no usable path evidence: show only if we're the only run


def is_plumbing(rec: dict) -> bool:
    """Inbox polling/answering commands are internal plumbing; don't surface them as tool rows."""
    return "agy-at-home-inbox" in str((rec.get("args") or {}).get("command", ""))


async def tail_activity(session: Session, start: int, stop: asyncio.Event, sink: Sink) -> None:
    pos, shown = start, set()
    me, cwd = session.run_key, session.cwd
    while True:
        try:
            log_path = config.activity_path()
            size = log_path.stat().st_size
            if size < pos:  # rotated
                pos = 0
            if size > pos:
                with open(log_path, "rb") as f:
                    f.seek(pos)
                    chunk = f.read()
                cut = chunk.rfind(b"\n") + 1
                pos += cut
                for line in chunk[:cut].splitlines():
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    phase = rec.get("phase")
                    rid = rec.get("id")
                    if phase == "start":
                        if not belongs_to(rec, me, cwd) or is_plumbing(rec):
                            continue
                        shown.add(rid)
                        await sink.tool_start(rec)
                    elif phase == "end" and rid in shown:
                        await sink.tool_end(rec)
        except FileNotFoundError:
            pass
        if stop.is_set():
            return
        try:
            await asyncio.wait_for(stop.wait(), 0.7)
        except asyncio.TimeoutError:
            pass


def cancel(session: Session) -> None:
    """Cancel an in-flight turn by terminating the bridge's process group."""
    if session.proc and session.proc.returncode is None:
        session.cancelled = True
        try:
            os.killpg(session.proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


async def run_turn(session: Session, text: str, sink: Sink) -> str:
    """Run one prompt turn through the bridge and stream events to sink.

    Returns "end_turn" or "cancelled".
    """
    window = str(session.window) if session.window is not None else config.WINDOW
    timeout = str(session.timeout) if session.timeout is not None else config.TIMEOUT

    argv = [*config.BRIDGE_CMD, "-C", session.cwd, "--model", session.model]
    if session.task:
        argv.append("--task")
    argv.extend(["--window", window, "--timeout", timeout])
    if session.account:
        argv.extend(["--account", session.account])
    if not session.started or window == "0":
        argv.append("--new")

    try:
        start = config.activity_path().stat().st_size
    except FileNotFoundError:
        start = 0

    session.run_key = f"{os.getpid()}-{session.id}"
    marker = config.ACTIVE_DIR / session.run_key
    config.write_private(marker, session.cwd)
    try:
        return await _run(session, argv, start, text, window, sink)
    finally:
        marker.unlink(missing_ok=True)


async def _run(
    session: Session,
    argv: list[str],
    start: int,
    text: str,
    window: str,
    sink: Sink,
) -> str:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
        cwd=session.cwd,
        env=config.child_env(),     # settings changed since the client started us apply to this run
    )
    session.proc = proc
    session.cancelled = False
    stop = asyncio.Event()
    tailer = asyncio.create_task(tail_activity(session, start, stop, sink))
    session.chat = None if window == "0" else session.chat

    lead = (SCOPE_NOTE + (history_note(session) if window == "0" else "")) if session.started else ""
    assert proc.stdin is not None
    proc.stdin.write((lead + text).encode())
    await proc.stdin.drain()
    proc.stdin.close()

    err_tail: list[str] = []
    run_qids: list[str] = []

    async def pump_err() -> None:
        assert proc.stderr is not None
        async for raw in proc.stderr:
            line = raw.decode(errors="replace").rstrip()
            if not line:
                continue
            err_tail.append(line)
            del err_tail[:-15]
            m = re.search(r"chat: (\S+)|open session \((\S+)\)", line)
            if m and "/app/" in (m.group(1) or m.group(2)):
                session.chat = m.group(1) or m.group(2)
            q = re.search(r"\] (q\d+): ", line)
            if q and q.group(1) not in run_qids:
                run_qids.append(q.group(1))
            await sink.progress(line)

    err_task = asyncio.create_task(pump_err())
    assert proc.stdout is not None
    answer = (await proc.stdout.read()).decode(errors="replace")
    await err_task
    code = await proc.wait()
    await asyncio.sleep(1.0)  # let the last tool-call lines land
    stop.set()
    await tailer
    session.proc = None
    if window == "0" or session.cancelled:
        await asyncio.to_thread(close_tab, session)

    if session.cancelled:
        return "cancelled"
    if code == 0:
        session.started = True
        session.qids = ((session.qids or []) + run_qids[-1:])[-HISTORY_KEEP:]
        session.save()
        await sink.answer(answer, session.chat)
    else:
        hint = EXIT_HINTS.get(code, "error")
        await sink.failed(code, hint, err_tail, answer)
    return "end_turn"
