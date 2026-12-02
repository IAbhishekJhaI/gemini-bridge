# gemini-bridge

[![CI](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Status: Alpha](https://img.shields.io/badge/status-alpha-orange.svg)](#requirements)

Get a read-only second opinion from **Google Gemini** inside **Claude Code** (or any MCP client, or your shell) — plus optional worktree-isolated **Antigravity** agent sessions for delegated UI builds and browser QA.

`gemini-bridge` wraps the [Antigravity CLI](https://antigravity.google) (`agy`) behind an MCP server and CLI. By default it runs Gemini completely locked down: you choose the exact question, files, or git diff to send, and Gemini returns a JSON Schema–validated answer with zero tool access. Every call runs in a fresh, throwaway profile and is recorded in a hash-chained audit log.

> Not affiliated with Google or Anthropic.

---

## Two Modes

| | **Advisor mode** *(default, always on)* | **Agent mode** *(opt-in)* |
|---|---|---|
| **Use for** | Second opinions, design critiques, code & security reviews | Delegated UI work, browser QA with screenshots, isolated tasks |
| **Gemini's tools** | None — all tools denied; fails closed on any tool use | Real tools gated one-by-one by a `PreToolUse` policy hook |
| **Touches your repo?** | Never | Only in a separate `git worktree` until you run `agent_apply` |
| **Under the hood** | Stateless `agy -p` on a throwaway profile | Detached worker over `agy acp` + sandboxed local Chrome |

```text
Claude Code ──MCP stdio──► gemini-bridge mcp ──┐
your shell  ──CLI────────► gemini-bridge ask ──┤
                                               ▼
                 collect context (path policy, git)  →  one lock, one call at a time
                 →  agy -p on a fresh temp profile, all tools denied, prompt on stdin
                 →  JSON Schema check (one fresh retry)  →  thread + hash-chained log
```

---

## Why

- **Independent cross-vendor review.** Models from a single provider share blind spots. Asking Gemini for a second opinion surfaces different trade-offs, edge cases, and disagreements.
- **Locked down by default.** Raw `agy -p` can edit files, run commands, and read outside your workspace. `gemini-bridge` denies all of that via Antigravity permission rules, runs in a throwaway `HOME` with a minimal environment, and fails closed (`CONTAINMENT_VIOLATION`) if any tool still executes (see [SECURITY.md](SECURITY.md)).
- **Structured, reliable output.** Profiles enforce JSON Schema output (e.g., review verdicts and line-level findings) with one fresh retry on malformed responses — invalid output is never passed off as an answer.
- **Safe delegation when you want it.** Opt-in [Agent mode](#agent-mode-opt-in) lets Claude Code hand off UI implementation or live browser QA to Gemini inside an isolated git worktree, inspect diffs and screenshots, iterate with feedback, and apply changes only when satisfied.

---

## Requirements

- **Python 3.10+** and **git**
- **[Antigravity CLI (`agy`)](https://antigravity.google)** on your `PATH`, signed in once interactively
- Usage counts against your Antigravity plan's quota

> **Platform status (alpha):** Advisor mode is verified live on Windows 11 with `agy` 1.5.18–1.5.19 (agent mode on 1.5.20). CI runs the offline unit test suite on Linux, macOS, and Windows across Python 3.10 and 3.13, but the live `agy` path is not yet verified on macOS or Linux. Run `gemini-bridge doctor --live` to verify your machine.

---

## Quickstart

### 1. Install

```sh
git clone https://github.com/IAbhishekJhaI/gemini-bridge.git
cd gemini-bridge
pipx install .          # or: pip install .
```

### 2. Verify installation & lockdown

```sh
gemini-bridge doctor --live
```

`doctor --live` runs two short real calls:
1. A simple `pong` check on an isolated throwaway profile (verifying zero MCP tools load).
2. A lockdown probe asking Gemini to write a file and run a command — expected output: `write_file=ERROR, run_command=ERROR`.

### 3. Add to Claude Code

```sh
claude mcp add --scope user gemini-bridge -- gemini-bridge mcp
```

Claude Code starts the server in your project directory, which becomes the active workspace. Because deep Gemini calls can take 15 seconds to a few minutes, raise Claude Code's MCP tool timeout (in milliseconds) where you launch Claude Code:

```sh
MCP_TOOL_TIMEOUT=600000
```

Then ask Claude naturally:
- *"Get a second opinion from Gemini on this migration plan"*
- *"Have Gemini do a security review of my uncommitted changes"*

<details>
<summary><strong>Other MCP clients (JSON config)</strong></summary>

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

## Usage

### MCP Tools (Advisor Mode)

| Tool | Description |
|---|---|
| `ask_gemini(question, files?, thread_id?, profile?, ref?, advisor?)` | Ask Gemini anything with optional workspace files/directories (from disk or git `ref`). Returns a `thread_id` for multi-round follow-ups. |
| `review_changes(base="HEAD", head?, focus?, profile?, advisor?)` | Review uncommitted changes (staged, unstaged, untracked) or a commit range diffed from `merge-base(base, head)`. |
| `list_profiles()` | List all built-in, user, and project profiles. |
| `get_thread(thread_id)` | Read every round of a stored conversation thread. |

None of these tools writes to your project; the bridge writes only to its own state directory.

### Shell CLI

```sh
# Ask with file context and continue a thread
gemini-bridge ask "Is a single Postgres table with row locks enough to prevent double-spend?" -f docs/adr-007.md
gemini-bridge ask "What would you change first?" --thread t-20261128T101500Z-a1b2c3
gemini-bridge ask - -p chat < question.txt

# Review uncommitted changes or a branch range
gemini-bridge review
gemini-bridge review --base main --head feature/x -p security-review --focus "token handling"

# Inspect profiles, threads, audit log, effective config, or run diagnostics
gemini-bridge profiles
gemini-bridge threads
gemini-bridge log
gemini-bridge config
gemini-bridge doctor --live
```

Pass `--json` for full machine-readable output. Exit codes: `0` OK, `1` advisor-side failure, `2` refused request.

---

## Profiles

A profile combines a prompt template with an optional JSON Schema for the reply.

### Built-in Advisor Profiles

| Profile | Kind | Output Shape |
|---|---|---|
| `ask` *(default)* | `ask` | `answer`, `key_points`, `risks`, `open_questions` |
| `chat` | `ask` | Free Markdown (no schema) |
| `design-review` | `ask` | `recommendation`, `reasoning`, `alternatives` (`option`, `pros`, `cons`), `risks`, `open_questions` |
| `code-review` *(default for review)* | `review` | `verdict` (`approve` / `request_changes` / `comment`), `summary`, `findings` (`file`, `line`, `severity`, `category`, `issue`, `suggestion`), `notes`, `confidence_gaps` |
| `security-review` | `review` | Same schema as `code-review`, with a security-focused review prompt |

<details>
<summary><strong>Creating custom profiles</strong></summary>

Create `<config-dir>/profiles/<name>/` containing:
- `profile.json`: `{"kind": "ask" | "review", "description": "...", "schema": "schema.json" | null}`
- `prompt.md`: template using `{nonce}` in tags around untrusted sections. Must include `{question}` (for `ask`) or `{diff}` (for `review`).
- `schema.json` *(optional)*: JSON Schema with top-level `"type": "object"`. Stick to `type`, `properties`, `required`, `enum`, `items`, and `additionalProperties`.

**Available placeholders:**
- `ask`: `{question}` `{files}` `{omitted}` `{thread}` `{round}` `{max_rounds}` `{nonce}`
- `review`: `{diff}` `{files}` `{omitted}` `{focus}` `{base}` `{head}` `{nonce}`

Copy a built-in profile from `src/gemini_bridge/profiles/` as a starting point.

**Precedence:** User profiles can override built-in profiles. Repositories can ship extra profiles in `<repo>/.gemini-bridge/profiles/`, which can only **add** new names and never override built-in or user profiles.

</details>

---

## Agent Mode (Opt-in)

Agent mode lets Claude Code delegate real implementation or QA work to Gemini running in an Antigravity (`agy acp`) session inside an isolated git worktree.

It is **off by default** and can only be enabled in your **user config** (never by a project file):

```json
{
  "agent": {
    "enabled": true
  }
}
```

Restart the MCP server to register the `agent_*` tools.

### Workflow

```text
agent_start ──► agent_wait (repeat until idle) ──► review report, agent_diff, agent_artifacts
                                                        │
                        needs changes? ──► agent_send ──┘
                        looks good?    ──► agent_apply ──► agent_close
```

Try asking Claude:
- *"Have Gemini add a dark-mode toggle to the header, then review its diff"*
- *"Start the dev server and have Gemini QA the signup flow and share screenshots"*

### Agent MCP Tools

| Tool | Description |
|---|---|
| `agent_start(task, profile?, base?, files?, url?, serve?, model?)` | Creates a git worktree on `gemini/<id>` and launches a detached worker. Returns immediately. |
| `agent_wait(session_id, since?, timeout_s?)` | Waits (up to `wait_cap_s`, default `120s`) and returns new events (messages, tool steps, denied actions, plan, report). Poll with `next_since` until `idle`. |
| `agent_status(session_id)` | Returns state, report, changed-file count, and denied-action count. |
| `agent_send(session_id, message)` | Sends review feedback or follow-up instructions as a new turn (resumes worker if idle-exited). |
| `agent_diff(session_id, full?)` | Shows the session's changes against its base commit. |
| `agent_artifacts(session_id)` | Lists screenshots and output files as local paths Claude can inspect. |
| `agent_apply(session_id, three_way?)` | Applies the worktree patch to your working tree without committing. |
| `agent_cancel(session_id)` | Stops active work while keeping the worktree for inspection. |
| `agent_close(session_id, keep_branch?)` | Ends the session and removes the worktree (optionally committing changes onto `gemini/<id>` first). |
| `agent_list(all_workspaces?)` | Lists sessions and their current states. |

### Agent CLI

```sh
gemini-bridge agent start -p ui-build "Add a dark-mode toggle to the header" \
  --serve "npm run dev" --url http://localhost:5173/
gemini-bridge agent wait <session_id> --follow
gemini-bridge agent diff <session_id>
gemini-bridge agent send <session_id> "Use the existing Button component instead of a raw <button>"
gemini-bridge agent apply <session_id>
gemini-bridge agent close <session_id>
```

### Built-in Agent Profiles

| Profile | Purpose | Final Report Schema |
|---|---|---|
| `ui-build` *(default)* | Implements UI in the worktree, runs project checks, optionally inspects in browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | Browser QA with screenshots; writes restricted to `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | General coding or repo tasks | Same shape as `ui-build` |

### Agent Safety Summary

Every tool step runs through the bridge's `PreToolUse` hook (fail-closed) inside a throwaway `HOME`:
- File reads/writes confined to the worktree (never `.git` or `deny_paths`).
- Commands restricted to `allow_commands` (no shell operators, pushes, or package installs).
- Browser agent uses a bridge-launched headless Chrome with a fresh profile and loopback-only network.
- `strict: true` (default) cancels and fails the session if any tool step ran without passing the hook.

> **Important:** Read [SECURITY.md](SECURITY.md#agent-mode-opt-in-different-guarantees) before enabling agent mode. Allowed build/test commands execute code that Gemini can edit (such as `package.json` scripts), so only enable agent mode on repositories you trust and always review `agent_diff` before applying.

<details>
<summary><strong>Agent configuration reference (all keys under <code>"agent"</code>)</strong></summary>

| Key | Default | Description |
|---|---|---|
| `enabled` | `false` | Enables agent tools (user config only). |
| `model`, `effort` | `gemini-4-neon-high`, `high` | `agy` model ID and thinking effort. |
| `max_sessions` | `2` | Maximum concurrent active sessions. |
| `turn_timeout_s`, `session_timeout_s`, `idle_timeout_s` | `900`, `3600`, `900` | Timeouts in seconds. Idle workers exit and resume on `agent_send`. |
| `wait_cap_s` | `120` | Max duration of a single `agent_wait` call (keep below `MCP_TOOL_TIMEOUT`). |
| `allow_commands`, `deny_commands` | build/test/git-read; push/installs | Token patterns (`*` trailing wildcard). `deny_commands` always wins. |
| `allow_hosts` | `["localhost", "127.0.0.1", "[::1]"]` | Allowed hosts for browser navigation and fetches. |
| `link_dirs` | `["node_modules"]` | Workspace directories linked into worktrees so builds work without reinstalling. |
| `browser`, `browser_headless`, `browser_executable` | `true`, `true`, `null` (auto) | Browser agent toggle, headless mode, and Chrome path override. |
| `allow_web_search`, `allow_subagents` | `false` | Explicitly loosen policy restrictions. |
| `strict` | `true` | Fail the session if any tool step bypassed the `PreToolUse` hook. |
| `mcp_servers` | `[]` | ACP MCP server entries passed into each session. |

Session artifacts and worktrees are stored under `<state_dir>/agent/sessions/<id>/` and `<state_dir>/agent/worktrees/<id>/`.

</details>

---

## Configuration

User config location:
- **Windows:** `%APPDATA%\gemini-bridge\config.json`
- **macOS / Linux:** `~/.config/gemini-bridge/config.json`
- **Override:** `$GEMINI_BRIDGE_CONFIG`

Every key is optional:

```json
{
  "default_advisor": "gemini",
  "advisors": {
    "gemini": { "model": "gemini-4-neon-high", "effort": "high", "timeout_s": 600 },
    "fast":   { "model": "gemini-4-neon-low",  "effort": "low",  "timeout_s": 180 }
  },
  "default_profile": "ask",
  "max_rounds": 10,
  "max_context_bytes": 400000,
  "deny_paths": [".git", ".env*", "*.pem", "*.key", "id_rsa*"],
  "extra_deny": [],
  "log_outputs": true
}
```

<details>
<summary><strong>Configuration keys &amp; project-level overrides</strong></summary>

| Key | Meaning |
|---|---|
| `advisors.<name>` | `command` (default `["agy"]`), `model` (see `agy models`), `effort`, `timeout_s`, `fresh_profile` (`true`), `minimal_env` (`true`), `env_passthrough`, `copy_from_home`, `sandbox_flag` (`true`). |
| `deny_paths` | Glob patterns matched against every path component; matching files are never sent (even in diffs). Built-ins cover `.git`, `.env*`, keys, keystores, and credential files. Setting this key replaces the list. |
| `extra_deny` | Additional Antigravity permission deny rules. Built-in lockdown rules cannot be removed. |
| `max_rounds` | Maximum rounds per conversation thread (default `10`). |
| `max_context_bytes`, `max_prompt_bytes` | Context and total prompt byte limits (`400000` / `500000`). |
| `retries` | Fresh retries after malformed/schema-invalid output (default `1`). |
| `log_outputs` | Store advisor replies alongside metadata in the hash-chained audit log (default `true`). |
| `state_dir` | Thread, log, and agent storage directory. Defaults to `%LOCALAPPDATA%\gemini-bridge` (Windows) or `~/.local/state/gemini-bridge` (or `$GEMINI_BRIDGE_STATE_DIR`). |

**Project config (`<workspace>/.gemini-bridge.json`)** can only tighten settings: `default_profile`, `default_review_profile`, `default_advisor`, `max_rounds` (lower only), `review_include_files` (off only), and appending to `deny_paths` / `extra_deny`. All other keys (including `agent` and `advisors`) are ignored with a warning so untrusted repos cannot weaken isolation or swap commands.

</details>

<details>
<summary><strong>Result statuses</strong></summary>

| Status | Meaning |
|---|---|
| `OK` | Valid reply returned. |
| `SCHEMA_INVALID` | Gemini replied, but output failed profile JSON Schema validation even after a fresh retry. |
| `CONTAINMENT_VIOLATION` | A tool ran or MCP tools loaded; output discarded and call not retried. |
| `SAFETY_FILTER` | The provider's safety filter blocked the prompt. |
| `TIMEOUT` | Exceeded timeout; full process tree terminated. |
| `ADVISOR_ERROR` | `agy` failed (missing binary, not signed in, quota exhausted, etc.). |
| `BUSY` | Another call held the lock past `lock_timeout_s`. |
| `ROUND_LIMIT_EXCEEDED` | Thread reached `max_rounds`; start a new thread. |
| `NO_CHANGES` | Nothing to review in the requested git range. |
| `REJECTED` | Request refused by the bridge (invalid path, denied file, unknown profile, size limit). |

Answers are advisory, not approval — treat them as one independent reviewer's opinion.

</details>

---

## Documentation & Security

- **[SECURITY.md](SECURITY.md)** — Threat model, exact guarantees, and limitations for both advisor mode and agent mode.
- **[docs/architecture.md](docs/architecture.md)** — Component layout, execution lifecycle, and data flow diagrams.
- **[docs/agy-notes.md](docs/agy-notes.md)** — Empirical notes on `agy` headless mode, ACP mode, `PreToolUse` hooks, and browser agent behavior.

---

## Development

```sh
python -m venv .venv
.venv/bin/pip install -e .                 # Windows: .venv\Scripts\pip install -e .
python -m unittest discover -s tests -v    # offline unit tests (uses tests/fake_agy.py)
python tests/live_check.py                 # live verification against real Gemini
python scripts/probe_acp.py --hook --chrome # re-probe agy ACP, hooks, and browser
```

To add another advisor backend, subclass `gemini_bridge.adapters.base.Adapter` and register it in `src/gemini_bridge/adapters/__init__.py`.

## License

[MIT](LICENSE)
