"""Protocol tests for agy-at-home acp with a fake bridge (no browser, no network).

Run: python3 -m unittest tests.test_protocol -v
"""
import json
import os
import subprocess
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "bin" / "agy-at-home"

FAKE_BRIDGE = textwrap.dedent("""\
    #!/bin/bash
    # Fake bridge: logs its args, writes activity for its own folder plus one path-less call.
    me=$(basename "$PWD")
    echo "[agy-at-home] args: $*" >&2
    n=$(( $(cat "$AGY_AT_HOME_CACHE/n" 2>/dev/null || echo 0) + 1 ))
    mkdir -p "$AGY_AT_HOME_CACHE"
    echo $n > "$AGY_AT_HOME_CACHE/n"
    echo "[agy-at-home 00:00:00] q$n: opening a new chat for $PWD" >&2
    echo "[agy-at-home] chat: https://gemini.google.com/app/fake-$me" >&2
    q=$(cat)
    echo "$q" > "$AGY_AT_HOME_CACHE/last-question"
    q=$(echo "$q" | tail -n 1)
    sleep 0.3
    echo "[agy-at-home] passed through: ${AGY_AT_HOME_TEST_SETTING:-unset}" >&2
    L="${FAKE_LOG:-$AGY_AT_HOME_ACTIVITY}"
    echo "{\\"id\\":\\"$me-read\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"start\\",\\"args\\":{\\"path\\":\\"$PWD/x.py\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-read\\",\\"tool\\":\\"read_file\\",\\"phase\\":\\"end\\",\\"ok\\":true,\\"preview\\":\\"ok\\"}" >> "$L"
    echo "{\\"id\\":\\"$me-cmd\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"cat $PWD/y\\",\\"cwd\\":\\".\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-bare\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"date\\",\\"cwd\\":\\".\\"}}" >> "$L"
    echo "{\\"id\\":\\"$me-inbox\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"start\\",\\"args\\":{\\"command\\":\\"agy-at-home-inbox wait $PWD\\"}}" >> "$L"
    echo "{\\"id\\":\\"stray\\",\\"tool\\":\\"run_command\\",\\"phase\\":\\"end\\",\\"ok\\":true,\\"preview\\":\\"x\\"}" >> "$L"
    sleep 1.5
    [ "$q" = "fail" ] && { echo "[agy-at-home] error: boom" >&2; exit 3; }
    [ "$q" = "slow" ] && sleep 30
    echo "answer to: $q"
""")


