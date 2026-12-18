"""Unit tests for agy_at_home.update (offline, no real remote/sudo/systemctl)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from agy_at_home import update


def _init_git_repo(path: Path, *, origin: str = "https://github.com/rohan-patnaik/neonloop.git") -> None:
    """Create a real local temporary git repo with one initial commit on main."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test User",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test User",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True, capture_output=True, env=env)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True, env=env)
    subprocess.run(["git", "-C", str(path), "commit", "-m", "initial"], check=True, capture_output=True, env=env)


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class TestVersionCompare(unittest.TestCase):
    def test_parse_and_numeric_compare(self) -> None:
        self.assertEqual(update.parse_version("0.6.0"), (0, 6, 0))
        self.assertEqual(update.parse_version("v0.10.2"), (0, 10, 2))
        self.assertIsNone(update.parse_version("v0.6.0-rc1"))
        self.assertIsNone(update.parse_version("not-a-version"))

        # Numeric comparison: 0.10.0 > 0.9.0 (lexicographic would get this wrong)
        self.assertEqual(update.compare_versions("0.9.0", "v0.10.0"), -1)
        self.assertEqual(update.compare_versions("v0.10.0", "0.9.0"), 1)
        self.assertEqual(update.compare_versions("0.6.0", "v0.6.0"), 0)
        self.assertEqual(update.compare_versions("1.0.0", "0.99.99"), 1)

    def test_is_agy_remote_url(self) -> None:
        self.assertTrue(update.is_agy_remote_url("https://github.com/rohan-patnaik/neonloop.git"))
        self.assertTrue(update.is_agy_remote_url("https://github.com/rohan-patnaik/neonloop"))
        self.assertTrue(update.is_agy_remote_url("git@github.com:rohan-patnaik/neonloop.git"))
        self.assertTrue(update.is_agy_remote_url("ssh://git@github.com/rohan-patnaik/neonloop.git"))
        # Never update the fork from upstream or a legacy remote
        self.assertFalse(update.is_agy_remote_url("https://github.com/Wizhill05/neon-acp.git"))
        self.assertFalse(update.is_agy_remote_url("git@github.com:Wizhill05/neon-acp"))
        # Foreign repos rejected
        self.assertFalse(update.is_agy_remote_url("https://github.com/other/agy-at-home.git"))
        self.assertFalse(update.is_agy_remote_url("https://gitlab.com/rohan-patnaik/neonloop.git"))
        self.assertFalse(update.is_agy_remote_url("not a url"))


class TestCheckMode(unittest.TestCase):
    def test_check_api_ok_update_available(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "VERSION", "0.6.0"),
            mock.patch.object(update, "find_source_clone", return_value=None),
            mock.patch.object(update.urllib.request, "urlopen", return_value=_FakeHTTPResponse({"tag_name": "v0.7.0"})) as m_open,
            redirect_stdout(out),
        ):
            rc = update.main(["--check"])
        self.assertEqual(rc, 1)
        self.assertIn("0.6.0", out.getvalue())
        self.assertIn("v0.7.0", out.getvalue())
        # Verify timeout=10 and User-Agent header
        req = m_open.call_args.args[0]
        self.assertEqual(m_open.call_args.kwargs.get("timeout"), 10)
        self.assertEqual(req.get_header("User-agent"), "agy-at-home/0.6.0")

    def test_check_api_ok_up_to_date(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "VERSION", "0.7.0"),
            mock.patch.object(update, "find_source_clone", return_value=None),
            mock.patch.object(update.urllib.request, "urlopen", return_value=_FakeHTTPResponse({"tag_name": "v0.7.0"})),
            redirect_stdout(out),
        ):
            rc = update.main(["--check"])
        self.assertEqual(rc, 0)
        self.assertIn("up to date", out.getvalue())

    def test_check_api_fail_falls_back_to_ls_remote(self) -> None:
        ls_out = (
            "aaa111\trefs/tags/v0.6.0\n"
            "bbb222\trefs/tags/v0.6.0^{}\n"
            "ccc333\trefs/tags/v0.10.0\n"
            "ddd444\trefs/tags/v0.9.0\n"
        )
        fake_proc = subprocess.CompletedProcess(["git"], 0, stdout=ls_out, stderr="")
        out = io.StringIO()
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "VERSION", "0.6.0"),
            mock.patch.object(update, "find_source_clone", return_value=Path("/tmp/fake-clone")),
            mock.patch.object(update.urllib.request, "urlopen", side_effect=OSError("network down")),
            mock.patch.object(update, "_run_git", return_value=fake_proc) as m_git,
            redirect_stdout(out),
        ):
            rc = update.main(["--check"])
        self.assertEqual(rc, 1)
        self.assertIn("v0.10.0", out.getvalue())
        m_git.assert_called_once()
        self.assertEqual(m_git.call_args.args[0], ["ls-remote", "--tags", "origin"])
        self.assertEqual(m_git.call_args.kwargs.get("cwd"), Path("/tmp/fake-clone"))

    def test_check_api_and_ls_remote_both_fail_returns_12(self) -> None:
        err = io.StringIO()
        fake_proc = subprocess.CompletedProcess(["git"], 128, stdout="", stderr="fatal: could not read")
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "find_source_clone", return_value=None),
            mock.patch.object(update.urllib.request, "urlopen", side_effect=OSError("offline")),
            mock.patch.object(update, "_run_git", return_value=fake_proc),
            redirect_stderr(err),
        ):
            rc = update.main(["--check"])
        self.assertEqual(rc, 12)
        self.assertIn("could not check latest release", err.getvalue())


