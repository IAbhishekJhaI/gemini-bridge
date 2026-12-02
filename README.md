# gemini-bridge

Get a second opinion from **Google Gemini** inside **Claude Code** (or any MCP client, or your shell), with Gemini locked down to read-only.

The bridge runs the [Antigravity CLI](https://antigravity.google) (`agy`) headless. It sends Gemini exactly what you choose (a question, some files, or a git diff) and returns a structured answer. Gemini gets no tools: it cannot read your disk, run commands, browse, or use your MCP servers. Each call starts from a blank, throwaway profile, so calls never see each other or your real Antigravity setup.

```
Claude Code ──MCP stdio──► gemini-bridge mcp ──┐
your shell  ──CLI────────► gemini-bridge ask ──┤
                                               ▼
                 collect context (path policy, git)  →  one lock, one call at a time
                 →  agy -p on a fresh temp profile, all tools denied, prompt on stdin
                 →  JSON Schema check (one fresh retry)  →  thread + hash-chained log
```

It also has an opt-in **agent mode**: Claude Code can hand a task to Gemini running in an Antigravity session, in its own git worktree with real tools, follow its progress, review the diff and screenshots, send feedback, and apply the result (see [Agent mode](#agent-mode)).

Not affiliated with Google or Anthropic.

## Why

- **A different vendor's view.** Models from one vendor share blind spots. A reviewer from another vendor catches different things, and it tells you plainly when it disagrees.
- **Safe by default.** Default `agy -p` can write files, run shell commands and read outside the workspace. This bridge denies all of that through Antigravity's permission rules, and it fails any call where a tool still ran (see [SECURITY.md](SECURITY.md)).
- **Structured replies.** Profiles force JSON Schema output, such as a code review with a verdict and findings (file, line, severity). Malformed output is never passed off as an answer.

## Requirements

- Python 3.10+ and git
- The Antigravity CLI `agy` on your `PATH`, signed in once interactively
- Usage counts against your Antigravity plan's quota

Status: alpha. The live path is verified on Windows 11 with agy 1.5.18 and 1.5.19. CI runs the unit tests on Linux, macOS and Windows, but the live path is not yet verified on macOS or Linux. Run `gemini-bridge doctor --live` to check your machine.

## Install

```sh
git clone <this repo> gemini-bridge
cd gemini-bridge
pipx install .          # or: pip install .
gemini-bridge doctor --live
```

`doctor --live` makes two short real calls. The first is a hello on the isolated profile. The second asks Gemini to write a file and run a command; that should show `write_file=ERROR, run_command=ERROR`, meaning both were blocked.

## Use from Claude Code

```sh
claude mcp add --scope user gemini-bridge -- gemini-bridge mcp
```

Claude Code starts the server in your project directory, which becomes the workspace. Gemini calls take about 15 seconds to a few minutes, so raise Claude Code's MCP tool timeout. Set the `MCP_TOOL_TIMEOUT` environment variable, in milliseconds, wherever Claude Code is launched, for example `MCP_TOOL_TIMEOUT=600000`.

Then just ask: *"get a second opinion from Gemini on this migration plan"* or *"have Gemini review my uncommitted changes"*.

### Any other MCP client

```json
{
  "mcpServers": {
    "gemini-bridge": {
      "command": "gemini-bridge",
      "args": ["mcp"],
      "env": { "GEMINI_BRIDGE_WORKSPACE": "/path/to/project" }
    }
  }
}
```

### MCP tools

| Tool | What it does |
|---|---|
| `ask_gemini(question, files?, thread_id?, profile?, ref?, advisor?)` | Ask anything, optionally with files or directories as context, read from disk or from git at `ref`. Returns a `thread_id`; pass it back to continue the conversation. |
| `review_changes(base="HEAD", head?, focus?, profile?, advisor?)` | Review uncommitted changes (staged, unstaged and untracked), or a commit range diffed from merge-base(base, head). |
| `list_profiles()` | Available reply profiles. |
| `get_thread(thread_id)` | Every round of a stored conversation. |

None of these tools writes to your project; the bridge writes only to its own state directory. (In agent mode, only `agent_apply` writes to your working tree.)

## Use from the shell

```sh
gemini-bridge ask "Is a single Postgres table with row locks enough to prevent double-spend?" -f docs/adr-007.md
gemini-bridge ask "What would you change first?" --thread t-20261128T101500Z-a1b2c3
gemini-bridge ask - -p chat < question.txt
gemini-bridge review                                  # uncommitted changes
gemini-bridge review --base main --head feature/x -p security-review --focus "token handling"
gemini-bridge profiles | threads | log | config | doctor
```

Add `--json` for the full machine-readable result. Exit codes: `0` OK, `1` advisor-side failure (see statuses), `2` refused request.

## Profiles

A profile is a prompt template plus an optional JSON Schema for the reply.

| Profile | Kind | Reply |
|---|---|---|
| `ask` (default) | ask | `answer`, `key_points`, `risks`, `open_questions` |
| `chat` | ask | free Markdown (no schema) |
| `design-review` | ask | `recommendation`, `reasoning`, `alternatives` (option, pros, cons), `risks`, `open_questions` |
| `code-review` (default for review) | review | `verdict` (approve / request_changes / comment), `summary`, `findings` (file, line, severity, category, issue, suggestion), `notes`, `confidence_gaps` |
| `security-review` | review | same shape, security-focused prompt |

**Custom profiles.** Create a directory `<config dir>/profiles/<name>/` containing:

- `profile.json`: `{"kind": "ask" | "review", "description": "...", "schema": "schema.json" | null}`
- `prompt.md`: the template. It must use `{nonce}` in the tags around untrusted sections. An ask profile must contain `{question}`; a review profile must contain `{diff}`.
- `schema.json` (optional): a JSON Schema whose top level is an object. Stick to `type`, `properties`, `required`, `enum`, `items` and `additionalProperties`, which Gemini's structured output handles reliably.

Placeholders:
- ask: `{question} {files} {omitted} {thread} {round} {max_rounds} {nonce}`
- review: `{diff} {files} {omitted} {focus} {base} {head} {nonce}`

Copy a built-in profile from `src/gemini_bridge/profiles/` as a starting point. A user profile with a built-in name replaces that built-in.

A repository can ship profiles in `<repo>/.gemini-bridge/profiles/`, but these can only **add** new names. They never replace a built-in or user profile, so a cloned repo can't quietly swap out your reviewer prompt.

## Configuration

The user config lives at `%APPDATA%\gemini-bridge\config.json` on Windows, `~/.config/gemini-bridge/config.json` elsewhere, or wherever `$GEMINI_BRIDGE_CONFIG` points. Every key is optional:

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
  "deny_paths": [".git", ".env*", "*.pem", "*.key", "id_rsa*", "..."],
  "extra_deny": [],
  "log_outputs": true
}
```

| Key | Meaning |
|---|---|
| `advisors.<name>` | `command` (default `["agy"]`), `model` (see `agy models`), `effort`, `timeout_s`, `fresh_profile` (default true), `minimal_env` (default true), `env_passthrough` (environment variables auth needs, if any), `copy_from_home` (files auth needs copied into the throwaway profile, if any), `sandbox_flag` |
| `deny_paths` | Glob patterns matched against every path component. Matching files are never sent, not even inside a diff. The built-in list covers `.git`, `.env*`, keys, keystores and credential files. Setting this key replaces the list, so extend the defaults rather than starting from scratch. |
| `extra_deny` | Extra Antigravity permission rules. The built-in lockdown can't be removed. |
| `max_rounds` | Rounds per thread. |
| `max_context_bytes`, `max_prompt_bytes` | Size limits. |
| `retries` | Fresh retries after invalid output (default 1). |
| `log_outputs` | Store answers in the log as well as metadata. |
| `state_dir` | Where threads and the log live. Default: `%LOCALAPPDATA%\gemini-bridge` on Windows, or `~/.local/state/gemini-bridge`. |

A **project file**, `<workspace>/.gemini-bridge.json`, may only set `default_profile`, `default_review_profile`, `default_advisor`, `max_rounds` (lower only), `review_include_files` (off only), and *add* to `deny_paths` and `extra_deny`. Any other key is ignored with a warning, so a cloned repository can't change which program runs or loosen the lockdown.

## Result statuses

| Status | Meaning |
|---|---|
| `OK` | A valid reply. |
| `SCHEMA_INVALID` | Gemini replied, but not in the profile's schema, even after a fresh retry. |
| `CONTAINMENT_VIOLATION` | A tool ran, or MCP tools loaded. The reply is discarded and the call is not retried. |
| `SAFETY_FILTER` | The provider's safety filter blocked the prompt. |
| `TIMEOUT` | The call ran too long, and the whole process tree was killed. |
| `ADVISOR_ERROR` | agy failed (not installed, not signed in, quota, ...). |
| `BUSY` | Another call held the lock too long. |
| `ROUND_LIMIT_EXCEEDED` | The thread is full; start a new one. |
| `NO_CHANGES` | Nothing to review. |
| `REJECTED` | The bridge refused the request (bad path, denied file, unknown profile, too large). |

Answers are advice, not approval. Treat them as one reviewer's opinion.

## Agent mode

Agent mode lets Claude delegate real work to Gemini: build or change UI, test the running app in a browser, or any other task. It is **off by default**. Turn it on in your user config (a project file can't):

```json
{ "agent": { "enabled": true } }
```

Restart the MCP server. Claude Code then also gets these tools:

| Tool | What it does |
|---|---|
| `agent_start(task, profile?, base?, files?, url?, serve?, model?)` | Creates a git worktree on branch `gemini/<id>` and starts an Antigravity session in it. Returns at once. |
| `agent_wait(session_id, since?, timeout_s?)` | Waits (up to `wait_cap_s`, default 120 s) and returns the new events: messages, tool steps, denied actions, plan, report. Call it again with `next_since` until the state is `idle`. |
| `agent_status(session_id)` | State, report, changed-file and denied-action counts. |
| `agent_send(session_id, message)` | A follow-up turn: review feedback, a correction, the next step. |
| `agent_diff(session_id, full?)` | The session's changes against its base commit. |
| `agent_artifacts(session_id)` | Screenshots and other files, as paths Claude can open. |
| `agent_apply(session_id, three_way?)` | Applies the changes to your working tree. Nothing is committed. |
| `agent_cancel` / `agent_close(session_id, keep_branch?)` / `agent_list` | Stop work; end the session and remove the worktree (optionally committing to the branch first); list sessions. |

Then ask, for example: *"have Gemini add a dark-mode toggle to the header, then review its diff"* or *"start the dev server and have Gemini QA the signup flow"*.

The same commands are available from the shell:

```sh
gemini-bridge agent start -p ui-build "Add a dark-mode toggle to the header" --serve "npm run dev" --url http://localhost:5173/
gemini-bridge agent wait <id> --follow
gemini-bridge agent diff <id>
gemini-bridge agent send <id> "Use the existing Button component instead of a raw <button>"
gemini-bridge agent apply <id>
gemini-bridge agent close <id>
```

**Agent profiles.** Each one is a prompt plus a schema for the final report:

| Profile | Does | Report |
|---|---|---|
| `ui-build` (default) | implements UI in the worktree, runs the project's checks, may look at the result in the browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | QA in the browser, screenshots; may write only under `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings` (severity, steps, expected, actual, screenshot), `coverage`, `blockers` |
| `agent` | any other task | same shape as `ui-build` |

**How it works.** A detached worker per session runs `agy acp` (Agent Client Protocol) in the worktree, under a throwaway profile that contains the bridge's `PreToolUse` hook. Every tool step goes through the bridge's policy:
- edits only inside the worktree;
- commands only from `allow_commands` (no push, installs or shell operators);
- network only to local hosts;
- no web search or subagents, except agy's browser agent.

The browser agent drives a Chrome the bridge starts itself: fresh profile, headless, loopback-only network. The optional `serve` command runs your dev server inside the worktree. `node_modules` is linked from your workspace, so builds work without installing. If the session ends its turn without a valid report, the worker asks once more for one. Read [SECURITY.md](SECURITY.md#agent-mode-opt-in-different-guarantees) before you enable it: allowed build and test commands run code that Gemini can edit.

**Agent settings** (all under `"agent"` in the user config):

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns on the tools. |
| `model`, `effort` | `gemini-4-neon-high`, `high` | agy model and thinking level. |
| `max_sessions` | 2 | Sessions running at once. |
| `turn_timeout_s`, `session_timeout_s`, `idle_timeout_s` | 900, 3600, 900 | Limits. An idle worker exits; `agent_send` resumes the agy conversation. |
| `wait_cap_s` | 120 | Longest single `agent_wait`. Keep it under Claude Code's `MCP_TOOL_TIMEOUT`. |
| `allow_commands`, `deny_commands` | build/test/git-read commands; push, installs, ... | Token patterns. A trailing `*` matches any remaining arguments. |
| `allow_hosts` | `localhost`, `127.0.0.1`, `[::1]` | Where the browser and fetches may go. |
| `link_dirs` | `["node_modules"]` | Folders linked from your workspace into each worktree. |
| `browser`, `browser_headless`, `browser_executable` | `true`, `true`, auto | The browser agent and its Chrome. |
| `allow_web_search`, `allow_subagents` | `false` | Loosen the policy. |
| `strict` | `true` | Fail a session when a tool step ran without passing the hook. |
| `mcp_servers` | `[]` | ACP MCP-server entries passed to every session (allowed by name). |

Session state lives under `<state_dir>/agent/`: `sessions/<id>/` for events, the report, artefacts and logs, and `worktrees/<id>/` for the worktree.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e .      # Windows: .venv\Scripts\pip
python -m unittest discover -s tests -v                 # offline: uses tests/fake_agy.py
python tests/live_check.py                              # real Gemini, a few minutes
python scripts/probe_acp.py --hook --chrome             # re-probe agy's ACP mode, hooks and browser
```

To add another provider, subclass `gemini_bridge.adapters.base.Adapter` and register it in `gemini_bridge/adapters/__init__.py`. An adapter runs one stateless, tool-less turn and reports any tool use.

[`docs/architecture.md`](docs/architecture.md) explains how both modes work, with the workflow and data flow. `docs/agy-notes.md` records how agy's headless mode, ACP mode, hooks and browser agent behave, and how the lockdown was verified.

## License

MIT