class Agent:
    def __init__(self, env):
        self.p = subprocess.Popen(
            [str(AGENT), "acp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.updates = []
        self.n = 0

    def rpc(self, method, params):
        self.n += 1
        mid = self.n
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n")
        self.p.stdin.flush()
        while True:
            msg = json.loads(self.p.stdout.readline())
            if msg.get("method") == "session/update":
                self.updates.append(msg["params"]["update"])
            if msg.get("id") == mid:
                return msg

    def notify(self, method, params):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n")
        self.p.stdin.flush()

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)
        self.p.stdout.close()

    def kinds(self, kind):
        return [u for u in self.updates if u["sessionUpdate"] == kind]

    def text(self, kind):
        return "".join(u["content"]["text"] for u in self.kinds(kind))


class ProtocolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        fake = self.tmp / "fake-bridge"
        fake.write_text(FAKE_BRIDGE)
        fake.chmod(0o755)
        browser = self.tmp / "fake-browser"
        browser.write_text('#!/bin/bash\necho "$*" >> "%s"\n' % (self.tmp / "browser.log"))
        browser.chmod(0o755)
        (self.tmp / "a").mkdir()
        (self.tmp / "b").mkdir()
        self.env = dict(
            # Nothing inherited from this machine's config or from other test modules in this process
            {k: v for k, v in os.environ.items() if not k.startswith("AGY_AT_HOME_")},
            AGY_AT_HOME_BRIDGE=str(fake),
            AGY_AT_HOME_ACTIVITY=str(self.tmp / "activity.jsonl"),
            AGY_AT_HOME_CACHE=str(self.tmp / "cache"),
            AGY_AT_HOME_AGENT_BROWSER=str(browser),
            AGY_AT_HOME_CDP_PORT="1",
            AGY_AT_HOME_CONFIG=str(self.tmp / "no-config"),
        )
        self.env.pop("AGY_AT_HOME_WINDOW", None)

    def start(self, **env):
        a = Agent(dict(self.env, **env))
        init = a.rpc("initialize", {"protocolVersion": 1})["result"]
        self.assertTrue(init["agentCapabilities"]["loadSession"])
        self.assertEqual(init["agentInfo"]["name"], "agy-at-home")
        self.assertEqual(init["agentInfo"]["title"], "AGY at Home")
        return a

    def test_neon_choice_reaches_bridge(self):
        a = self.start()
        self.addCleanup(a.close)
        session = a.rpc("session/new", {"cwd": str(self.tmp / "a"), "mcpServers": []})["result"]
        ids = {model["modelId"] for model in session["models"]["availableModels"]}
        self.assertTrue({"neon-low", "neon-medium", "neon-high"} <= ids)
        sid = session["sessionId"]
        self.assertIn("result", a.rpc("session/set_model", {"sessionId": sid, "modelId": "neon-high"}))
        res = a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hello"}]})
        self.assertEqual(res["result"]["stopReason"], "end_turn")
        self.assertIn("--model neon-high", a.text("agent_thought_chunk"))

    def test_prompt_streams_progress_tools_and_answer(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a"), "mcpServers": []})["result"]["sessionId"]
        self.assertTrue(sid.startswith("agyh-"))
        res = a.rpc("session/prompt", {"sessionId": sid, "prompt": [
            {"type": "text", "text": "<t3_code_instructions>noise</t3_code_instructions>hello"}]})
        a.close()
        self.assertEqual(res["result"]["stopReason"], "end_turn")
        self.assertIn("--new", a.text("agent_thought_chunk"))
        self.assertIn("answer to: hello", a.text("agent_message_chunk"))
        self.assertIn("fake-a", a.text("agent_message_chunk"))
        ids = [u["toolCallId"] for u in a.kinds("tool_call")]
        # own read + command, path-less call (only run), no inbox plumbing
        self.assertEqual(ids, ["agyh-a-read", "agyh-a-cmd", "agyh-a-bare"])
        done = [u["toolCallId"] for u in a.kinds("tool_call_update")]
        self.assertEqual(done, ["agyh-a-read"])  # the stray end without a start is dropped

    def test_settings_changed_after_start_reach_new_sessions_and_the_bridge(self):
        # T3 Code / Zed keep the agent running for hours; `agy-at-home model …` or `browser use …`
        # from a terminal must still apply without restarting it.
        conf = self.tmp / "config"
        conf.write_text("AGY_AT_HOME_MODEL=deep\nAGY_AT_HOME_TEST_SETTING=old\n")
        a = self.start(AGY_AT_HOME_CONFIG=str(conf))
        first = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]
        self.assertEqual(first["models"]["currentModelId"], "deep")
        conf.write_text("AGY_AT_HOME_MODEL=fast\nAGY_AT_HOME_TEST_SETTING=new\n")
        second = a.rpc("session/new", {"cwd": str(self.tmp / "b")})["result"]
        self.assertEqual(second["models"]["currentModelId"], "fast")
        self.assertEqual(second["models"]["availableModels"][0]["modelId"], "best")
        res = a.rpc("session/prompt", {"sessionId": second["sessionId"], "prompt": [{"type": "text", "text": "hi"}]})
        a.close()
        self.assertEqual(res["result"]["stopReason"], "end_turn")
        thoughts = a.text("agent_thought_chunk")
        self.assertIn("--model fast", thoughts)
        self.assertIn("passed through: new", thoughts)

    def test_default_model_is_best(self):
        a = self.start()
        res = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]
        a.close()
        self.assertEqual(res["models"]["currentModelId"], "best")

    def test_follow_up_resumes_in_new_process(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/set_model", {"sessionId": sid, "modelId": "fast"})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.close()
        b = self.start()
        loaded = b.rpc("session/load", {"sessionId": sid, "cwd": str(self.tmp / "a"), "mcpServers": []})
        self.assertEqual(loaded["result"]["models"]["currentModelId"], "fast")
        b.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "two"}]})
        b.close()
        thoughts = b.text("agent_thought_chunk")
        self.assertIn("--model fast", thoughts)
        self.assertIn("--window 0", thoughts)
        self.assertIn("--new", thoughts)  # one-shot: every turn is a fresh chat...
        sent = (self.tmp / "cache" / "last-question").read_text()
        self.assertIn("/.agy-at-home/answers/q1.md", sent)  # ...pointed at the earlier Q&A
        self.assertNotIn("q2.md", sent)

    def test_window_mode_reuses_the_chat(self):
        a = self.start(AGY_AT_HOME_WINDOW="10")
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "two"}]})
        a.close()
        self.assertEqual(a.text("agent_thought_chunk").count("--new"), 1)
        self.assertNotIn("answers/", (self.tmp / "cache" / "last-question").read_text())
        self.assertFalse((self.tmp / "browser.log").exists())  # tab stays open for follow-ups

    def test_tab_is_closed_after_each_turn(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "one"}]})
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "fail"}]})
        a.close()
        closes = (self.tmp / "browser.log").read_text().splitlines()
        self.assertEqual(len(closes), 2)
        self.assertTrue(all(c.endswith("--pin-tab tab close") for c in closes))

    def test_concurrent_sessions_only_see_their_own_tool_calls(self):
        seen = {}

        def run(name):
            a = self.start()
            sid = a.rpc("session/new", {"cwd": str(self.tmp / name)})["result"]["sessionId"]
            a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "go"}]})
            a.close()
            seen[name] = [u["toolCallId"] for u in a.kinds("tool_call")]

        threads = [threading.Thread(target=run, args=(n,)) for n in ("a", "b")]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(seen["a"], ["agyh-a-read", "agyh-a-cmd"])
        self.assertEqual(seen["b"], ["agyh-b-read", "agyh-b-cmd"])

    def test_failure_reports_exit_code(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "fail"}]})
        a.close()
        self.assertIn("exit 3", a.text("agent_message_chunk"))
        self.assertIn("agy-at-home doctor", a.text("agent_message_chunk"))

    def test_cancel_stops_the_run(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        threading.Timer(1.0, a.notify, args=("session/cancel", {"sessionId": sid})).start()
        res = a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "slow"}]})
        a.close()
        self.assertEqual(res["result"]["stopReason"], "cancelled")

    def test_unknown_model_and_method(self):
        a = self.start()
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        self.assertIn("error", a.rpc("session/set_model", {"sessionId": sid, "modelId": "nope"}))
        self.assertEqual(a.rpc("does/not/exist", {})["error"]["code"], -32601)
        a.close()

    def test_config_file_fills_in_settings_and_reaches_bridge(self):
        conf = self.tmp / "config"
        conf.write_text("# comment\nexport AGY_AT_HOME_WINDOW=10\nAGY_AT_HOME_TEST_SETTING='from config'\n")
        a = self.start(AGY_AT_HOME_CONFIG=str(conf))
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
        a.close()
        thoughts = a.text("agent_thought_chunk")
        self.assertIn("--window 10", thoughts)
        self.assertIn("passed through: from config", thoughts)

    def test_environment_wins_over_config_file(self):
        conf = self.tmp / "config"
        conf.write_text("AGY_AT_HOME_WINDOW=10\n")
        a = self.start(AGY_AT_HOME_CONFIG=str(conf), AGY_AT_HOME_WINDOW="0")
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
        a.close()
        self.assertIn("--window 0", a.text("agent_thought_chunk"))

    def test_activity_log_found_from_server_settings(self):
        # No AGY_AT_HOME_ACTIVITY: the log is <STATE_DIR from server.env>/activity.jsonl.
        state = self.tmp / "server-state"
        state.mkdir()
        (self.tmp / "xdg" / "agy-at-home").mkdir(parents=True)
        (self.tmp / "xdg" / "agy-at-home" / "server.env").write_text(f"PORT=1\nSTATE_DIR={state}\n")
        env = dict(
            self.env,
            XDG_CONFIG_HOME=str(self.tmp / "xdg"),
            AGY_AT_HOME_SERVER_UNIT="agy-at-home-test-none",
            AGY_AT_HOME_SERVER_DIR=str(self.tmp / "server"),
            FAKE_LOG=str(state / "activity.jsonl"),
        )
        del env["AGY_AT_HOME_ACTIVITY"]
        a = Agent(env)
        a.rpc("initialize", {"protocolVersion": 1})
        sid = a.rpc("session/new", {"cwd": str(self.tmp / "a")})["result"]["sessionId"]
        a.rpc("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]})
        a.close()
        self.assertIn("agyh-a-read", [u["toolCallId"] for u in a.kinds("tool_call")])

    def test_doctor_and_config_commands(self):
        (self.tmp / "xdg" / "agy-at-home").mkdir(parents=True)
        (self.tmp / "xdg" / "agy-at-home" / "server.env").write_text("PORT=1\n")
        env = dict(
            self.env,
            XDG_CONFIG_HOME=str(self.tmp / "xdg"),
            AGY_AT_HOME_SERVER_UNIT="agy-at-home-test-none",
            AGY_AT_HOME_SERVER_DIR=str(self.tmp / "server"),
            NO_COLOR="1",
        )
        doc = subprocess.run([str(AGENT), "doctor"], capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(doc.returncode, 1, doc.stdout + doc.stderr)
        self.assertIn("server isn't installed", doc.stdout)
        self.assertIn("FAIL", doc.stdout)
        conf = subprocess.run([str(AGENT), "config", "t3"], capture_output=True, text=True, env=env)
        self.assertEqual(conf.returncode, 0)
        self.assertIn('"commandPath": "%s"' % AGENT, conf.stdout)
        self.assertIn('"acp"', conf.stdout)
        bad = subprocess.run([str(AGENT), "nonsense"], capture_output=True, text=True, env=env)
        self.assertEqual(bad.returncode, 2)


if __name__ == "__main__":
    unittest.main()
