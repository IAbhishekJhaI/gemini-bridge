# gemini-bridge

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Put Google's Gemini on Claude Code's team as a coding and UI QA teammate, with the safety on.**

You're building something with Claude Code. gemini-bridge lets Claude delegate real tasks to **Gemini** running inside Google's **Antigravity CLI (`agy acp`)** — like *"add a dark-mode toggle to the header"*, *"fix this failing test"*, *"build this settings page"*, or *"click through the signup flow and screenshot anything broken"*.

Gemini works in a **separate copy of your project** (a git worktree on its own branch), every single action it tries is checked against a strict policy first, Claude reviews the diff and screenshots, and nothing lands in your real files until it's approved.

> Not affiliated with Google or Anthropic.

---

## Why you'd want this

- **Two AIs working, one checking the other.** Gemini builds or tests in its own workspace, and Claude reviews Gemini's diff and screenshots before anything is applied. You get a second worker from a different vendor *and* a built-in reviewer.
- **Real browser testing.** Gemini can open your running app in a private headless Chrome, click around, and bring back screenshots of what it saw. Useful for UI work, where "it compiles" doesn't mean "it looks right".
- **Your project stays clean.** Gemini works on its own `gemini/<id>` branch in its own worktree folder. Don't like the result? Close the session and it's gone.
- **Safe by default.** Every file read/write, shell command, and browser action passes a fail-closed `PreToolUse` policy hook first. If any tool step slips past without being checked, the session is stopped and marked failed.
- **Everything is logged.** Starts, follow-ups, applies, closes, and blocked actions go into a local hash-chained audit log.

---

## How it works (the 30-second version)

```text
You / Claude Code ──► gemini-bridge (MCP / CLI) ──► detached worker ──► Antigravity CLI (`agy acp`)
                                                          │
                                                          ├─ git worktree on branch `gemini/<id>`
                                                          ├─ PreToolUse policy hook on every tool step
                                                          ├─ private headless Chrome (localhost only)
                                                          └─ optional dev server (`serve`)

You review the report, `agent_diff`, and screenshots (`agent_artifacts`), then `agent_apply` or `agent_close`.
```

It talks to Gemini through Google's **Antigravity CLI** (`agy acp`), using your existing Antigravity account and plan.

---

## What you need

