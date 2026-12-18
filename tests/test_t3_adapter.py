"""Tests for the optional local T3 adapter (no browser, no network)."""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

REPO = Path(__file__).resolve().parent.parent
T3 = REPO / "t3"
sys.path.insert(0, str(T3))

import settings  # noqa: E402
import local_acp  # noqa: E402
import project  # noqa: E402


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = Path(self.temp.name) / "config"
        self.addCleanup(settings.reload)
        self.environ = patch.dict(os.environ, {"NEONLOOP_CONFIG": str(self.config)}, clear=False)
        self.environ.start()
        self.addCleanup(self.environ.stop)
        for name in (
            "NEONLOOP_ACCOUNT",
            "NEONLOOP_ARTIFACTS",
            "NEONLOOP_PROFILE",
            "NEONLOOP_BROWSER",
            "NEONLOOP_BASES",
        ):
            os.environ.pop(name, None)
        settings.reload()

    def test_reads_private_config(self):
        self.config.write_text(
            "# comment\n"
            "NEONLOOP_ACCOUNT = you@example.com\n"
            "export NEONLOOP_ARTIFACTS='/tmp/runtime folder'\n"
            "NEONLOOP_BROWSER=/usr/bin/chromium\n"
        )
        settings.reload()
        self.assertEqual(settings.account(), "you@example.com")
        self.assertEqual(str(settings.artifacts()), "/tmp/runtime folder")
        self.assertEqual(settings.browser(), "/usr/bin/chromium")

    def test_environment_overrides_file(self):
        self.config.write_text("NEONLOOP_ACCOUNT=file@example.com\n")
        settings.reload()
        with patch.dict(os.environ, {"NEONLOOP_ACCOUNT": "env@example.com"}):
            self.assertEqual(settings.account(), "env@example.com")

    def test_missing_account_is_explicit(self):
        with self.assertRaisesRegex(RuntimeError, "NEONLOOP_ACCOUNT"):
            settings.account()

    def test_bases_are_configurable(self):
        with patch.dict(os.environ, {"NEONLOOP_BASES": "/tmp/one:/tmp/two"}):
            self.assertEqual(settings.bases(), (Path("/tmp/one"), Path("/tmp/two")))

    def test_default_bases_include_workspace(self):
        self.assertIn(settings.artifacts() / "workspace", settings.bases())


class AdapterTests(unittest.TestCase):
    def test_no_personal_account_in_adapter_sources(self):
        for path in T3.iterdir():
            if path.is_file():
                self.assertNotIn("@gmail.com", path.read_text(errors="ignore"), path.name)

    def test_models_offer_each_level(self):
        names = {item["modelId"]: item["name"] for item in local_acp.model_list()}
        self.assertEqual(names["neon-low"], "Gemini 4 Neon · Low")
        self.assertEqual(names["neon-medium"], "Gemini 4 Neon · Medium")
        self.assertEqual(names["deep"], "Gemini 4 Neon · High")
        self.assertEqual(names["best"], "Best (Neon High)")
        self.assertEqual(set(local_acp.models), {"deep", "neon-medium", "neon-low", "fast", "auto", "best"})

    def test_retry_delays_bounded_to_initial_request(self):
        self.assertEqual(local_acp.retry_delay(True, 0), 4)
        self.assertEqual(local_acp.retry_delay(True, 1), 12)
        self.assertIsNone(local_acp.retry_delay(True, 2))
        self.assertIsNone(local_acp.retry_delay(False, 0))

    def test_history_text_strips_t3_metadata(self):
        text = "<user_request>first</user_request>\n<runtime_info>abc</runtime_info>"
        self.assertEqual(local_acp.history_text(text), "first")
        self.assertEqual(local_acp.history_text("plain"), "plain")

    def test_service_error_retried_at_most_twice(self):
        async def run():
            for first, errors, calls in (
                (True, [local_acp.GeminiServiceError(), "ok"], 2),
                (True, [local_acp.GeminiServiceError()] * 3, 3),
                (False, [local_acp.GeminiServiceError()], 1),
                (True, [RuntimeError("timeout")], 1),
            ):
                chat = Mock()
                chat.cancel.is_set.return_value = False
                chat.cancel.wait.return_value = False
                chat.ask.side_effect = errors
                try:
                    value = await local_acp.request(chat, "prompt", "deep", AsyncMock(), first)
                    self.assertEqual(value, "ok")
                except RuntimeError:
                    pass
                self.assertEqual(chat.ask.call_count, calls)
                self.assertEqual(chat.restart_chat.call_count, calls - 1)

            chat = Mock()
            chat.cancel.is_set.return_value = False
            chat.cancel.wait.return_value = True
            chat.ask.side_effect = local_acp.GeminiServiceError()
            self.assertIsNone(await local_acp.request(chat, "prompt", "deep", AsyncMock(), True))
            chat.restart_chat.assert_not_called()

        asyncio.run(run())

    def test_project_mapping_and_plan_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch.object(project, "BASES", (root,)), patch.object(project, "ART", root):
                self.assertEqual(project.project(root), root)
                with self.assertRaises(ValueError):
                    project.project(Path("/"))
                env = project.env_for(root, plan=True)
                self.assertEqual(env["WORKSPACE"], str(root))
                self.assertEqual(env["AGY_PLAN"], "1")
                self.assertEqual(project.normalize(root, {"path": "/workspace/a.txt"}), {"path": "a.txt"})
                with self.assertRaises(ValueError):
                    project.normalize(root, {"path": "../outside"})


if __name__ == "__main__":
    unittest.main()
