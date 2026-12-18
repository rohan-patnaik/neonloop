"""ACP (Agent Client Protocol) stdio agent built on top of the shared runner."""

import asyncio
import json
import os
import re
import sys
import uuid

from agy_at_home import VERSION, config, runner
from agy_at_home.runner import Session, Sink, valid_sid

DEFAULT_MODEL = config.DEFAULT_MODEL
MODELS = [
    {"modelId": "best", "name": "Best available (Neon on a paid plan, Auto otherwise)"},
    *({"modelId": key, "name": "Neon " + key.split("-")[1].title()} for key in config.NEON_EFFORTS),
    {"modelId": "deep", "name": "Deeper analysis"},
    {"modelId": "code", "name": "Code & complex work"},
    {"modelId": "fast", "name": "Fast"},
    {"modelId": "auto", "name": "Auto (the web app picks)"},
]
KIND = {
    "read_file": "read",
    "list_files": "search",
    "search": "search",
    "write_file": "edit",
    "edit_file": "edit",
    "run_command": "execute",
    "start_background": "execute",
    "stop_background": "other",
}

out_lock = asyncio.Lock()
sessions: dict[str, Session] = {}


async def send(msg: dict) -> None:
    async with out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


async def notify(sid: str, update: dict) -> None:
    await send({
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": sid, "update": update},
    })


async def text_update(sid: str, kind: str, text: str) -> None:
    await notify(sid, {"sessionUpdate": kind, "content": {"type": "text", "text": text}})


def prompt_text(blocks: list) -> str:
    parts = []
    for b in blocks or []:
        t = b.get("type")
        if t == "text":
            parts.append(b.get("text", ""))
        elif t == "resource":
            r = b.get("resource", {})
            if "text" in r:
                parts.append(f"<file uri=\"{r.get('uri', '')}\">\n{r['text']}\n</file>")
            else:
                parts.append(f"(attached: {r.get('uri', '')})")
        elif t == "resource_link":
            parts.append(f"(see {b.get('uri', '')})")
    text = "\n\n".join(p for p in parts if p)
    # T3 prepends its own harness rules (interaction mode, browser/preview tools) that mean
    # nothing to the remote model; keep only the user's request.
    return re.sub(r"<t3_code_instructions>.*?</t3_code_instructions>\s*", "", text, flags=re.S).strip()


def tool_title(rec: dict) -> tuple[str, list]:
    tool, a = rec.get("tool", "?"), rec.get("args") or {}
    path = a.get("path") or a.get("cwd")
    if tool == "run_command":
        return f"$ {a.get('command', '')[:200]}", []
    if tool == "start_background":
        return f"start {a.get('name', '')}: {a.get('command', '')[:160]}", []
    if tool == "stop_background":
        return f"stop {a.get('name', '')}", []
    if tool == "search":
        return f"search {a.get('pattern', '')!r} in {a.get('path', '.')}", []
    locs = [{"path": path}] if path and str(path).startswith("/") else []
    return f"{tool} {path or ''}".strip(), locs


def tool_content(rec: dict) -> list:
    a = rec.get("args") or {}
    if rec.get("tool") == "edit_file" and a.get("path"):
        return [{"type": "diff", "path": a["path"], "oldText": a.get("old_string", ""),
                 "newText": a.get("new_string", "")}]
    if rec.get("tool") == "write_file" and a.get("path"):
        return [{"type": "diff", "path": a["path"], "oldText": None, "newText": a.get("content", "")}]
    return []