- **Python 3.10 or newer** and **git**
- **[Antigravity CLI (`agy`)](https://antigravity.google)** installed and **signed in once** (run `agy` in a terminal and finish the login)
- **Claude Code** (or any other app that supports MCP servers), if you want Claude to use it
- Your project has to be a **git repo** (with at least one commit)
- **Google Chrome or Chromium** installed for the browser QA features (or set `agent.browser_executable`)
- Sessions use your Antigravity plan's quota.

> **Alpha status:** Tested live on Windows 11 (`agy` 1.5.20). The automated offline test suite runs on Windows, macOS, and Linux, but live `agy acp` calls haven't been verified on macOS/Linux yet. `gemini-bridge doctor --live` checks whether it works on your machine.

---

## Setup

### Easiest way: let Claude Code set it up

1. **Sign in to `agy` yourself first.** Open a terminal, run `agy`, and finish the login. Claude can't do this part because it's an interactive login.
2. **Read [SECURITY.md](SECURITY.md)** so you know what delegated sessions can and cannot do.
3. **Paste this into Claude Code:**

```text
Set up gemini-bridge (https://github.com/IAbhishekJhaI/gemini-bridge) for me:
1. Check that Python 3.10+, git, Chrome/Chromium and the Antigravity CLI (agy) are available.
   If agy is missing or not signed in, stop and tell me — I'll sign in myself.
2. Clone the repo and install it with `pipx install .`. If pipx isn't installed,
   don't install it into my global or user Python (it can upgrade packages other
   tools depend on): put pipx in its own venv, or install gemini-bridge into a
   dedicated venv and put its script on my PATH.
3. Run `gemini-bridge doctor --live` and show me the result. Stop if any check fails.
4. Register it: `claude mcp add --scope user gemini-bridge -- gemini-bridge mcp`
5. Set MCP_TOOL_TIMEOUT=300000 persistently for my OS and shell.
When done, tell me to restart Claude Code.
```

4. **Restart Claude Code completely** (quit and reopen) so it picks up the new tools and settings.
5. Try it out: *"Have Gemini add a loading spinner to the submit button, then show me its diff"* or *"Start the dev server and have Gemini test the signup flow and share screenshots"*.

### Manual way

#### Step 1: Install it

```sh
git clone https://github.com/IAbhishekJhaI/gemini-bridge.git
cd gemini-bridge
pipx install .
```

`pipx` puts the tool in its own isolated environment so it can't clash with your other Python packages. Don't have pipx? Install it the way [pipx's docs](https://pipx.pypa.io/stable/installation/) suggest for your system (e.g. `scoop install pipx` on Windows, `brew install pipx` on macOS, `sudo apt install pipx` on Ubuntu). Avoid `pip install --user pipx` into the Python your other projects use.

#### Step 2: Check it works

```sh
gemini-bridge doctor --live
```

This checks `git`, `agy`, your configured model, and Chrome/Chromium, then runs a short scratch-repo ACP session (using a small amount of quota) to confirm sign-in and verify that an in-worktree write succeeds while an outside write (`../escape.txt`) is blocked by the `PreToolUse` hook.

#### Step 3: Connect it to Claude Code

```sh
claude mcp add --scope user gemini-bridge -- gemini-bridge mcp
```

#### Step 4: Give `agent_wait` enough time

`agent_wait` waits up to `wait_cap_s` (default 120 s) per poll. Make sure Claude Code's MCP tool timeout is higher than that:

- **Windows (PowerShell):** `setx MCP_TOOL_TIMEOUT 300000`
- **macOS / Linux:** add `export MCP_TOOL_TIMEOUT=300000` to your `~/.zshrc` or `~/.bashrc`

#### Step 5: Restart Claude Code and check

```sh
claude mcp get gemini-bridge
```

It should say `Connected`. Claude Code starts the bridge inside whatever project folder you open, so Gemini only works on that repository.

<details>
<summary><strong>Using a different MCP app (JSON config)</strong></summary>

```json
{
  "mcpServers": {
    "gemini-bridge": {
      "command": "gemini-bridge",
      "args": ["mcp"],
      "env": {
        "GEMINI_BRIDGE_WORKSPACE": "/path/to/project"
      }
    }
  }
}
```

</details>

---

## Using gemini-bridge

> 💡 **Commit (or stash) your work before starting a session.** Gemini's worktree starts from your last **commit** (or `--base`), so uncommitted changes aren't in it.

### How a session goes

```text
1. agent_start   Claude gives Gemini a task. A separate worktree is made on branch gemini/<id>, and Gemini starts working in the background.
2. agent_wait    Claude checks in (repeat with since=next_since until idle): messages, steps taken, blocked actions.
3. Review        Claude reads Gemini's report, agent_diff (the code changes), and agent_artifacts (screenshots).
4. Not right?    agent_send: Claude sends feedback, Gemini takes another turn → back to step 2.
5. Looks good?   agent_apply: the changes are copied into your working tree (not committed).
6. Done          agent_close: the worktree and branch are removed (or kept with keep_branch=true).
```

You don't need to memorize commands — just talk to Claude Code normally:

| You say something like… | What happens |
|---|---|
| *"Have Gemini add a dark-mode toggle to the header, then review its diff"* | `agent_start` (`ui-build`), `agent_wait`, `agent_diff`, review, `agent_apply` |
| *"Have Gemini test the login page in the browser and share screenshots"* | `agent_start` (`ui-test`) with your dev server URL; returns findings + screenshots |
| *"Tell Gemini to use our Button component instead"* | `agent_send` with that feedback |
| *"Show me what Gemini changed"* | `agent_diff` |
| *"Apply Gemini's changes"* | `agent_apply` |
| *"Stop Gemini"* | `agent_cancel` (keeps the worktree so you can still inspect it) |

### MCP tools

| Tool | What it does |
|---|---|
| `agent_start(task, profile?, base?, files?, url?, serve?, model?)` | Creates the worktree on `gemini/<id>` and starts Gemini in the background. Returns immediately. `serve` starts your dev server; `url` is the local page to test. |
| `agent_wait(session_id, since?, timeout_s?)` | Waits (up to `wait_cap_s`, default 120 s) and returns new events: messages, tool steps, blocked actions, plan, final report. Repeat with `since=next_since` until `idle`. |
| `agent_status(session_id)` | Current state, report, number of changed files, and number of blocked actions. |
| `agent_send(session_id, message)` | Send feedback or a follow-up instruction (restarts and resumes the worker if it went idle). |
| `agent_diff(session_id, full?)` | Show what Gemini changed against its base commit. |
| `agent_artifacts(session_id)` | List screenshots and output files as local paths Claude can inspect. |
| `agent_apply(session_id, three_way?)` | Apply Gemini's changes to your working tree (doesn't commit). |
| `agent_cancel(session_id)` | Stop the current turn while keeping the worktree around to inspect. |
| `agent_close(session_id, keep_branch?)` | End the session and remove the worktree (optionally commit onto `gemini/<id>` first). |
| `agent_list(all_workspaces?)` | List sessions and their states. |
| `list_profiles()` | List all available agent profiles. |

### From your terminal

```sh
gemini-bridge agent start -p ui-build "Add a dark-mode toggle to the header" \
  --serve "npm run dev" --url http://localhost:5173/
gemini-bridge agent wait <session_id> --follow
gemini-bridge agent diff <session_id>
gemini-bridge agent send <session_id> "Use the existing Button component instead of a raw <button>"
gemini-bridge agent apply <session_id>
gemini-bridge agent close <session_id>
```

Other CLI utilities: `gemini-bridge profiles`, `gemini-bridge log` (verifies the hash chain), `gemini-bridge config`, `gemini-bridge doctor [--live]`.

### Agent profiles

| Profile | Good for | Final report has |
|---|---|---|
| `ui-build` *(default)* | Building UI in the worktree, running project checks, optionally checking in the browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | Clicking through the app in a browser and taking screenshots. Can only write under `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | General coding tasks | same as `ui-build` |

---

## How it keeps you safe

- **Isolated git worktree:** Gemini works in its own copy on branch `gemini/<id>`, never in your working tree or index.
- **Policy hook on every step:** Every read, write, command, and browser action passes a fail-closed `PreToolUse` hook before executing. If the hook errors, the step is denied.
- **Files:** Only inside the worktree, never `.git` or anything in `deny_paths` (`.env*`, keys, credentials). `ui-test` may only write under `.gemini-bridge-artifacts/`.
- **Commands:** Only allowlisted build/test/read-only git commands, one plain command at a time (no shell operators like `&&` or `|`, no `git push`, no package installs). Commands can't name `deny_paths` files, and `ui-test` gets read-only commands only. Your `serve` command is checked against its own list.
- **Browser:** Dedicated headless Chrome with a fresh profile (none of your logins or cookies) restricted to `allow_hosts` (`localhost` by default).
- **Backstop (`strict: true`):** If any tool step completes without passing the hook, the session is cancelled and marked `failed`.
- **Nothing lands automatically:** Changes only touch your working tree when you run `agent_apply`, and nothing is committed.

> ⚠️ **The honest catch:** Gemini can run allowlisted build/test commands (`npm run ...`, `pytest`), and it can edit the files those commands execute (like `package.json` scripts or test files). Only use gemini-bridge on repositories you trust, and always review `agent_diff` before applying. Full details in [SECURITY.md](SECURITY.md).

---

## Terms of service & privacy

- **Antigravity (`agy`):** gemini-bridge runs the unmodified official `agy acp` binary using Antigravity's supported Agent Client Protocol and `PreToolUse` hook mechanisms. It never extracts, reads, or forwards OAuth tokens.
- **Claude Code:** gemini-bridge is a standard local MCP server and does not touch Claude credentials or runtime internals.
- **Data:** Code and prompts sent to Gemini leave your machine under your Google Antigravity account's terms (which, on consumer plans, may allow Google to use inputs for product improvement). Do not send proprietary code unless your plan and employer policies allow it.

---

## Settings

Defaults work out of the box. Your user settings file is here (`gemini-bridge config` prints the exact path):
- **Windows:** `%APPDATA%\gemini-bridge\config.json`
- **macOS / Linux:** `~/.config/gemini-bridge/config.json`
- **Or anywhere:** point `$GEMINI_BRIDGE_CONFIG` at it

Example (every key is optional):

```json
{
  "deny_paths": [".git", ".env*", "*.pem", "*.key", "id_rsa*"],
  "agent": {
    "model": "gemini-4-neon-high",
    "effort": "high",
    "max_sessions": 2,
    "allow_hosts": ["localhost", "127.0.0.1", "[::1]"]
  }
}
```

<details>
<summary><strong>All settings explained</strong></summary>

Top-level keys:

| Key | Default | What it does |
|---|---|---|
| `deny_paths` | `.git`, `.env*`, keys, certs, credentials | File patterns blocked from context, reads, writes, diffs, and apply. Setting this key in user config replaces the default list. |
| `max_context_bytes` | `400000` | Max size of files passed to `agent_start(files=...)`. |
| `max_prompt_bytes` | `500000` | Max size of the rendered task prompt. |
| `state_dir` | `%LOCALAPPDATA%\gemini-bridge` / `~/.local/state/gemini-bridge` | Where sessions, worktrees, and `log.jsonl` live (or `$GEMINI_BRIDGE_STATE_DIR`). |

Keys under `"agent"`:

| Key | Default | What it does |
|---|---|---|
| `enabled` | `true` | Set `false` in user config to disable all `agent_*` tools. |
| `command` | `["agy"]` | Command used to launch Antigravity CLI. |
| `default_profile` | `"ui-build"` | Default profile when `profile` is omitted in `agent_start`. |
| `model`, `effort` | `gemini-4-neon-high`, `high` | Which Gemini model and thinking effort to request. |
| `max_sessions` | `2` | Max concurrent active sessions. |
| `turn_timeout_s`, `session_timeout_s`, `idle_timeout_s` | `900`, `3600`, `900` | Timeouts in seconds. Idle workers exit and resume on `agent_send`. |
| `wait_cap_s` | `120` | Max seconds a single `agent_wait` call waits (keep below `MCP_TOOL_TIMEOUT`). |
| `allow_commands`, `deny_commands` | build/test/git-read; push/installs | Argv patterns (`*` at end = wildcard). `deny_commands` wins. Setting either replaces its default list. `ui-test` (any `write_scope: "artifacts"` profile) only gets the read-only ones. |
| `allow_serve_commands` | common dev servers (`npm run *`, `npm start`, `pnpm dev`, `npx vite`, `uvicorn *`, ...) | What `serve` may run. Gemini itself can't run these unless they are also in `allow_commands`. Setting it replaces the default list. |
| `allow_hosts` | `["localhost", "127.0.0.1", "[::1]"]` | Hosts the browser and fetches may reach. |
| `link_dirs` | `["node_modules"]` | Directories linked from your workspace into each worktree so builds work without reinstalling. |
| `browser`, `browser_headless`, `browser_executable` | `true`, `true`, `null` (auto) | Browser toggle, headless mode, custom Chrome/Chromium path. |
| `allow_web_search`, `allow_subagents` | `false` | Loosen policy intentionally. |
| `strict` | `true` | Cancel and fail the session if any tool step skipped the hook. |
| `sandbox_flag` | `true` | Pass `--sandbox` to `agy acp`. |
| `env_passthrough`, `copy_from_home` | `[]`, `[]` | Extra env vars or auth files copied into the throwaway profile if needed on macOS/Linux. |
| `mcp_servers` | `[]` | Extra ACP `mcpServers` entries passed into each session. |

Sessions and worktrees live in `<state_dir>/agent/sessions/<id>/` and `<state_dir>/agent/worktrees/<id>/`.

</details>

<details>
<summary><strong>Project settings and custom profiles</strong></summary>

**Project settings (`<project>/.gemini-bridge.json`)** can only append to `deny_paths`. Every other key (including `agent` and `state_dir`) is ignored with a warning, so a repo you download can't weaken policy or swap in a different command.

**Custom agent profiles:** create `<config-dir>/profiles/<name>/` with:
- `profile.json`: `{"kind": "agent", "description": "...", "schema": "schema.json" | null, "write_scope": "worktree" | "artifacts", "browser": true | false, "browser_first": true | false}`
- `prompt.md`: prompt template. Must include `{task}` and wrap untrusted sections with `{nonce}`. Placeholders: `{task}` `{files}` `{omitted}` `{url}` `{base}` `{artifacts_dir}` `{report_schema}` `{nonce}`.
- `schema.json` *(optional)*: JSON Schema with top-level `"type": "object"` for the final report.

**Precedence:** user profiles override built-in profiles. Repo profiles in `<repo>/.gemini-bridge/profiles/` can only **add** new names, never replace built-in or user profiles.

</details>

---

## Troubleshooting

- **Claude doesn't see the tools:** Fully restart Claude Code, then run `claude mcp get gemini-bridge` (should say `Connected`).
- **Claude says `agent_wait` timed out:** Raise `MCP_TOOL_TIMEOUT` above `wait_cap_s` (e.g. `300000` ms) and restart Claude Code.
- **"agent sessions need a git repository":** Initialize git (`git init`) and make at least one commit.
- **Gemini doesn't see my latest changes:** Worktrees start from a commit (`HEAD` by default). Commit or stash first.
- **A command Gemini needed was blocked:** Check the `denied` events from `agent_wait` / `agent_status`. If you trust the command, copy `agent.allow_commands` from `gemini-bridge config` into your user config and add it.
- **"serve command refused":** Add your dev-server command to `agent.allow_serve_commands` (copy the default list from `gemini-bridge config` first).
- **"another program already answers at ...":** Stop the server already using that port, or use another port. Otherwise Gemini would test that app instead of its own changes.
- **Chrome not found:** Install Chrome/Chromium or set `agent.browser_executable` in your user config. `ui-test` sessions fail right away without it.
- **Missing dependencies in the worktree:** Install dependencies in your main project first; directories listed in `agent.link_dirs` (default `node_modules`) are linked into each worktree.

---

## More docs

- **[SECURITY.md](SECURITY.md)**: exact guarantees and non-guarantees.
- **[docs/architecture.md](docs/architecture.md)**: component architecture and data flow.
- **[docs/agy-notes.md](docs/agy-notes.md)**: notes on `agy acp`, hooks, sandbox, and browser behavior.

---

## For contributors

```sh
python -m venv .venv
.venv/bin/pip install -e .                  # Windows: .venv\Scripts\pip install -e .
python -m unittest discover -s tests -v     # offline tests (uses tests/fake_acp.py, no Gemini calls)
python tests/live_check.py                  # live MCP end-to-end check against real agy
python scripts/probe_acp.py --hook --chrome # re-probe agy ACP, hooks, and browser
```

## License

[MIT](LICENSE)
