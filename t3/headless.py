"""Dedicated Gemini transport for the T3 Code adapter.

Chat turns run in headless Chromium against a separate signed-in profile. No
desktop window, clipboard, or remote debugging port is used.
"""

import json
import os
import re
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import settings

ROOT = settings.artifacts()
DATA = ROOT / "neonloop/headless"
PROFILE = settings.profile()
LOGIN = settings.login_hint()
MODELS = {
    "deep": ("Neon", "High"),
    "neon-high": ("Neon", "High"),
    "neon-medium": ("Neon", "Medium"),
    "neon-low": ("Neon", "Low"),
    "fast": ("Hydrogen", ""),
    "auto": ("Auto", ""),
    "best": ("Neon", "High"),
}


class GeminiServiceError(RuntimeError):
    """An explicit failure response, distinct from an ambiguous timeout."""


class Chat:
    def __init__(self, account):
        self.account = account
        self.id = "neon-" + uuid.uuid4().hex
        self.busy = threading.Lock()
        self.cancel = threading.Event()
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.pw = self.ctx = None

    def prepare(self, model):
        return self.worker.submit(self._prepare, model).result()

    def _prepare(self, model):
        if not ROOT.exists():
            raise RuntimeError("The NeonLoop artifact workspace is unavailable. Mount it first.")
        if not (PROFILE / "Default").is_dir():
            raise RuntimeError(LOGIN)
        if str(DATA / "deps") not in sys.path:
            sys.path.insert(0, str(DATA / "deps"))
        from playwright.sync_api import sync_playwright

        self.pw = sync_playwright().start()
        try:
            self.ctx = self.pw.chromium.launch_persistent_context(
                str(PROFILE),
                executable_path=settings.browser(),
                headless=True,
                chromium_sandbox=True,
                ignore_default_args=["--password-store=basic", "--use-mock-keychain"],
                args=[
                    "--headless=new",
                    "--disable-background-mode",
                    "--disk-cache-dir=" + str(DATA / "cache/chromium"),
                ],
                env={
                    key: value
                    for key, value in os.environ.items()
                    if key
                    in (
                        "HOME",
                        "USER",
                        "XDG_CURRENT_DESKTOP",
                        "XDG_CONFIG_HOME",
                        "XDG_DATA_HOME",
                        "XDG_SESSION_TYPE",
                        "LANG",
                        "PATH",
                        "XDG_RUNTIME_DIR",
                        "DBUS_SESSION_BUS_ADDRESS",
                    )
                }
                | {"TMPDIR": self._tmpdir()},
                timeout=15000,
            )
        except Exception as exc:
            raise RuntimeError(
                "Cannot open dedicated headless Chromium. Close any NeonLoop login window."
            ) from exc
        self.page = self.ctx.new_page()
        self.page.set_default_timeout(6000)
        self.page.goto(
            "https://gemini.google.com/app?authuser=" + quote(self.account),
            wait_until="domcontentloaded",
            timeout=30000,
        )
        return self.select(model)

    def _tmpdir(self):
        tmp = Path(os.environ.get("XDG_RUNTIME_DIR") or DATA / "tmp")
        tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
        return str(tmp)

    def restart_chat(self, model):
        def reset():
            self.page.close()
            self.page = self.ctx.new_page()
            self.page.set_default_timeout(6000)
            self.page.goto(
                "https://gemini.google.com/app?authuser=" + quote(self.account),
                wait_until="domcontentloaded",
                timeout=30000,
            )
            if hasattr(self, "url"):
                del self.url
            return self.select(model)

        return self.worker.submit(reset).result()

    def verify(self):
        if not re.fullmatch(
            r"https://gemini\.google\.com/(?:u/\d+/)?app(?:/[\da-f]+)?(?:\?.*)?", self.page.url
        ):
            raise RuntimeError(LOGIN)
        accounts = self.page.locator('a[aria-label*="Google Account"]')
        labels = accounts.evaluate_all("(els)=>els.map(e=>e.ariaLabel)")
        identities = {
            email for label in labels for email in re.findall(r"[\w.+-]+@[\w.-]+", label.lower())
        }
        if identities != {self.account.lower()}:
            raise RuntimeError(LOGIN)

    def select(self, model):
        self.model, self.level = MODELS[model]
        page = self.page
        self.picker = page.get_by_role("button", name=re.compile("^Open mode picker"))
        try:
            self.picker.wait_for(timeout=15000)
            page.locator('a[aria-label*="Google Account"]').first.wait_for(state="attached")
        except Exception as exc:
            raise RuntimeError(LOGIN) from exc
        self.verify()
        if not re.search(
            r"\b" + self.model + r"(?: Low| Medium| High)?$",
            self.picker.get_attribute("aria-label") or "",
        ):
            self.picker.click()
            page.get_by_role(
                "menuitemradio", name=re.compile(r"\b" + self.model + r"\b")
            ).first.click()
        if self.level:
            self.picker.click()
            page.get_by_text("Thinking level", exact=True).first.click()
            radio = page.get_by_role(
                "menuitemradio", name=re.compile("^(Selected )?" + self.level + r"\b")
            )
            radio.wait_for()
            if (
                radio.get_attribute("aria-checked") == "true"
                or radio.aria_snapshot().find("Selected " + self.level) >= 0
            ):
                page.keyboard.press("Escape")
                page.keyboard.press("Escape")
            else:
                radio.click()
                # Allow Gemini to persist the changed level before submitting a draft.
                self.cancel.wait(2)
        self.check_level()
        return "Headless · " + self.model + " " + self.level

    def check_level(self):
        from playwright.sync_api import expect

        suffix = r"(?: Low)?" if self.level == "Low" else (" " + self.level if self.level else "")
        expect(self.picker).to_have_attribute(
            "aria-label", re.compile(r"\b" + self.model + suffix + "$"), timeout=4000
        )

    def ask(self, text):
        return self.worker.submit(self._ask, text).result()

    def _ask(self, text):
        page = self.page
        self.verify()
        self.check_level()
        if hasattr(self, "url") and page.url != self.url:
            raise RuntimeError("Gemini conversation changed.")
        editor = page.locator(".ql-editor[contenteditable=true]").first
        if editor.inner_text().strip():
            raise RuntimeError("Unexpected Gemini draft.")
        answers = page.locator("model-response")
        count = answers.count()
        prompt = "Reply in a single fenced code block. " + json.dumps(text, ensure_ascii=False)
        editor.fill(prompt)
        send = page.get_by_role("button", name="Send message", exact=True)
        send.wait_for()
        if editor.inner_text().strip() != prompt.strip():
            raise RuntimeError("Draft mismatch. Nothing sent.")
        self.verify()
        self.check_level()
        if self.cancel.is_set():
            return
        send.click()
        deadline = time.monotonic() + (420 if self.level == "High" else 240)
        reply = answers.nth(count)
        while time.monotonic() < deadline:
            if self.cancel.wait(0.25):
                return
            if page.get_by_role("button", name="Stop response").count():
                continue
            if not reply.get_by_role("button", name="Good response").count():
                continue
            self.verify()
            self.url = page.url
            code = reply.get_by_role("button", name="Code", exact=True)
            if code.count() and not reply.locator("pre").count():
                code.first.click()
            body = reply.locator("pre code, pre, .code-block-decoration + .code-block, .markdown")
            value = reply.locator("pre").first if reply.locator("pre").count() else body.first
            answer = value.inner_text().strip()
            if answer.startswith(
                (
                    "I encountered an error doing what you asked.",
                    "I seem to be encountering an error.",
                    "I'm having a hard time fulfilling your request.",
                )
            ):
                raise GeminiServiceError(
                    "Gemini returned a service error. Check activity before retrying."
                )
            if answer:
                return answer
        raise RuntimeError("Gemini timed out after submission. Check activity before retrying.")

    def close(self):
        try:
            self.worker.submit(self._close).result()
        finally:
            self.worker.shutdown()

    def _close(self):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self.pw:
                self.pw.stop()