class TestDirtyCloneRefused(unittest.TestCase):
    def test_dirty_tracked_file_refused_with_stash_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "agy-at-home"
            _init_git_repo(repo)
            # Modify tracked file
            (repo / "README.md").write_text("modified\n", encoding="utf-8")

            err = io.StringIO()
            with (
                mock.patch.object(update.system, "refuse_root", return_value=None),
                mock.patch.object(update, "VERSION", "0.6.0"),
                mock.patch.object(update, "get_latest_release", return_value=("v0.7.0", "api")),
                mock.patch.object(update, "ensure_source_clone", return_value=repo),
                redirect_stderr(err),
            ):
                rc = update.run_update(yes=True)

            self.assertEqual(rc, 12)
            self.assertIn("uncommitted changes", err.getvalue())
            self.assertIn("stash", err.getvalue())
            # Verify user change was never discarded
            self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "modified\n")

    def test_non_main_branch_with_local_commits_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "agy-at-home"
            _init_git_repo(repo)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test User",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test User",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "my-feature"], check=True, capture_output=True, env=env)
            (repo / "README.md").write_text("feature work\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-am", "local work"], check=True, capture_output=True, env=env)

            msg = update.check_clone_clean(repo)
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertIn("my-feature", msg)
            self.assertIn("checkout main", msg)

    def test_clean_feature_branch_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "agy-at-home"
            _init_git_repo(repo)
            subprocess.run(["git", "-C", str(repo), "checkout", "-b", "fresh-branch"], check=True, capture_output=True)
            msg = update.check_clone_clean(repo)
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertIn("fresh-branch", msg)

    def test_clean_main_and_detached_release_tag_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "agy-at-home"
            _init_git_repo(repo)
            # Untracked file should not block update
            (repo / "scratch.txt").write_text("untracked\n", encoding="utf-8")
            self.assertIsNone(update.check_clone_clean(repo))

            subprocess.run(["git", "-C", str(repo), "tag", "v0.6.0"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "checkout", "--detach", "v0.6.0"], check=True, capture_output=True)
            self.assertIsNone(update.check_clone_clean(repo))


class TestAlreadyUpToDate(unittest.TestCase):
    def test_already_up_to_date_exits_0_without_reinstalling(self) -> None:
        out = io.StringIO()
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "VERSION", "0.7.0"),
            mock.patch.object(update, "get_latest_release", return_value=("v0.7.0", "api")),
            mock.patch.object(update, "ensure_source_clone") as m_clone,
            mock.patch.object(update, "_reinstall") as m_reinstall,
            redirect_stdout(out),
        ):
            rc = update.run_update(yes=True)
        self.assertEqual(rc, 0)
        self.assertIn("Already up to date", out.getvalue())
        m_clone.assert_not_called()
        m_reinstall.assert_not_called()


class TestPrefixDetection(unittest.TestCase):
    def test_prefix_detection(self) -> None:
        self.assertIsNone(update.detect_install_prefix(Path("/usr/local/lib/agy-at-home/agy_at_home")))
        self.assertEqual(
            update.detect_install_prefix(Path("/home/alice/.local/lib/agy-at-home/agy_at_home")),
            "/home/alice/.local",
        )
        self.assertEqual(
            update.detect_install_prefix(Path("/opt/custom/lib/agy-at-home/agy_at_home")),
            "/opt/custom",
        )
        # Running directly from a source checkout defaults to None (/usr/local)
        self.assertIsNone(update.detect_install_prefix(Path("/home/alice/src/agy-at-home/agy_at_home")))


