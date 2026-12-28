# gemini-bridge

[![CI](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![MCP + ACP](https://img.shields.io/badge/protocol-MCP%20%E2%86%92%20ACP-6366f1.svg)](docs/architecture.md)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

**Delegate coding and browser QA tasks from Claude Code to Google's Gemini (`agy acp`) — inside isolated git worktrees, gated by a fail-closed policy hook on every step.**

Claude Code stays in charge of your repo while Gemini works in a separate copy (`gemini/<id>` branch) with real tools and a private headless Chrome. Every file access, shell command, and browser navigation is checked before it runs. Claude inspects the diff and screenshots, and nothing touches your working tree until you apply it.

> Not affiliated with Google or Anthropic.

---

## Quickstart

Sign in to Google's [Antigravity CLI (`agy`)](https://antigravity.google) once (`agy` in a terminal), then:

```sh
git clone https://github.com/IAbhishekJhaI/gemini-bridge.git
cd gemini-bridge
pipx install .
gemini-bridge doctor --live
claude mcp add --scope user gemini-bridge -- gemini-bridge mcp
```

Raise Claude Code's MCP timeout so `agent_wait` polls don't time out (`setx MCP_TOOL_TIMEOUT 300000` on Windows, or `export MCP_TOOL_TIMEOUT=300000` in `~/.zshrc` / `~/.bashrc`), restart Claude Code, and ask:

> *"Have Gemini build a dark-mode toggle in the header, verify it in the browser, and show me the diff and screenshots."*

<details>
<summary><strong>Or let Claude Code set it up for you (copy-paste prompt)</strong></summary>

1. Sign in to `agy` yourself first (open a terminal, run `agy`, and finish the interactive login).
2. Read [SECURITY.md](SECURITY.md) so you know what delegated sessions can and cannot do.
3. Paste this into Claude Code:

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

4. Restart Claude Code completely and confirm with `claude mcp get gemini-bridge` (`Connected`).

</details>

<details>
<summary><strong>Using another MCP client (JSON config)</strong></summary>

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

## Why gemini-bridge?

- **Cross-vendor coding + review loop** — Delegate frontend work, tests, refactors, or bug fixes to Gemini while Claude reviews the resulting diff and screenshots before anything lands.
- **Built-in browser QA with screenshots** — Spin up your dev server (`serve`) and let Gemini click through your running app in a dedicated headless Chrome (`ui-test` / `ui-build`), returning structured findings and screenshots Claude can inspect directly.
- **Worktree isolation by default** — Every session runs in its own git worktree (`gemini/<id>`), with `node_modules` linked from your checkout. Your working tree and git index stay untouched until `agent_apply`, and nothing is auto-committed.
- **Fail-closed policy on every tool step** — A `PreToolUse` hook (`matcher: *`) gates every file read, write, command, and browser action — plus a `strict` backstop that kills the session if any completed step skipped the hook.
- **Official `agy acp` transport, minimal footprint** — Runs unmodified `agy acp` in detached resumable workers (`session/load`), using only Python 3.10+ (`mcp` and `jsonschema`), with a hash-chained local audit log (`gemini-bridge log`).

---

## How it works

```text
You / Claude Code ──MCP──► gemini-bridge ──► detached worker ──► Antigravity CLI (`agy acp`)
                                                   │
                                                   ├─ git worktree (branch `gemini/<id>`)
                                                   ├─ PreToolUse policy hook on every step
                                                   ├─ loopback-only headless Chrome (fresh profile)
                                                   └─ optional dev server (`serve`)
```

### Session lifecycle

```text
1. agent_start     Create worktree on gemini/<id> and launch detached worker (returns immediately)
2. agent_wait      Poll progress until state is "idle" (messages, tool calls, denials, plan, report)
3. Review          Inspect the structured report, `agent_diff`, and screenshots via `agent_artifacts`
4. agent_send      Send feedback for another turn (restarts & resumes the worker if it went idle)
5. agent_apply     Apply a checked patch to your working tree (no commit; refuses denied paths/symlinks)
6. agent_close     Remove the worktree and branch (or commit onto `gemini/<id>` with `keep_branch=true`)
```

> [!TIP]
> **Commit or stash your work before starting a session.** Worktrees start from a git commit (`HEAD` by default), so uncommitted changes are not visible to Gemini.

---

## Usage

### From Claude Code

Just ask in plain English — Claude orchestrates the tool loop for you:

| You say | What happens |
|---|---|
| *"Have Gemini add a dark-mode toggle to the header, then review its diff"* | `agent_start` (`ui-build`) → `agent_wait` → `agent_diff` → review → `agent_apply` |
| *"Start the dev server and have Gemini test the signup flow with screenshots"* | `agent_start` (`ui-test`, `serve`, `url`) → `agent_wait` → `agent_artifacts` |
| *"Tell Gemini to use our existing Button component instead"* | `agent_send` → `agent_wait` |
| *"Show me what Gemini changed"* / *"Apply its changes"* | `agent_diff` / `agent_apply` |
| *"Stop Gemini"* / *"Clean up that session"* | `agent_cancel` (keeps worktree) / `agent_close` (removes worktree) |

### From the terminal

```sh
gemini-bridge agent start -p ui-build "Add a dark-mode toggle to the header" \
  --serve "npm run dev" --url http://localhost:5173/
gemini-bridge agent wait <session_id> --follow
gemini-bridge agent diff <session_id>
gemini-bridge agent send <session_id> "Use the existing Button component instead of a raw <button>"
gemini-bridge agent apply <session_id>
gemini-bridge agent close <session_id>
```

Utility commands: `gemini-bridge doctor [--live]`, `gemini-bridge profiles`, `gemini-bridge config`, `gemini-bridge log`.

---

## Profiles & MCP tools

### Built-in profiles

| Profile | Best for | Write scope | Structured report fields |
|---|---|---|---|
| `ui-build` *(default)* | Implementing UI, running project checks, optional browser verification | Worktree | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | Browser QA with screenshots (read-only commands, no source edits) | `.gemini-bridge-artifacts/` only | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | General coding tasks, refactors, tests | Worktree | Same as `ui-build` |

### MCP tools

| Tool | Description |
|---|---|
| `agent_start(task, profile?, base?, files?, url?, serve?, model?)` | Create a worktree on `gemini/<id>` and start Gemini in the background. |
| `agent_wait(session_id, since?, timeout_s?)` | Wait up to `wait_cap_s` (default 120 s) for progress or turn completion; pass `since=next_since` to continue. |
| `agent_status(session_id)` | Current state, report, changed file count, and denied action count. |
| `agent_send(session_id, message)` | Queue a follow-up turn (resumes the worker via `session/load` if idle-stopped). |
| `agent_diff(session_id, full?)` | File list, stat, and unified diff against the session's base commit. |
| `agent_artifacts(session_id)` | List harvested screenshots and artifacts as local file paths. |
| `agent_apply(session_id, three_way?)` | Apply the session patch to your working tree without committing. |
| `agent_cancel(session_id)` | Cancel the active turn while keeping the worktree for inspection. |
| `agent_close(session_id, keep_branch?)` | Stop the worker and remove the worktree (optionally commit onto `gemini/<id>`). |
| `agent_list(all_workspaces?)` | List sessions and states for this workspace (or all workspaces). |
| `list_profiles()` | List built-in, user, and project agent profiles. |

---

## Requirements

- **Python 3.10+** and **git** (your project must be a git repo with at least one commit)
- **[Antigravity CLI (`agy`)](https://antigravity.google)** installed and signed in once (sessions use your Antigravity quota)
- **Claude Code** (or any MCP-compatible client) for MCP usage
- **Google Chrome or Chromium** for browser QA features (or configure `agent.browser_executable`)

> [!NOTE]
> **Alpha status:** Live `agy acp` sessions have been tested on Windows 11 (`agy` 1.5.20–1.5.22). The offline test suite runs in CI on Windows, macOS, and Linux, while live `agy` sign-in under a throwaway `HOME` is still unverified on macOS/Linux. Run `gemini-bridge doctor --live` to verify your setup.

---

## Security & Trust Model

Every session runs inside layered guardrails:

- **Isolated worktree & throwaway profile** — Separate `gemini/<id>` worktree, temporary `HOME` (zero user MCP servers, cookies, or memory loaded), and a minimal OS environment allowlist (no ambient API keys or tokens).
- **Fail-closed `PreToolUse` hook + `strict` backstop** — Every file read/write, shell command, and browser step is checked before execution. Any hook error denies the step; any completed tool step missed by the hook cancels and fails the session.
- **Hardened command & path policy** — One plain command at a time (no shell operators, blocks, or `%VAR%` expansion); no reading `.git` or `deny_paths` (`.env*`, keys, credentials); `ui-test` is limited to read-only commands; `serve` has its own `allow_serve_commands` list; `agent_apply` rejects patches touching `deny_paths` or introducing symlinks/submodules.
- **Sandboxed browser** — Fresh headless Chrome profile with a dead proxy (`127.0.0.1:9`) and host-resolver rules limiting network access strictly to `allow_hosts` (`localhost`, `127.0.0.1`, `[::1]` by default).
- **Untrusted repos cannot weaken policy** — Project `.gemini-bridge.json` files can only append to `deny_paths`; project profiles can only add new names, never shadow built-in or user profiles.
- **Tamper-evident audit log** — Session lifecycle events are hash-chained in `log.jsonl` and verifiable with `gemini-bridge log`.

> [!WARNING]
> **The honest catch:** Gemini can run allowlisted build/test commands (`npm run ...`, `pytest`) and can edit files those commands execute (such as `package.json` scripts or test files). Only use `gemini-bridge` on repositories you trust, and always review `agent_diff` before calling `agent_apply`. See [SECURITY.md](SECURITY.md) for the full threat model.

---

## Terms of Service & Privacy

- **Antigravity (`agy`):** Invokes the unmodified official `agy acp` binary via Antigravity's supported Agent Client Protocol and `PreToolUse` hook mechanisms. It never extracts, reads, or forwards OAuth tokens.
- **Claude Code:** Standard local MCP server; does not touch Claude credentials or runtime internals.
- **Data:** Prompts, attached files, and worktree code accessed during a session are sent to Google under your Antigravity account's terms. Avoid sending proprietary code unless your plan and organization policies permit it.

---

## Configuration

Defaults work out of the box. Run `gemini-bridge config` to inspect the active config and user config path (`%APPDATA%\gemini-bridge\config.json` on Windows, `~/.config/gemini-bridge/config.json` on macOS/Linux, or `$GEMINI_BRIDGE_CONFIG`).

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
<summary><strong>All configuration keys</strong></summary>

**Top-level keys:**

| Key | Default | Description |
|---|---|---|
| `deny_paths` | `.git`, `.env*`, keys, certs, credentials | Patterns blocked from reads, writes, context, diffs, and apply. Replaces default list in user config. |
| `max_context_bytes` | `400000` | Max total bytes of files passed to `agent_start(files=...)`. |
| `max_prompt_bytes` | `500000` | Max rendered task prompt size. |
| `state_dir` | `%LOCALAPPDATA%\gemini-bridge` / `~/.local/state/gemini-bridge` | Storage root for sessions, worktrees, and `log.jsonl` (or `$GEMINI_BRIDGE_STATE_DIR`). |

**Keys under `"agent"`:**

| Key | Default | Description |
|---|---|---|
| `enabled` | `true` | Set `false` in user config to disable all `agent_*` tools. |
| `command` | `["agy"]` | Command used to launch the Antigravity CLI. |
| `default_profile` | `"ui-build"` | Default profile when `profile` is omitted in `agent_start`. |
| `model`, `effort` | `gemini-4-neon-high`, `high` | Gemini model ID and thinking effort (`thought_level`). |
| `max_sessions` | `2` | Maximum concurrent active sessions. |
| `turn_timeout_s`, `session_timeout_s`, `idle_timeout_s` | `900`, `3600`, `900` | Timeouts in seconds. Idle workers stop cleanly and resume on `agent_send`. |
| `wait_cap_s` | `120` | Max seconds per `agent_wait` poll (keep below `MCP_TOOL_TIMEOUT`). |
| `allow_commands`, `deny_commands` | build/test/git-read; push/installs | Argv patterns (`*` trailing wildcard). `deny_commands` wins; `artifacts`-scoped profiles only get read-only commands. |
| `allow_serve_commands` | `npm run *`, `pnpm dev`, `npx vite`, `uvicorn *`, … | Separate allowlist for `serve` (not granted to Gemini itself unless also in `allow_commands`). |
| `allow_hosts` | `["localhost", "127.0.0.1", "[::1]"]` | Hosts permitted for browser navigation and URL fetches. |
| `link_dirs` | `["node_modules"]` | Directories linked from your workspace into each worktree. |
| `browser`, `browser_headless`, `browser_executable` | `true`, `true`, `null` | Toggle browser QA, headless window, or explicit Chrome/Chromium path. |
| `allow_web_search`, `allow_subagents` | `false` | Opt-in policy relaxations. |
| `strict` | `true` | Fail the session if any completed tool step skipped the hook. |
| `sandbox_flag` | `true` | Pass `--sandbox` to `agy acp`. |
| `env_passthrough`, `copy_from_home` | `[]`, `[]` | Extra env vars or auth files copied into the throwaway profile (refuses `settings.json` / `mcp_config.json`). |
| `mcp_servers` | `[]` | Extra ACP `mcpServers` entries passed into each session. |

</details>

<details>
<summary><strong>Project settings & custom profiles</strong></summary>

- **Project config (`<repo>/.gemini-bridge.json`)** can only append to `deny_paths`. All other keys (`agent`, `state_dir`, etc.) are ignored with a warning.
- **Custom profiles:** place a folder under `<config-dir>/profiles/<name>/` (or `<repo>/.gemini-bridge/profiles/<name>/` to add project-specific names without overriding built-in/user ones) containing:
  - `profile.json`: `{"kind": "agent", "description": "...", "schema": "schema.json" | null, "write_scope": "worktree" | "artifacts", "browser": true | false, "browser_first": true | false}`
  - `prompt.md`: must include `{task}` and `{nonce}` around untrusted sections. Available placeholders: `{task}`, `{files}`, `{omitted}`, `{url}`, `{base}`, `{artifacts_dir}`, `{report_schema}`, `{nonce}`.
  - `schema.json` *(optional)*: JSON Schema (`"type": "object"`) validated against the final ` ```json ` report block.

</details>

<details>
<summary><strong>Troubleshooting</strong></summary>

- **Tools don't show up in Claude Code:** Fully restart Claude Code and verify `claude mcp get gemini-bridge` reports `Connected`.
- **`agent_wait` times out in Claude Code:** Set `MCP_TOOL_TIMEOUT` above `wait_cap_s` (e.g. `300000` ms) and restart Claude Code.
- **"agent sessions need a git repository":** Run `git init` and make at least one commit.
- **Gemini doesn't see uncommitted edits:** Worktrees start from a commit (`HEAD` by default); commit or stash first.
- **Command blocked by policy:** Inspect `denied` events in `agent_wait`/`agent_status`; if trusted, copy `agent.allow_commands` from `gemini-bridge config` into your user config and append it.
- **"serve command refused":** Add your dev server command to `agent.allow_serve_commands` in your user config.
- **"another program already answers at …":** Stop whatever is already listening on that port, or pick another port so Gemini tests its own worktree changes.
- **Chrome not found:** Install Chrome/Chromium or set `agent.browser_executable`. `ui-test` fails fast without a browser.
- **Missing `node_modules` in the worktree:** Install dependencies in your main checkout first so `link_dirs` can link them.

</details>

---

## Documentation & Contributing

- [SECURITY.md](SECURITY.md) — full threat model, guarantees, and non-guarantees
- [docs/architecture.md](docs/architecture.md) — component architecture, worker lifecycle, and data flow
- [docs/agy-notes.md](docs/agy-notes.md) — observed `agy acp`, hook, sandbox, and browser behavior

```sh
python -m venv .venv
.venv/bin/pip install -e .                  # Windows: .venv\Scripts\pip install -e .
python -m unittest discover -s tests -v     # offline test suite (uses tests/fake_acp.py)
python tests/live_check.py                  # live MCP end-to-end check against real agy
python scripts/probe_acp.py --hook --chrome # re-probe agy ACP, hooks, and browser
```

## License

[MIT](LICENSE)
