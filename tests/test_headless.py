import unittest
from unittest.mock import patch
from agy_at_home import bridge


class HeadlessTests(unittest.TestCase):
    def test_visible_browser_blocks_chat(self):
        with patch.object(bridge, "cdp_up", return_value=True), \
             patch("agy_at_home.commands._find_bridge_browser_pids", return_value=[]):
            with self.assertRaisesRegex(RuntimeError, "headless"):
                bridge.ensure_browser()
            bridge.ensure_browser(interactive=True)

    def test_no_cleanup_in_visible_browser(self):
        from agy_at_home import runner
        with patch.object(bridge, "cdp_up", return_value=True), \
             patch.object(bridge, "_require_headless", side_effect=RuntimeError), \
             patch.object(runner.subprocess, "run") as run:
            runner.close_tab(None)
            run.assert_not_called()

    def test_launch_modes(self):
        for interactive in (True, False):
            with patch.object(bridge, "cdp_up", side_effect=[False, True]), \
                 patch.object(bridge, "browser_binary", return_value="chromium"), \
                 patch.object(bridge, "profile_dir"), patch.object(bridge, "_browser_log"), \
                 patch.object(bridge.os, "close"), patch.object(bridge, "_require_headless") as verify, \
                 patch.object(bridge.subprocess, "Popen") as launch:
                bridge.ensure_browser(interactive=interactive)
                self.assertEqual("--headless=new" in launch.call_args.args[0], not interactive)
                self.assertEqual(verify.called, not interactive)
