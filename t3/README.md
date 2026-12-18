# Optional local T3 Code adapter

This folder holds the local adapter used to run Gemini in T3 Code without a visible browser window. The default AGY at Home provider in the rest of this repository uses the upstream CDP bridge; this adapter is an alternative that drives a dedicated signed-in Chromium profile through Playwright.

## What it does

- Maps a T3 Code project to its real folder under `NEONLOOP_BASES` and runs `run_command`, `read_file`, `write_file`, `edit_file`, `list_files` and `search` inside the no-network sandbox.
- Keeps Gemini chat turns in headless Chromium (`--headless=new`). No desktop window, clipboard or debugging port is opened during prompts.
- Offers `neon-low`, `neon-medium`, `neon-high`, `deep`, `fast`, `auto` and `best`, verifies the selected Gemini mode and thinking level before sending, and verifies the signed-in account address.
- Retries an explicit Gemini service error at most twice on the initial request of a turn, before any tool runs. Timeouts and failures after tool calls are never replayed automatically.
- Keeps bounded conversation history and supports T3's delegation tools when T3 supplies its session MCP bridge.
- Runs turns one at a time. A second turn waits for the active headless Chromium turn.

## Files

| File | Purpose |
| --- | --- |
| `local_acp.py` | ACP server with project mapping, sandbox tools, retries and plan mode. |
| `agent.py` | Text-only ACP transport (no project tools). |
| `headless.py` | Headless Chromium transport for `gemini.google.com`. |
| `project.py` | Project path checks and sandbox bind mounts. |
| `delegation.py` | Session-scoped T3 MCP delegation calls. |
| `settings.py` | Private config and environment settings. |
| `neonloop` | Launcher for `local_acp.py`. |
| `neonloop-login` | Interactive sign-in for the dedicated profile. |

## Setup

1. Install Chromium and Playwright. Put Playwright under `<artifacts>/neonloop/headless/deps` or make it importable by the Python used to launch the adapter.
2. Create a private config, for example `~/.config/neonloop/config` (mode `600`):

   ```ini
   NEONLOOP_ACCOUNT=you@example.com
   NEONLOOP_ARTIFACTS=/path/to/runtime
   ```

   `NEONLOOP_ACCOUNT` must be the Google account signed into the dedicated profile. Account addresses are deliberately not stored in this repository. See `config.example` for the other settings.

3. Sign in once with `t3/neonloop-login` and close the window. Do not use your everyday browser profile.
4. In T3 Code, add a local `acpRegistry` provider whose command is the absolute path to `t3/neonloop`, for example:

   ```json
   {
     "agy-at-home": {
       "driver": "acpRegistry",
       "displayName": "NeonLoop",
       "enabled": true,
       "config": { "source": "local", "commandPath": "/path/to/neonloop/t3/neonloop", "commandArgs": [] }
     }
   }
   ```

   Restart T3 Code after changing provider settings.

## Limits

- Prompts, file contents and tool output are sent to the signed-in Gemini web account.
- Gemini's web UI changes and occasional service errors can affect reliability; latency varies.
- The adapter does not inherit your login shell, tokens or development environments and has no network access inside the tool sandbox.
- `agent.py` is text-only. `local_acp.py` is the full project adapter.
