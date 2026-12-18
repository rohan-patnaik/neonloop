import hashlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# Never pick up this machine's own MCP server (a sandboxed one changes the paths the model sees).
os.environ["AGY_AT_HOME_SERVER_UNIT"] = "agyh-test-no-such-unit"
os.environ["AGY_AT_HOME_SERVER_ENV"] = "/nonexistent/agy-at-home-test/server.env"
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
BRIDGE = REPO_ROOT / "agy_at_home" / "bridge.py"
INBOX = REPO_ROOT / "bin" / "agy-at-home-inbox"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from agy_at_home import bridge, runner  # noqa: E402


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AGY_AT_HOME_")}
    env.update(AGY_AT_HOME_SERVER_UNIT="agyh-test-no-such-unit",
               AGY_AT_HOME_SERVER_ENV="/nonexistent/agy-at-home-test/server.env")
    env.update(extra)
    return env


class BridgeTest(unittest.TestCase):
    def test_print_prompt_and_question_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git" / "info").mkdir(parents=True)
            r = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--print-prompt", "-C", tmp,
                 "--new", "--window", "0", "What files are here?"],
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("agy-at-home-inbox answer", r.stdout)
            self.assertIn("AGY at Home", r.stdout)
            self.assertIn(".agy-at-home", r.stdout)
            self.assertIn("What files are here?", r.stdout)
            self.assertRegex(r.stderr, r"\[agy-at-home \d\d:\d\d:\d\d\] q1:")

            q1 = root / ".agy-at-home" / "questions" / "q1.md"
            self.assertTrue(q1.is_file())
            self.assertEqual(q1.read_text(), "What files are here?\n")

            exclude = (root / ".git" / "info" / "exclude").read_text()
            self.assertIn("/.agy-at-home/questions/", exclude)
            self.assertIn("/.agy-at-home/answers/", exclude)

    def test_custom_connector_in_prompt_and_no_tools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            r = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--print-prompt", "-C", tmp,
                 "--new", "--window", "0", "check connector"],
                capture_output=True, text=True,
                env=_clean_env(AGY_AT_HOME_CONNECTOR="My Local Tools"),
                timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("My Local Tools", r.stdout)
            self.assertNotIn("AGY at Home", r.stdout)

        check = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); from agy_at_home import bridge; "
             "assert bridge.CONNECTOR_TYPED == '@My'; "
             "assert bridge.NO_TOOLS.search(\"I can't reach My Local Tools right now\"); "
             "assert not bridge.NO_TOOLS.search('Here is the answer.')" % str(REPO_ROOT)],
            capture_output=True, text=True,
            env=_clean_env(AGY_AT_HOME_CONNECTOR="My Local Tools"),
            timeout=15,
        )
        self.assertEqual(check.returncode, 0, check.stderr)

    def test_help_models_and_hidden_aliases(self) -> None:
        r = subprocess.run(
            [sys.executable, "-I", str(BRIDGE), "--help"],
            capture_output=True, text=True, env=_clean_env(), timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        for token in ("deep", "fast", "code", "auto", "AGY_AT_HOME_CONNECTOR", "AGY_AT_HOME_ACCOUNT"):
            self.assertIn(token, r.stdout)
        for level in ("neon-low", "neon-medium", "neon-high"):
            self.assertIn(level, r.stdout)
        self.assertNotRegex(r.stdout.lower(), r"\b(?:neon|hydrogen)\b(?!-)")

        with tempfile.TemporaryDirectory() as tmp:
            for alias in ("neon", "hydrogen"):
                res = subprocess.run(
                    [sys.executable, "-I", str(BRIDGE), "--print-prompt", "-C", tmp,
                     "--new", "--window", "0", "--model", alias, "alias check"],
                    capture_output=True, text=True, env=_clean_env(), timeout=15,
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_module_exports_and_browser_session(self) -> None:
        sys.path.insert(0, str(REPO_ROOT))
        try:
            from agy_at_home import bridge
        finally:
            if sys.path and sys.path[0] == str(REPO_ROOT):
                sys.path.pop(0)

        self.assertEqual(bridge.STATE_FOLDER, ".agy-at-home")
        self.assertEqual(bridge.MODELS, {
            "deep": "Deeper analysis",
            "fast": "Everyday help",
            "code": "Code & complex work",
            "auto": "Auto",
        })
        self.assertIsInstance(bridge.CDP_PORT, int)
        self.assertIsInstance(bridge.AGENT_BROWSER, list)
        self.assertIsInstance(bridge.PROFILE, Path)
        self.assertTrue(callable(bridge.main))
        self.assertTrue(callable(bridge.browser_binary))

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            sess = bridge.browser_session(p)
            expected = "agyh-" + hashlib.sha1(str(p.resolve()).encode()).hexdigest()[:8]
            self.assertRegex(sess, r"^agyh-[0-9a-f]{8}$")
            self.assertEqual(sess, expected)

    def test_inbox_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r1 = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--print-prompt", "-C", tmp,
                 "--new", "--window", "0", "Say hello"],
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)

            r2 = subprocess.run(
                [str(INBOX), "answer", tmp, "q1"],
                input="Hello from the model!\n",
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("Saved answer q1", r2.stdout)
            self.assertIn("SESSION_OVER", r2.stdout)

            ans = root / ".agy-at-home" / "answers" / "q1.md"
            self.assertTrue(ans.is_file())
            self.assertEqual(ans.read_text(), "Hello from the model!\n")

    def test_inbox_only_open_session_and_missing_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # No open session -> exit 4
            r_none = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--inbox-only", "-C", tmp, "queued?"],
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            self.assertEqual(r_none.returncode, 4, r_none.stderr)
            self.assertFalse((root / ".agy-at-home" / "questions" / "q1.md").exists())

            # Start a session with a 10-minute window
            r_start = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--print-prompt", "-C", tmp,
                 "--new", "--window", "10", "first question"],
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            self.assertEqual(r_start.returncode, 0, r_start.stderr)

            # Queue q2 via --inbox-only while a background thread answers it through the inbox
            def deliver_q2() -> None:
                q2 = root / ".agy-at-home" / "questions" / "q2.md"
                for _ in range(50):
                    if q2.is_file():
                        break
                    time.sleep(0.05)
                w = subprocess.run(
                    [str(INBOX), "wait", tmp],
                    capture_output=True, text=True, env=_clean_env(), timeout=15,
                )
                assert w.returncode == 0 and "QUESTION q2" in w.stdout, w.stdout + w.stderr
                (root / ".agy-at-home" / "answers" / "q2.md").write_text("second answer\n")

            t = threading.Thread(target=deliver_q2, daemon=True)
            t.start()
            r_q2 = subprocess.run(
                [sys.executable, "-I", str(BRIDGE), "--inbox-only", "-C", tmp,
                 "--timeout", "10", "second question"],
                capture_output=True, text=True, env=_clean_env(), timeout=15,
            )
            t.join(timeout=5)
            self.assertEqual(r_q2.returncode, 0, r_q2.stderr)
            self.assertEqual(r_q2.stdout.strip(), "second answer")
            self.assertIn("open session (", r_q2.stderr)


