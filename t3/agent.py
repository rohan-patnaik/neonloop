#!/usr/bin/python3 -B
"""Text-only ACP transport for a dedicated signed-in Gemini headless profile.

This is the simpler of the two optional T3 Code adapters: it answers in chat but
does not run project commands. ``local_acp.py`` adds the sandbox and tools.
"""

import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import settings
from headless import DATA, Chat as BrowserChat

MODEL = "gemini-4-neon"
MODES = {
    "currentModelId": MODEL,
    "availableModels": [{"modelId": MODEL, "name": "Gemini 4 Neon (Headless)"}],
}
lock = threading.Lock()
sessions = {}


def send(**data):
    with lock:
        print(json.dumps(dict(jsonrpc="2.0", **data)), flush=True)


import fcntl


class Chat:
    def __init__(self):
        self.id = "neon-" + uuid.uuid4().hex
        self.cancel = threading.Event()
        self.busy = threading.Lock()
        self.history = []

    def ask(self, text):
        if not settings.artifacts().exists():
            raise RuntimeError(
                "The NeonLoop artifact workspace is unavailable. Mount it first."
            )
        os.environ["TMPDIR"] = str(DATA / "tmp")
        (DATA / "tmp").mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(DATA / "cache/agent/browser.lock", "a") as lock:
            while not self.cancel.is_set():
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.cancel.wait(0.25)
            if self.cancel.is_set():
                return
            browser = BrowserChat(settings.account())
            browser.cancel = self.cancel
            try:
                browser.prepare("deep")
                prompt = (
                    (
                        "Previous exchanges: "
                        + json.dumps(self.history, ensure_ascii=False)[-16000:]
                        + "\nCurrent request: "
                        + text
                    )
                    if self.history
                    else text
                )
                answer = browser.ask(prompt)
                if answer:
                    self.history = (self.history + [(text[-8000:], answer[-8000:])])[-8:]
                return answer
            finally:
                browser.close()

    def close(self):
        self.history.clear()


def respond(chat, request_id, text):
    try:
        answer = chat.ask(text)
        if answer:
            send(
                method="session/update",
                params=dict(
                    sessionId=chat.id,
                    update=dict(
                        sessionUpdate="agent_message_chunk",
                        content=dict(type="text", text=answer),
                    ),
                ),
            )
        send(id=request_id, result=dict(stopReason="end_turn" if answer else "cancelled"))
    except Exception as exc:
        send(
            id=request_id,
            error=dict(
                code=-32000,
                message=str(exc)
                if isinstance(exc, RuntimeError)
                else type(exc).__name__ + " in headless bridge",
            ),
        )
    finally:
        chat.busy.release()


def main():
    for line in sys.stdin:
        request = json.loads(line)
        method, params, request_id = request.get("method"), request.get("params", {}), request.get("id")
        chat = sessions.get(params.get("sessionId"))
        if method == "session/cancel" and chat:
            chat.cancel.set()
        if request_id is None:
            continue
        if method == "initialize":
            result = dict(
                protocolVersion=1,
                agentCapabilities=dict(promptCapabilities=dict(embeddedContext=True)),
                agentInfo=dict(name="neon-web", version="1.0.0"),
            )
        elif method == "session/new":
            chat = Chat()
            sessions[chat.id] = chat
            result = dict(sessionId=chat.id, models=MODES)
        elif method == "session/set_model" and params.get("modelId") == MODEL:
            result = {}
        elif method == "session/prompt" and chat:
            text = "\n".join(
                block.get("text", "") if block["type"] == "text" else block.get("resource", {}).get("text", "")
                for block in params["prompt"]
            )
            text = re.sub(r"<t3_code_instructions>.*?</t3_code_instructions>", "", text, flags=re.S).strip()
            if not text or not chat.busy.acquire(False):
                send(id=request_id, error=dict(code=-32602, message="Expected text and an idle chat"))
                continue
            chat.cancel.clear()
            threading.Thread(target=respond, args=(chat, request_id, text)).start()
            continue
        else:
            send(id=request_id, error=dict(code=-32601, message="Unsupported method"))
            continue
        send(id=request_id, result=result)
    for chat in sessions.values():
        with chat.busy:
            try:
                chat.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
