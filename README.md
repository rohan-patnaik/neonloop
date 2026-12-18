# NeonLoop

Use Gemini Neon in T3 Code or Zed and choose how much thinking it does. This is an MIT-licensed fork of [AGY at Home by Wizhill05](https://github.com/Wizhill05/agy-at-home). It keeps the upstream command name and ACP provider ID for compatibility.

| Editor choice | CLI flag |
| --- | --- |
| Neon Low | `-m neon-low` |
| Neon Medium | `-m neon-medium` |
| Neon High | `-m neon-high` |

Run `agy-at-home config t3` after setup. Choose **AGY at Home** in T3 Code and select a Neon level. Explicit levels start a fresh chat and check the selected thinking level before sending the prompt. Use `agy-at-home update --main` for fork updates.

**Access and safety.** Your Google account must already offer Neon, Thinking level, and custom connectors. A Jio subscription alone does not guarantee access. This fork uses the upstream Chromium and MCP setup. The original demo used a local Firefox adapter. The default installer exposes shell and file tools through a public endpoint. Read the [sandbox instructions](docs/server.md#modes) before installing and use a dedicated workspace.

## Headless chats on Linux

After interactive setup, close the dedicated sign-in browser before your first prompt. Chat turns launch Chromium with `--headless=new` and reuse that process across turns. Gemini still runs in a browser and receives your prompts and tool results. Its tabs stay off the desktop. A visible browser on the debugging port blocks chat instead of receiving your prompt.

To sign in again, finish active turns, run `agy-at-home browser stop` then `agy-at-home browser open`. Close the login browser when done. Setup and account probes can open a visible browser.

## Optional local T3 Code adapter

The [`t3/`](t3/README.md) folder contains a local T3 Code adapter that runs Gemini turns in a separate headless Chromium profile, maps each T3 project to its real folder, and keeps project commands in a no-network sandbox. It offers the three Neon levels (plus Hydrogen, Auto and Best), verifies the signed-in account and selected thinking level, and retries an explicit Gemini service error at most twice before any tool runs. Account details and paths live in the private `~/.config/neonloop/config` file and are never committed. The default `agy-at-home` provider above does not use this adapter.

## Upstream architecture

**Run the Gemini web app as a coding agent on your machine.** AGY at Home combines four pieces in one repo: an [MCP](https://modelcontextprotocol.io) server (`server/`) that gives the model file and shell tools, a browser bridge (`agy_at_home/bridge.py`) that drives `gemini.google.com` over CDP, an [Agent Client Protocol](https://agentclientprotocol.com) (ACP) agent for editors like [T3 Code](https://github.com/pingdotgg/t3code) and [Zed](https://zed.dev/docs/ai/external-agents), and a terminal CLI (`agy-at-home ask`).

> Not affiliated with or endorsed by Google. "AGY" here is only this project's name.

## How it works

```
 agy-at-home ask (terminal) ─┐
                             ├─▶ runner ──runs──▶ bridge (agy_at_home/bridge.py) ──CDP──▶ browser ──▶ gemini.google.com
 ACP client ──▶ agy-at-home acp ─┘    ▲                                                                    │ tool calls
                                      │ tails activity.jsonl                                               ▼
                                      └────────────── server (server/server.py, MCP) ◀── public https URL ◀─┘
                                                           │ answers via agy-at-home-inbox (run by the model)
```

- Each prompt runs the bridge in the target folder. It opens a new chat in a dedicated browser profile, attaches the **AGY at Home** connector, and closes the tab when the turn ends (answered, failed or cancelled).
- Follow-ups open a new chat by default and list the session's earlier question and answer files (`.agy-at-home/questions/qN.md` and `.agy-at-home/answers/qN.md`). To keep one chat open for follow-ups instead, set `AGY_AT_HOME_WINDOW` to a number of minutes.
- The server writes every tool call to `<STATE_DIR>/activity.jsonl`. The runner tails that log and streams file reads, searches, commands and edits to your terminal or ACP client.
- Session state is saved under `~/.cache/agy-at-home/sessions/`, so follow-ups keep working if an ACP client restarts the agent process between turns.
- Models: `best` (the default: Neon, "Deeper analysis", when the signed-in Google account has a paid plan, Auto when it doesn't; checked at the start of every chat, so switching accounts needs no setting change), `deep` (always "Deeper analysis"), `code` ("Code & complex work"), `fast` ("Everyday help") and `auto` (the web app's "Auto" mode).

## Quick start

```bash
git clone https://github.com/rohan-patnaik/neonloop.git && cd neonloop
./install.sh          # never run with sudo; it asks for your password when a step needs root
```

Review each prompt. The defaults include full access and Tailscale Funnel. Choose sandbox mode to restrict access. **`agy-at-home setup`** installs what is missing, sets up your public HTTPS address, and starts the server. You only do three things yourself, in a browser:

- sign in to Tailscale (and approve Funnel if Tailscale asks)
- sign in to Google in the browser window setup opens
- add the connector in Gemini (setup opens the page, copies the URL, and shows each click)

Both `./install.sh` and `agy-at-home setup` can be interrupted with Ctrl+C and re-run to resume where they stopped. Never run `./install.sh`, `agy-at-home setup`, or `agy-at-home uninstall` with `sudo`.

Once setup completes:

```bash
agy-at-home ask "why does the build fail?"
agy-at-home config t3                     # prints the T3 Code provider entry (or: config zed)
```

`PREFIX=~/.local ./install.sh` installs without sudo into `~/.local/lib/agy-at-home` and `~/.local/bin`. Root-owned is the default because in full mode the model has no sudo and cannot replace files under `/usr/local`. For scripted/manual setup details, see [docs/setup.md](docs/setup.md).

Requirements: Linux with systemd, Python 3.10+ for the agent/CLI (standard library only), `uv` (Python 3.12+) and `bubblewrap` for the server, Node.js 18+ for `agent-browser`, a Chromium-based browser, and a personal Google account (18+, US, Gemini Apps History on, English) with custom connectors in the Gemini web app. Without a paid Google AI plan, only `auto` mode is available (no Task mode); the default model, `best`, uses Auto on such accounts by itself.

### Agent skill

`install.sh` also installs [`skills/agy-at-home/SKILL.md`](skills/agy-at-home/SKILL.md) into `~/.agents/skills/agy-at-home/`, where opencode, Codex and other coding agents look for skills. It tells an agent how to ask Gemini about a folder, finish or repair setup with `setup --agent`, and change settings. `agy-at-home update` refreshes it, `agy-at-home uninstall` removes it, and `AGY_AT_HOME_NO_SKILL=1 ./install.sh` skips it. A `SKILL.md` you wrote yourself in that folder is never overwritten.

## Connect Gemini (the only manual part)

Requirements: a personal Google account (18+, US, **Gemini Apps History** on, language **English**).

`agy-at-home setup` opens the Connectors page (`https://gemini.google.com/u/<n>/customize/connectors`) in the bridge browser and copies `<public-url>/mcp` to your clipboard. Follow the six screens:

1. Click **+** (Create custom app) at the top right.
2. **MCP Server URL:** paste `https://<your-host>/mcp` (copied to the clipboard), then click **Next**.
3. Tick **"I understand and accept…"**, then click **Connect**.
4. Google: **"Link your Google Account and …"** — click **Agree and continue**.
5. **"Authorize AGY at Home"** page from this machine: enter the **Passphrase** (`agy-at-home server passphrase`), then click **Authorize**.
6. **"Save your custom app"**: set **App name** to **AGY at Home**, then click **Connect**.

Optional (for unattended runs): on the same Connectors page under **Custom apps** → **AGY at Home** → **Available actions**, set **Read only** and **Write / delete** to **Allow**. Otherwise Gemini asks before tool calls and AGY at Home clicks "Allow once" for you.

Check everything end to end at any time:

```bash
agy-at-home doctor --live
```

## CLI usage

```bash
# Ask a question about the current directory
agy-at-home ask "why does the build fail?"

# Pipe a question on stdin
git diff | agy-at-home ask "review this diff for bugs"

# Target another folder and use the fast model
agy-at-home ask -C ~/src/my-app -m fast "find where retries are configured"

# Continue the last `ask` session in this folder
agy-at-home ask -c "write a test for that case"

# Quiet mode (answer on stdout, hide progress and tool lines on stderr)
agy-at-home ask -q "list the exported functions in api.py"
```

Flags for `agy-at-home ask`:

- `-C DIR`: project folder to work in (default: current directory).
- `-m best|neon-low|neon-medium|neon-high|deep|code|fast|auto`: model choice (default: `AGY_AT_HOME_MODEL`, or `best`).
- `-c`: continue the last `ask` session for that folder.
- `--chat`: turn off Task mode (Task mode is on by default).
- `--window MIN`: keep one chat open for `MIN` minutes (default: `0`).
- `--timeout SEC`: seconds to wait for an answer (default: `3600`).
- `--account EMAIL`: require a specific Google account in the browser profile.
- `-q`: hide progress and tool call lines on stderr.

The answer goes to stdout only; progress and one line per tool call (`read`, `$`, `edit`, `ok`/`failed`) go to stderr.

Exit codes:

| Code | Meaning |
|---|---|
| `0` | Answered |
| `1` | Timeout, browser error or account mismatch |
| `2` | Usage error |
| `3` | Model had no tools after a retry (usually connector or quota) |
| `4` | `--inbox-only` found no open session (bridge) |
| `5` | Model not available on this Google account's plan |
| `6` | Connector missing from Gemini's `@` menu |
| `7` | Usage limit reached |
| `8` | MCP server or public tunnel is down |
| `130` | Interrupted with Ctrl-C (run cancelled and tab closed) |

### Commands

Every command supports `--help` (`agy-at-home help <command>`). See [docs/cli.md](docs/cli.md) for the full CLI reference.

| Command | What it does |
|---|---|
| `setup`, `status`, `doctor` | Guided setup, one-screen status (`--json`), and full diagnostics (`--live`) |
| `ask`, `acp`, `bridge` | Ask from the terminal, run as an ACP editor agent, or drive the bridge directly |
| `config`, `browser`, `account`, `model`, `connector` | Change everyday settings, pick/open/restart the browser, switch account/model, view or rename the connector |
| `server`, `tunnel`, `logs` | Control the MCP server and public tunnel, view server/browser/setup logs |
| `update`, `completion`, `version`, `uninstall` | Update, shell completions (`bash`/`zsh`/`fish`), version check, and clean removal |

## Using it from an ACP client

Print the snippet for your editor and add it to its settings:

```bash
agy-at-home config t3     # ~/.t3/userdata/settings.json under providerInstances
agy-at-home config zed    # ~/.config/zed/settings.json under agent_servers
```

In T3 Code, pick **AGY at Home** as the provider and choose **Neon High** in a thread, or delegate to it from another agent:

```text
delegate_task(task: "<brief>", role: "review",
              target: { providerInstanceId: "agy-at-home", model: "neon-high" })
```

Send another message to the same thread for a follow-up. Interrupt the thread or cancel the delegated task to stop a run.

## Configuration

Settings live in `~/.config/agy-at-home/config` as `KEY=VALUE` lines, or in the environment (the environment wins). Every value is exported to the bridge process, and `~` is expanded in each `:`-separated path segment. See [config.example](config.example).

| Setting | Default | What it sets |
|---|---|---|
| `AGY_AT_HOME_CONFIG` | `~/.config/agy-at-home/config` | Path to the config file itself |
| `AGY_AT_HOME_PATH` | | Folders prepended to `PATH` (for clients with a short `PATH`) |
| `AGY_AT_HOME_CACHE` | `~/.cache/agy-at-home` | Saved sessions, `active/` markers, `cli-last/` and `agent.log` |
| `AGY_AT_HOME_BRIDGE` | `python3 -I <package>/bridge.py` | Bridge command (split on spaces) |
| `AGY_AT_HOME_SERVER_UNIT` | `agy-at-home-server` | Server systemd user unit name |
| `AGY_AT_HOME_SERVER_DIR` | Unit's `WorkingDirectory` | Path to the `server/` folder |
| `AGY_AT_HOME_SERVER_ENV` | Unit's `EnvironmentFile` or `~/.config/agy-at-home/server.env` | Server environment file |
| `AGY_AT_HOME_ACTIVITY` | `<server STATE_DIR>/activity.jsonl` | Server activity log |
| `AGY_AT_HOME_MODEL` | `best` | Default model for `ask` and `acp` (`best`, `neon-low`, `neon-medium`, `neon-high`, `deep`, `code`, `fast`, or `auto`) |
| `AGY_AT_HOME_TIMEOUT` | `3600` | Seconds to wait for an answer |
| `AGY_AT_HOME_WINDOW` | `0` | Minutes to keep one chat open for follow-ups (`0` closes after each turn) |
| `AGY_AT_HOME_PAGE_WAIT` | `60` | Seconds to wait for the Gemini page to finish loading before using it |
| `AGY_AT_HOME_TASK_WAIT` | `30` | Seconds to look for the Chat/Task switch once the page has loaded (raise it on a slow connection) |
| `AGY_AT_HOME_ACCOUNT` | Browser default | Expected Google account email |
| `AGY_AT_HOME_CONNECTOR` | `AGY at Home` | Connector name in the web app's `@` menu |
| `AGY_AT_HOME_CDP_PORT` | `9226` | Browser DevTools debugging port |
| `AGY_AT_HOME_BROWSER` | First installed of Chrome, Chromium, Brave, Edge, or Vivaldi on `PATH` | Browser binary to launch (name on `PATH` or full path) |
| `AGY_AT_HOME_BROWSER_PROFILE` | `~/.config/agy-at-home/browser-profile` | Dedicated browser profile directory |
| `AGY_AT_HOME_BROWSER_ARGS` | | Extra browser flags (space-separated) |
| `AGY_AT_HOME_DISPLAY` | | X display for the browser (for example `:99` on headless servers) |
| `AGY_AT_HOME_AGENT_BROWSER` | `agent-browser` | `agent-browser` command |
| `AGY_AT_HOME_STRIP_PROXY` | off | Set to `1` to clear `http(s)_proxy` before launching the browser |

Server settings live separately in `~/.config/agy-at-home/server.env`. See [docs/server.md](docs/server.md).

### Choosing the browser

No browser is bundled. AGY at Home drives any installed Chromium-based browser (Chrome, Chromium, Brave, Edge, Vivaldi, and others like Ardia) over the Chrome DevTools Protocol (CDP) using `agent-browser`. Firefox and Safari are not supported because they do not speak CDP.

Pick a browser without editing files directly:

```bash
agy-at-home config set AGY_AT_HOME_BROWSER brave-browser   # or a full path like /usr/bin/vivaldi
agy-at-home config get AGY_AT_HOME_BROWSER
agy-at-home config list
```

To attach to a browser you start yourself, launch it with a separate profile and the CDP port (Chrome refuses remote debugging on the default profile):

```bash
google-chrome --remote-debugging-port=9226 --user-data-dir="$HOME/.config/agy-at-home/browser-profile"
```

Use a dedicated debugging port (default `9226`) and browser profile for NeonLoop. For all browser settings (`AGY_AT_HOME_BROWSER`, `AGY_AT_HOME_BROWSER_ARGS`, `AGY_AT_HOME_BROWSER_PROFILE`, `AGY_AT_HOME_CDP_PORT`, `AGY_AT_HOME_AGENT_BROWSER`) and browsers with their own agent CLI (such as Ardia), see [Choosing the browser in docs/setup.md](docs/setup.md#choosing-the-browser).

## Limits

- **One task per folder.** Starting a new task in a folder closes any previous chat for that folder. Do not run two tasks in the same folder at once.
- **Cancel may not stop a tool call already running.** Cancelling kills the bridge and closes the tab, but a tool call the server already started can finish on its own. Check the folder for late changes.
- **The server folder is hidden from the model.** Threads opened inside `server/` cannot read or edit files there.
- **Path-less tool calls** (such as `date` with no path argument) are only shown when one run is active. When two runs are active at the same time, path-less calls are hidden.
- **The activity log records tool arguments,** including up to 4,000 characters of file writes and 2,000 characters of previews. It lives in `STATE_DIR` (mode 600), which the model cannot read, but any process running as your user can.
- **Edits requested by another agent.** Some ACP clients tag delegated messages as coming from another agent, which can make the model refuse file edits. Prompts you send directly or via `agy-at-home ask` work normally.

## Security

In full mode, the model can read, modify and delete files your user account can access, and run commands with network access (including `localhost`). The server runs commands under `bubblewrap` with `no_new_privs` (no sudo), hides `server/`, `STATE_DIR`, `~/.config/agy-at-home` and `~/.cloudflared`, and mounts startup and `PATH` directories read-only.

Use a VM, a spare machine, a dedicated user account, or sandboxed mode (`./install.sh --server <url> ~/projects`). Read [docs/server.md](docs/server.md#security) before running in full mode.

## Tests

```bash
python3 -m unittest discover -s tests
```

The unit tests run offline with a fake bridge and cover the ACP protocol, runner, CLI, config, session persistence, concurrent tool attribution, cancel and `doctor`.

To test the MCP server's OAuth flow, tools and sandbox protections against a throwaway instance, see [Tests in docs/server.md](docs/server.md#tests).

## Coming from neon-acp or fatypc?

Every command, setting, folder and systemd unit has a new name. See [docs/migrating.md](docs/migrating.md) for the full mapping table and step-by-step migration instructions.

## License

MIT, see [LICENSE](LICENSE).