class FakeBrowser:
    """In-memory stand-in for bridge.Browser (no subprocesses, no real browser)."""

    def __init__(
        self,
        *,
        account_label: str = "Google Account: Test User (user@example.com)",
        url: str = "https://gemini.google.com/u/1/app",
        chat_url: str = "https://gemini.google.com/u/1/app/deadbeef",
        initial_mode: str = "Auto",
        allowed_modes: set[str] | None = None,
        upgrade_on_locked: bool = True,
        has_task: bool = True,
        task_after: int = 0,
        menu_items: list[str] | None = None,
        blocking_dialog: dict | None = None,
        reply: str = "",
        banners: list[str] | None = None,
    ) -> None:
        self.account_label = account_label
        self.url = url
        self.chat_url = chat_url
        self.mode = initial_mode
        self.allowed_modes = allowed_modes if allowed_modes is not None else {"Auto"}
        self.upgrade_on_locked = upgrade_on_locked
        self.has_task = has_task
        self.task_after = task_after          # the Task switch shows up only after this many snapshots
        self.snapshots = 0
        self.waits: list[str] = []
        self.menu_items = menu_items if menu_items is not None else ["AGY at Home"]
        self.blocking_dialog = blocking_dialog
        self.reply = reply
        self.banners = banners or []
        self.menu_open = False
        self.upgrade_modal_heading: str | None = None
        self.mention_open = False
        self.commands: list[tuple[str, ...]] = []
        self.tab_closed = 0
        self.sent_enter = False

    def _snapshot(self) -> str:
        lines: list[str] = []
        if self.upgrade_modal_heading:
            lines.append(f'heading "{self.upgrade_modal_heading}" [level=2]')
            lines.append('button "Upgrade" [ref=e90]')
            lines.append('button "Not now" [ref=e91]')
            return "\n".join(lines)
        lines.append(f'button "Open mode picker, currently {self.mode}" [ref=e1]')
        if self.menu_open:
            for idx, label in enumerate(("Auto", "Everyday help", "Deeper analysis", "Code & complex work"), start=10):
                prefix = "Selected " if label == self.mode else ""
                lines.append(f'menuitemradio "{prefix}{label}" [ref=e{idx}]')
        if self.has_task and self.snapshots > self.task_after:
            lines.append('button "Task" [ref=e2]')
        lines.append('textbox "Enter a prompt for Gemini" [ref=e3]')
        if self.mention_open:
            for idx, item in enumerate(self.menu_items, start=30):
                lines.append(f'menuitem "{item}" [ref=e{idx}]')
        return "\n".join(lines)

    def run(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        self.commands.append(args)
        if args[:2] == ("tab", "close"):
            self.tab_closed += 1
            return ""
        if args[:2] == ("tab", "new"):
            return ""
        if args[:2] == ("get", "url"):
            return self.chat_url if self.sent_enter else self.url
        if args[:2] == ("snapshot", "-i"):
            self.snapshots += 1
            return self._snapshot()
        if args[0] == "wait":
            return ""
        if args[:2] == ("click", "@e1"):
            self.menu_open = True
            return ""
        if args[:2] == ("click", "@e91"):
            self.upgrade_modal_heading = None
            return ""
        modes_by_ref = {f"@e{i}": m for i, m in enumerate(
            ("Auto", "Everyday help", "Deeper analysis", "Code & complex work"), start=10)}
        menu_click = args[0] == "click" and len(args) >= 2 and self.menu_open and args[1] in modes_by_ref
        if menu_click or (args[:2] == ("find", "text") and len(args) >= 4 and args[3] == "click"):
            target = modes_by_ref[args[1]] if menu_click else args[2]
            self.menu_open = False
            if target in self.allowed_modes:
                self.mode = target
            elif self.upgrade_on_locked:
                self.upgrade_modal_heading = (
                    "Unlock more models" if target == "Everyday help" else f"Unlock {target}"
                )
            return ""
        if args[0] == "type" and len(args) >= 3 and args[2].startswith("@"):
            self.mention_open = True
            return ""
        if args[:2] == ("press", "Escape"):
            self.menu_open = False
            self.mention_open = False
            self.upgrade_modal_heading = None
            return ""
        if args[:2] == ("press", "Enter"):
            self.sent_enter = True
            return ""
        return ""

    def wait_fn(self, js: str, timeout_ms: int) -> None:
        self.waits.append(js)
        self.commands.append(("wait_fn", js))
        return None

    def eval(self, js: str):
        if "accounts.google.com" in js and "sign in" in js:
            return getattr(self, "signed_out", False)
        if "Google Account" in js:
            return self.account_label
        if '[role="dialog"]' in js:
            if self.upgrade_modal_heading:
                return {
                    "heading": self.upgrade_modal_heading,
                    "text": f"{self.upgrade_modal_heading}\nFrontier-level reasoning\nUpgrade\nNot now",
                }
            return self.blocking_dialog
        if "^not now$" in js:
            if self.upgrade_modal_heading:
                self.upgrade_modal_heading = None
                return True
            return False
        return None

    def try_ref(self, pattern: str, tries: int = 2, delay: float = 0.5) -> str | None:
        for _ in range(tries):
            m = re.search(pattern + r'[^\n]*?\bref=(e\d+)', self.run("snapshot", "-i"))
            if m:
                return "@" + m.group(1)
        return None

    def ref(self, pattern: str, tries: int = 10) -> str:
        found = self.try_ref(pattern, tries=1, delay=0)
        if found:
            return found
        raise RuntimeError(f"couldn't find {pattern!r} on the page")

    def generating(self) -> bool:
        return False

    def allow_prompts(self) -> bool:
        return False

    def last_reply(self) -> str:
        return self.reply

    def page_banners(self) -> list[str]:
        return list(self.banners)


class _HealthHandler(BaseHTTPRequestHandler):
    status_code = 200

    def do_GET(self) -> None:
        if self.path == "/health":
            self.send_response(self.status_code)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, fmt: str, *args) -> None:
        pass