class TestAgentModeAndSudo(unittest.TestCase):
    def test_agent_mode_needs_sudo_exits_10_with_quoted_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "dir with spaces"
            clone.mkdir()
            (clone / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            out = io.StringIO()
            with (
                mock.patch.object(update.system, "can_sudo_noninteractive", return_value=False),
                mock.patch.object(update.config, "server_install", return_value={"unit": "agy-at-home-server.service", "env": {}}),
                mock.patch.object(update.subprocess, "run") as m_run,
                redirect_stdout(out),
            ):
                rc = update._reinstall(clone, prefix=None, agent=True)

            self.assertEqual(rc, 10)
            m_run.assert_not_called()
            text = out.getvalue()
            expected_cmd = f"cd '{clone}' && ./install.sh --yes && systemctl --user try-restart agy-at-home-server.service"
            self.assertIn(expected_cmd, text)
            self.assertIn("NEEDS SUDO", text)

    def test_custom_prefix_reinstalls_without_sudo_in_agent_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "src"
            clone.mkdir()
            (clone / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            fake_res = subprocess.CompletedProcess(["./install.sh", "--yes"], 0)
            with (
                mock.patch.object(update.system, "can_sudo_noninteractive", return_value=False),
                mock.patch.object(update.subprocess, "run", return_value=fake_res) as m_run,
            ):
                rc = update._reinstall(clone, prefix="/home/alice/.local", agent=True)

            self.assertEqual(rc, 0)
            m_run.assert_called_once()
            self.assertEqual(m_run.call_args.kwargs["env"]["PREFIX"], "/home/alice/.local")


class TestServerRestart(unittest.TestCase):
    def test_server_not_restarted_when_inactive(self) -> None:
        with (
            mock.patch.object(update.shutil, "which", return_value="/usr/bin/systemctl"),
            mock.patch.object(update.setup, "_unit_active", return_value=False),
            mock.patch.object(update.config, "server_install", return_value={"unit": "agy-at-home-server.service", "env": {}}),
            mock.patch.object(update.subprocess, "run") as m_run,
        ):
            restarted, ok = update._restart_server_if_active()
        self.assertFalse(restarted)
        self.assertTrue(ok)
        m_run.assert_not_called()

    def test_server_restarted_when_active_and_checks_health(self) -> None:
        out = io.StringIO()
        fake_restart = subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr="")
        with (
            mock.patch.object(update.shutil, "which", return_value="/usr/bin/systemctl"),
            mock.patch.object(update.setup, "_unit_active", return_value=True),
            mock.patch.object(update.subprocess, "run", return_value=fake_restart) as m_run,
            mock.patch.object(update.config, "server_install", return_value={"env": {"PORT": "8795"}}),
            mock.patch.object(update.setup, "_wait_health", return_value=(True, 200, "ok")) as m_health,
            redirect_stdout(out),
        ):
            restarted, ok = update._restart_server_if_active(health_timeout=2.0, health_poll=0.1)

        self.assertTrue(restarted)
        self.assertTrue(ok)
        m_run.assert_called_once_with(
            ["systemctl", "--user", "restart", update.system.SERVER_UNIT],
            capture_output=True,
            text=True,
            timeout=30,
        )
        m_health.assert_called_once_with("http://127.0.0.1:8795/health", proxy=False, timeout_s=2.0, poll_s=0.1)
        self.assertIn("healthy", out.getvalue().lower())

    def test_server_restart_health_fail_reports_failure(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        fake_restart = subprocess.CompletedProcess(["systemctl"], 0, stdout="", stderr="")
        with (
            mock.patch.object(update.shutil, "which", return_value="/usr/bin/systemctl"),
            mock.patch.object(update.setup, "_unit_active", return_value=True),
            mock.patch.object(update.subprocess, "run", return_value=fake_restart),
            mock.patch.object(update.config, "server_install", return_value={"env": {"PORT": "8791"}}),
            mock.patch.object(update.setup, "_wait_health", return_value=(False, 0, "connection refused")),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            restarted, ok = update._restart_server_if_active(health_timeout=1.0, health_poll=0.1)

        self.assertTrue(restarted)
        self.assertFalse(ok)
        self.assertIn("FAIL", err.getvalue())


class TestCliAndFlow(unittest.TestCase):
    def test_help_prints_help_and_exits_0(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc = update.main(["--help"])
        self.assertEqual(rc, 0)
        self.assertEqual(out.getvalue(), update.HELP)
        self.assertIn("Exit codes:", out.getvalue())

    def test_bad_flag_combinations_exit_2(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(update.main(["--to", "v0.7.0", "--main"]), 2)
            self.assertEqual(update.main(["--check", "--main"]), 2)
            self.assertEqual(update.main(["--check", "--to", "v0.7.0"]), 2)

    def test_no_tty_without_yes_or_agent_exits_2(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = False
        with (
            mock.patch.object(update.system, "refuse_root", return_value=None),
            mock.patch.object(update, "VERSION", "0.6.0"),
            mock.patch.object(update, "get_latest_release", return_value=("v0.7.0", "api")),
            mock.patch.object(update.sys, "stdin", fake_stdin),
            mock.patch.dict(os.environ, {}, clear=False),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            os.environ.pop("AGY_AT_HOME_AGENT", None)
            rc = update.run_update(yes=False, agent=False)
        self.assertEqual(rc, 2)
        self.assertIn("0.6.0 -> 0.7.0", out.getvalue())

    def test_refuse_root_exits_2(self) -> None:
        with mock.patch.object(update.system, "refuse_root", return_value=2):
            self.assertEqual(update.run_update(yes=True), 2)
            self.assertEqual(update.run_check(), 2)

    def test_full_release_update_with_local_bare_remote(self) -> None:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "remote.git"
            seed = root / "seed"
            clone = root / "clone"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, env=env)
            subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True, env=env)
            (seed / "agy_at_home").mkdir()
            (seed / "agy_at_home" / "__init__.py").write_text('VERSION = "0.6.0"\n', encoding="utf-8")
            (seed / "install.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "add", "."], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(seed), "commit", "-m", "v0.6.0 release"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(seed), "tag", "v0.6.0"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main", "--tags"], check=True, capture_output=True, env=env)

            # Local checkout starts at v0.6.0
            subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True, env=env)

            # Remote advances with a new release v0.7.0
            (seed / "agy_at_home" / "__init__.py").write_text('VERSION = "0.7.0"\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(seed), "commit", "-am", "bump to 0.7.0"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(seed), "tag", "v0.7.0"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(seed), "push", "origin", "main", "--tags"], check=True, capture_output=True, env=env)

            out = io.StringIO()
            with (
                mock.patch.object(update.system, "refuse_root", return_value=None),
                mock.patch.object(update, "VERSION", "0.6.0"),
                mock.patch.object(update, "get_latest_release", return_value=("v0.7.0", "api")),
                mock.patch.object(update, "ensure_source_clone", return_value=clone),
                mock.patch.object(update, "_reinstall", return_value=0) as m_reinstall,
                mock.patch.object(update, "_restart_server_if_active", return_value=(False, True)) as m_restart,
                redirect_stdout(out),
            ):
                rc = update.run_update(
                    yes=True,
                    package_dir=Path("/home/alice/.local/lib/agy-at-home/agy_at_home"),
                )

            self.assertEqual(rc, 0)
            m_reinstall.assert_called_once_with(clone, "/home/alice/.local", agent=False)
            m_restart.assert_called_once()
            text = out.getvalue()
            self.assertIn("Updating 0.6.0 -> 0.7.0", text)
            self.assertIn("bump to 0.7.0", text)
            self.assertIn("Updated to 0.7.0", text)
            self.assertIn("agy-at-home doctor", text)
            # The clone stays on main (fast-forwarded to the tag), so `git pull` keeps working.
            branch = subprocess.run(["git", "-C", str(clone), "symbolic-ref", "--short", "HEAD"],
                                    capture_output=True, text=True)
            self.assertEqual(branch.stdout.strip(), "main")
            head = subprocess.run(["git", "-C", str(clone), "rev-parse", "HEAD"], capture_output=True, text=True)
            tag = subprocess.run(["git", "-C", str(clone), "rev-parse", "v0.7.0^{commit}"], capture_output=True, text=True)
            self.assertEqual(head.stdout.strip(), tag.stdout.strip())

    def test_unpushed_commit_on_main_refused(self) -> None:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = root / "remote.git", root / "clone"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True, env=env)
            subprocess.run(["git", "clone", str(bare), str(clone)], check=True, capture_output=True, env=env)
            (clone / "README.md").write_text("x\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(clone), "add", "."], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(clone), "commit", "-m", "first"], check=True, capture_output=True, env=env)
            subprocess.run(["git", "-C", str(clone), "push", "-u", "origin", "main"], check=True, capture_output=True, env=env)
            (clone / "README.md").write_text("mine\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(clone), "commit", "-am", "unpushed"], check=True, capture_output=True, env=env)
            msg = update.check_clone_clean(clone)
            self.assertIsNotNone(msg)
            assert msg is not None
            self.assertIn("not on GitHub", msg)


if __name__ == "__main__":
    unittest.main()