class ACPSink(Sink):
    """Maps runner events to ACP session/update notifications."""

    def __init__(self, sid: str) -> None:
        self.sid = sid

    async def progress(self, line: str) -> None:
        await text_update(self.sid, "agent_thought_chunk", line + "\n")

    async def tool_start(self, rec: dict) -> None:
        cid = f"agyh-{rec.get('id')}"
        title, locs = tool_title(rec)
        await notify(self.sid, {
            "sessionUpdate": "tool_call",
            "toolCallId": cid,
            "title": title,
            "kind": KIND.get(rec.get("tool"), "other"),
            "status": "in_progress",
            "locations": locs,
            "content": tool_content(rec),
            "rawInput": rec.get("args"),
        })

    async def tool_end(self, rec: dict) -> None:
        cid = f"agyh-{rec.get('id')}"
        preview = rec.get("preview") or ""
        content = [{"type": "content", "content": {"type": "text", "text": preview}}] if preview else []
        await notify(self.sid, {
            "sessionUpdate": "tool_call_update",
            "toolCallId": cid,
            "status": "completed" if rec.get("ok") else "failed",
            **({"content": content} if rec.get("tool") not in ("edit_file", "write_file") else {}),
            "rawOutput": {"preview": preview},
        })

    async def answer(self, text: str, chat: str | None) -> None:
        body = text.strip() or "(The model returned an empty answer.)"
        if chat:
            body += f"\n\n---\nChat: {chat}"
        await text_update(self.sid, "agent_message_chunk", body)

    async def failed(self, code: int, hint: str, stderr_tail: list[str], partial: str) -> None:
        body = (
            f"Bridge failed (exit {code}: {hint}). Run `agy-at-home doctor` in a terminal to check the setup.\n\n"
            "```\n" + "\n".join(stderr_tail) + "\n```"
        )
        if partial.strip():
            body += f"\n\n{partial.strip()}"
        await text_update(self.sid, "agent_message_chunk", body)


async def handle(msg: dict) -> None:
    mid, method, p = msg.get("id"), msg.get("method"), msg.get("params") or {}
    config.debug(f"<- {method} {json.dumps({k: v for k, v in p.items() if k != 'prompt'})[:300]}")

    async def reply(result=None, error=None) -> None:
        if mid is None:
            return
        await send({"jsonrpc": "2.0", "id": mid, **({"error": error} if error else {"result": result})})

    try:
        if "sessionId" in p and not valid_sid(p["sessionId"]):
            return await reply(error={"code": -32602, "message": "invalid sessionId"})
        if method == "initialize":
            await reply({
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": False, "audio": False, "embeddedContext": True},
                },
                "authMethods": [],
                "agentInfo": {"name": "agy-at-home", "title": "AGY at Home", "version": VERSION},
            })
        elif method == "authenticate":
            await reply({})
        elif method == "session/new":
            sid = "agyh-" + uuid.uuid4().hex[:12]
            model = config.current_default_model()     # the config as it is now, not when the client started us
            s = Session(id=sid, cwd=p.get("cwd") or os.getcwd(), model=model, started=False)
            sessions[sid] = s
            s.save()
            await reply({
                "sessionId": sid,
                "models": {"currentModelId": model, "availableModels": MODELS},
            })
        elif method in ("session/load", "session/resume", "unstable_resumeSession"):
            s = Session.load(p.get("sessionId"), p.get("cwd"))
            sessions[s.id] = s
            await reply({"models": {"currentModelId": s.model, "availableModels": MODELS}})
        elif method == "session/set_model":
            s = sessions.get(p.get("sessionId"))
            if not s:
                return await reply(error={"code": -32602, "message": "unknown session"})
            if p.get("modelId") not in {m["modelId"] for m in MODELS}:
                return await reply(error={"code": -32602, "message": f"unknown model {p.get('modelId')}"})
            s.model = p["modelId"]
            s.save()
            await reply({})
        elif method == "session/prompt":
            sid = p.get("sessionId")
            s = sessions.get(sid) or (Session.load(sid, None) if Session.exists(sid) else None)
            if not s:
                return await reply(error={"code": -32602, "message": "unknown session"})
            sessions[sid] = s
            if s.proc:
                return await reply(error={"code": -32000, "message": "a task is already running in this session"})
            text = prompt_text(p.get("prompt"))
            if not text.strip():
                return await reply({"stopReason": "end_turn"})
            stop_reason = await runner.run_turn(s, text, ACPSink(sid))
            await reply({"stopReason": stop_reason})
        elif method == "session/cancel":
            s = sessions.get(p.get("sessionId"))
            if s:
                runner.cancel(s)
        elif mid is not None:
            await reply(error={"code": -32601, "message": f"method not found: {method}"})
    except Exception as e:  # keep the agent alive
        await reply(error={"code": -32603, "message": f"{type(e).__name__}: {e}"})


async def serve() -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=64 * 1024 * 1024)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks: set[asyncio.Task] = set()
    while True:
        line = await reader.readline()
        if not line:
            break
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if "method" not in msg:
            continue  # responses to requests we never send
        t = asyncio.create_task(handle(msg))
        tasks.add(t)
        t.add_done_callback(tasks.discard)
    for s in sessions.values():
        runner.cancel(s)