def _free_closed_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class BridgePlansAndErrorsTest(unittest.TestCase):
    def setUp(self) -> None:
        # The bridge reads these at import; another test module may have loaded this machine's config first.
        for name, value in (("ACCOUNT", ""), ("CONNECTOR", "AGY at Home"), ("CONNECTOR_TYPED", "@AGY"),
                            ("_PICKED_LABEL", None)):
            patcher = mock.patch.object(bridge, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        patcher = mock.patch.object(bridge, "ACCOUNT_CACHE", Path(cache.name) / "accounts.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def _start(self, fb: "FakeBrowser", task: bool = True) -> tuple[str, str]:
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"), \
                redirect_stderr(err):
            url = bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "auto", task=task, account="")
        return url, err.getvalue()

    def test_waits_for_full_page_load_before_looking_for_controls(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"})
        self._start(fb)
        loaded = fb.commands.index(("wait_fn", 'document.readyState === "complete"'))
        first_look = fb.commands.index(("snapshot", "-i"))
        self.assertLess(loaded, first_look)

    def test_slow_task_switch_is_found_and_clicked(self) -> None:
        # On a slow connection the switch appears seconds after the prompt box.
        fb = FakeBrowser(allowed_modes={"Auto"}, task_after=12)
        url, err = self._start(fb)
        self.assertEqual(url, fb.chat_url)
        self.assertIn(("click", "@e2"), fb.commands)
        self.assertIn("mode: Task", err)
        self.assertNotIn("no Task mode", err)
        self.assertEqual(bridge._task_mode_known("user@example.com"), True)

    def test_account_without_task_mode_is_remembered_and_checked_quickly_next_time(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, has_task=False)
        _, err = self._start(fb)
        self.assertIn("this account has no Task mode; using Chat", err)
        self.assertEqual(bridge._task_mode_known("user@example.com"), False)
        first = fb.snapshots

        fb2 = FakeBrowser(allowed_modes={"Auto"}, has_task=False)
        self._start(fb2)
        self.assertLess(fb2.snapshots, first - 20)      # 3 looks instead of 30

    def test_known_task_account_on_slow_load_says_so_and_keeps_the_memory(self) -> None:
        bridge._remember_task_mode("user@example.com", True)
        fb = FakeBrowser(allowed_modes={"Auto"}, task_after=10_000)
        _, err = self._start(fb)
        self.assertIn("didn't load within", err)
        self.assertNotIn("no Task mode", err)
        self.assertEqual(bridge._task_mode_known("user@example.com"), True)

    def test_page_still_loading_is_logged_not_fatal(self) -> None:
        br = mock.Mock()
        br.wait_fn.side_effect = RuntimeError("agent-browser wait --fn: timeout")
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertFalse(bridge.wait_page_loaded(br, timeout_s=5))
        self.assertIn("still loading after 5s", err.getvalue())

    # ---- model "best": Neon on a paid plan, Auto otherwise, tested at the start of every chat

    def _best(self, fb: "FakeBrowser", account: str = "") -> str:
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"), \
                redirect_stderr(err):
            bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "best", task=False, account=account)
        return err.getvalue()

    @staticmethod
    def _tried_deep(fb: "FakeBrowser") -> bool:
        return ("click", "@e12") in fb.commands     # the "Deeper analysis" menu item

    def test_best_uses_neon_on_a_paid_account(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto", "Everyday help", "Deeper analysis", "Code & complex work"})
        err = self._best(fb)
        self.assertEqual(fb.mode, "Deeper analysis")
        self.assertIn("model: Deeper analysis", err)
        self.assertEqual(bridge.known_plan("user@example.com"), "paid")

    def test_best_falls_back_to_auto_on_a_free_account_and_remembers(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=True, initial_mode="Auto")
        err = self._best(fb)
        self.assertEqual(fb.mode, "Auto")
        self.assertIn("can't use Neon (Gemini asks to upgrade); using Auto", err)
        self.assertIsNone(fb.upgrade_modal_heading)      # the upgrade prompt was dismissed
        self.assertTrue(fb.sent_enter)                    # and the chat still went out
        self.assertEqual(bridge.known_plan("user@example.com"), "free")

        fb2 = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=True)
        err2 = self._best(fb2)
        self.assertFalse(self._tried_deep(fb2))          # known free: straight to Auto
        self.assertIn("has no paid plan", err2)

    def test_best_retries_neon_once_the_free_answer_is_old(self) -> None:
        bridge.remember_plan("user@example.com", False)
        data = json.loads(bridge.ACCOUNT_CACHE.read_text())
        data["user@example.com"]["plan_checked"] -= bridge.FREE_PLAN_RECHECK + 1
        bridge.ACCOUNT_CACHE.write_text(json.dumps(data))
        fb = FakeBrowser(allowed_modes={"Auto", "Deeper analysis"})   # upgraded since
        self._best(fb)
        self.assertEqual(fb.mode, "Deeper analysis")
        self.assertEqual(bridge.known_plan("user@example.com"), "paid")

    def test_best_notices_a_switch_from_a_pro_to_a_free_account(self) -> None:
        pro = FakeBrowser(account_label="Google Account: Pro (pro@example.com)",
                          allowed_modes={"Auto", "Deeper analysis"})
        self._best(pro)
        self.assertEqual(pro.mode, "Deeper analysis")

        # Signed out of the pro account and into a free one: the new email has no record, so Neon is
        # tried, Gemini asks to upgrade, and the chat goes out in Auto.
        free = FakeBrowser(account_label="Google Account: Free (free@example.com)", allowed_modes={"Auto"})
        err = self._best(free)
        self.assertEqual(free.mode, "Auto")
        self.assertIn("free@example.com can't use Neon", err)
        self.assertEqual(bridge.known_plan("pro@example.com"), "paid")
        self.assertEqual(bridge.known_plan("free@example.com"), "free")

    def test_best_on_a_pro_account_that_lost_its_plan(self) -> None:
        bridge.remember_plan("user@example.com", True)
        fb = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=True)
        err = self._best(fb)
        self.assertEqual(fb.mode, "Auto")
        self.assertIn("using Auto", err)
        self.assertEqual(bridge.known_plan("user@example.com"), "free")

    def test_best_keeps_a_paid_record_when_the_picker_just_did_not_switch(self) -> None:
        bridge.remember_plan("user@example.com", True)
        fb = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=False)
        self._best(fb)
        self.assertEqual(fb.mode, "Auto")
        self.assertEqual(bridge.known_plan("user@example.com"), "paid")

    def test_signed_out_browser_gets_a_clear_error(self) -> None:
        fb = FakeBrowser(account_label="", allowed_modes={"Auto"})
        fb.signed_out = True
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(bridge.SignedOutError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "best", task=False, account="")
        self.assertIn("agy-at-home browser open", str(ctx.exception))
        self.assertFalse(fb.sent_enter)

    def test_pinned_account_signed_out_and_another_signed_in(self) -> None:
        fb = FakeBrowser(account_label="Google Account: Free (free@example.com)", allowed_modes={"Auto"})
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "best", task=False, account="pro@example.com")
        msg = str(ctx.exception)
        self.assertIn("signed in as free@example.com", msg)
        self.assertIn("agy-at-home account use free@example.com", msg)
        self.assertFalse(fb.sent_enter)

    def test_upgrade_modal_detected_dismissed_and_raises_plan_error(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=True, has_task=False)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(bridge.PlanError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "deep", task=False, account="")
            self.assertEqual(ctx.exception.exit_code, 5)
            self.assertIn("Deeper analysis", str(ctx.exception))
            self.assertIn("-m auto", str(ctx.exception))
            # Modal was dismissed via "Not now" (@e91)
            self.assertIsNone(fb.upgrade_modal_heading)
            self.assertIn(("click", "@e91"), fb.commands)

    def test_mode_stays_on_auto_without_modal_raises_plan_error(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, upgrade_on_locked=False)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(bridge.PlanError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "code", task=False, account="")
            self.assertEqual(ctx.exception.exit_code, 5)
            self.assertIn("Code & complex work", str(ctx.exception))

    def test_task_mode_fallback_logs_and_continues(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, has_task=False, menu_items=["AGY at Home"])
        err = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"), \
                redirect_stderr(err):
            url = bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "auto", task=True, account="")
        self.assertEqual(url, fb.chat_url)
        self.assertIn("this account has no Task mode; using Chat", err.getvalue())

    def test_blocking_dialog_before_prompt_reports_heading_and_text(self) -> None:
        fb = FakeBrowser(
            allowed_modes={"Auto"},
            has_task=False,
            blocking_dialog={"heading": "Verify it's you", "text": "Verify it's you\nPlease confirm your account."},
        )
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "auto", task=False, account="")
            self.assertIn("Verify it's you", str(ctx.exception))
            self.assertIn("Please confirm your account.", str(ctx.exception))

    def test_connector_missing_raises_exit_6_and_lists_menu_items(self) -> None:
        fb = FakeBrowser(allowed_modes={"Auto"}, has_task=False, menu_items=["Google Drive", "YouTube"])
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(bridge, "ensure_browser"), \
                mock.patch("time.sleep"):
            with self.assertRaises(bridge.ConnectorError) as ctx:
                bridge.start_chat(fb, Path(tmp), "q1", "hello", 0, "auto", task=False, account="", connector="AGY at Home")
            self.assertEqual(ctx.exception.exit_code, 6)
            msg = str(ctx.exception)
            self.assertIn('No connector named "AGY at Home"', msg)
            self.assertIn("agy-at-home setup", msg)
            self.assertIn("AGY_AT_HOME_CONNECTOR", msg)
            self.assertIn("Google Drive", msg)
            self.assertIn("YouTube", msg)

    def test_limit_pattern_matching(self) -> None:
        positives = [
            "You've reached your limit for Deeper analysis. Try again tomorrow at 3:00 PM.",
            "You reached your usage limit. Try again later.",
            "Daily limit for this model reached. Try again at 10:00 AM.",
            "Please try again after 5:00 PM.",
            "High demand right now. Try again in 2 hours.",
            "We've switched to Everyday help until your limit resets.",
            "Upgrade to Google AI Pro for higher limits.",
            "You have reached the hourly limit on this account.",
        ]
        for sample in positives:
            got = bridge.extract_limit_message(sample)
            self.assertIsNotNone(got, f"should match: {sample!r}")

        negatives = [
            "Here is the summary of bridge.py. Everything looks clean.",
            "All 12 tests passed in 0.4s.",
            "",
        ]
        for sample in negatives:
            self.assertIsNone(bridge.extract_limit_message(sample), f"should not match: {sample!r}")

    def test_normal_reply_mentioning_upgrades_is_not_a_limit(self) -> None:
        answer = ("I switched to pytest and suggest you upgrade to Python 3.12. The rate limit for this "
                  "endpoint is 10/s; try again in CI after the change. ") * 3
        self.assertIsNone(bridge.extract_limit_message(reply=answer))
        self.assertIsNone(bridge.extract_limit_message(reply="I switched to pytest. Upgrade to 3.12."))
        self.assertIsNotNone(bridge.extract_limit_message(
            reply="You've reached your limit for Deeper analysis. Try again tomorrow."))

    def test_usage_limit_in_turn_exits_7_never_saved_as_answer(self) -> None:
        fb = FakeBrowser(
            allowed_modes={"Auto"},
            has_task=False,
            menu_items=["AGY at Home"],
            banners=["You've reached your limit for Deeper analysis. Try again tomorrow."],
            reply="",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Advance time past the 60s startup threshold and 15s check interval cleanly
            t_vals = iter([1000.0, 1000.0, 1000.0, 1000.0, 1070.0, 1070.0, 1090.0, 1090.0, 1110.0, 1110.0])
            cur = [1000.0]

            def fake_time() -> float:
                try:
                    cur[0] = next(t_vals)
                except StopIteration:
                    cur[0] += 20.0
                return cur[0]

            err = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "1"}), \
                    mock.patch.object(bridge, "Browser", return_value=fb), \
                    mock.patch.object(bridge, "ensure_browser"), \
                    mock.patch("time.time", side_effect=fake_time), \
                    mock.patch("time.sleep"), \
                    redirect_stderr(err):
                code = bridge.main(["-C", tmp, "--new", "--window", "0", "--model", "auto", "hello"])
            self.assertEqual(code, 7, err.getvalue())
            self.assertIn("You've reached your limit for Deeper analysis", err.getvalue())
            self.assertFalse((root / ".agy-at-home" / "answers" / "q1.md").exists())

    def test_silent_mode_switch_warning_after_answer(self) -> None:
        fb = FakeBrowser(allowed_modes={"Deeper analysis", "Everyday help"}, initial_mode="Deeper analysis")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ans_path = root / ".agy-at-home" / "answers" / "q1.md"

            def fake_start_chat(*args, **kwargs):
                ans_path.parent.mkdir(parents=True, exist_ok=True)
                ans_path.write_text("Here is the answer.\n")
                bridge._PICKED_LABEL = "Deeper analysis"   # what start_chat saw when it picked the mode
                fb.mode = "Everyday help"  # Gemini silently switched modes
                return fb.chat_url

            err, out = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "1"}), \
                    mock.patch.object(bridge, "Browser", return_value=fb), \
                    mock.patch.object(bridge, "start_chat", side_effect=fake_start_chat), \
                    mock.patch("time.sleep"), \
                    redirect_stderr(err), redirect_stdout(out):
                code = bridge.main(["-C", tmp, "--new", "--window", "0", "--model", "deep", "hello"])
            self.assertEqual(code, 0, err.getvalue())
            self.assertIn("Here is the answer.", out.getvalue())
            self.assertIn("Gemini switched this chat to Everyday help", err.getvalue())

    def test_server_health_check_local_and_public(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _HealthHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        closed_port = _free_closed_port()
        try:
            # 1. Local + public both healthy
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "0", "AGY_AT_HOME_STRIP_PROXY": "1"}), \
                    mock.patch.object(bridge, "_server_install", return_value={"env": {"PORT": str(port), "PUBLIC_URL": f"http://127.0.0.1:{port}"}}):
                bridge.check_mcp_server()

            # 2. Local healthy, no PUBLIC_URL -> skips the public check quietly
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "0"}), \
                    mock.patch.object(bridge, "_server_install", return_value={"env": {"PORT": str(port)}}), \
                    redirect_stderr(err):
                bridge.check_mcp_server()
            self.assertEqual(err.getvalue(), "")

            # 3. Local closed port -> ServerError (exit 8)
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "0"}), \
                    mock.patch.object(bridge, "_server_install", return_value={"env": {"PORT": str(closed_port)}}):
                with self.assertRaises(bridge.ServerError) as ctx:
                    bridge.check_mcp_server()
                self.assertEqual(ctx.exception.exit_code, 8)
                self.assertIn("agy-at-home server start", str(ctx.exception))

            # 4. Local healthy, public closed -> ServerError (exit 8)
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "0", "AGY_AT_HOME_STRIP_PROXY": "1"}), \
                    mock.patch.object(bridge, "_server_install", return_value={"env": {"PORT": str(port), "PUBLIC_URL": f"http://127.0.0.1:{closed_port}"}}):
                with self.assertRaises(bridge.ServerError) as ctx:
                    bridge.check_mcp_server()
                self.assertEqual(ctx.exception.exit_code, 8)
                self.assertIn("agy-at-home server status", str(ctx.exception))

            # 5. Skipped with AGY_AT_HOME_SKIP_SERVER_CHECK=1 even on closed port
            with mock.patch.dict(os.environ, {"AGY_AT_HOME_SKIP_SERVER_CHECK": "1"}), \
                    mock.patch.object(bridge, "_server_install", return_value={"env": {"PORT": str(closed_port)}}):
                bridge.check_mcp_server()
        finally:
            server.shutdown()
            server.server_close()

    def test_exit_code_mapping_and_runner_hints(self) -> None:
        cases = [
            (bridge.PlanError("locked"), 5),
            (bridge.ConnectorError("missing"), 6),
            (bridge.UsageLimitError("limit"), 7),
            (bridge.ServerError("down"), 8),
            (RuntimeError("generic"), 1),
        ]
        for exc, expected in cases:
            err = io.StringIO()
            with mock.patch.object(bridge, "_main", side_effect=exc), redirect_stderr(err):
                self.assertEqual(bridge.main([]), expected)
            self.assertIn(str(exc), err.getvalue())

        for code in (1, 3, 4, 5, 6, 7, 8):
            self.assertIn(code, runner.EXIT_HINTS)
        self.assertNotIn("probably used up", runner.EXIT_HINTS[3])

    def test_probe_account_free_and_paid_and_cli_json(self) -> None:
        # Free account: only Auto works, no Task mode, connector present, restores Auto, closes tab
        fb_free = FakeBrowser(
            account_label="Google Account: Free User (free@example.com)",
            url="https://gemini.google.com/u/2/app",
            allowed_modes={"Auto"},
            has_task=False,
            menu_items=["AGY at Home"],
        )
        with mock.patch.object(bridge, "ensure_browser"), \
                mock.patch.object(bridge, "Browser", return_value=fb_free), \
                mock.patch("time.sleep"):
            info = bridge.probe_account(account="", connector="AGY at Home")
        self.assertEqual(info, {
            "account": "free@example.com",
            "modes": {"auto": True, "fast": False, "deep": False, "code": False},
            "task_mode": False,
            "connector": True,
            "url_prefix": "https://gemini.google.com/u/2",
        })
        self.assertEqual(fb_free.mode, "Auto")
        self.assertEqual(fb_free.tab_closed, 1)
        self.assertFalse(fb_free.sent_enter)

        # Paid account via main(["--probe"]) prints JSON and restores Auto
        fb_paid = FakeBrowser(
            account_label="Google Account: Paid User (paid@example.com)",
            url="https://gemini.google.com/u/0/app",
            allowed_modes={"Auto", "Everyday help", "Deeper analysis", "Code & complex work"},
            has_task=True,
            menu_items=["AGY at Home"],
        )
        out = io.StringIO()
        with mock.patch.object(bridge, "ensure_browser"), \
                mock.patch.object(bridge, "Browser", return_value=fb_paid), \
                mock.patch("time.sleep"), \
                redirect_stdout(out):
            rc = bridge.main(["--probe"])
        self.assertEqual(rc, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(parsed["modes"], {"auto": True, "fast": True, "deep": True, "code": True})
        self.assertTrue(parsed["task_mode"])
        self.assertTrue(parsed["connector"])
        self.assertEqual(fb_paid.mode, "Auto")
        self.assertEqual(fb_paid.tab_closed, 1)

        # Tab still closed if an error occurs mid-probe
        fb_err = FakeBrowser()
        fb_err.wait_fn = mock.Mock(side_effect=RuntimeError("boom"))
        with mock.patch.object(bridge, "ensure_browser"), \
                mock.patch.object(bridge, "Browser", return_value=fb_err):
            with self.assertRaises(RuntimeError):
                bridge.probe_account()
        self.assertEqual(fb_err.tab_closed, 1)


if __name__ == "__main__":
    unittest.main()
