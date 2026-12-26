# How gemini-bridge works

gemini-bridge connects Claude Code (or any MCP client, or your shell) to Google's Gemini running
inside Antigravity's command-line tool (`agy acp`), delegating coding and browser QA tasks inside
isolated git worktrees with per-step policy enforcement.

See [README.md](../README.md) for setup and [SECURITY.md](../SECURITY.md) for the exact security guarantees.

## Components

```text
Claude Code ──MCP stdio──► mcp_server.py ─┐
your shell ──argv────────► cli.py ────────┤
                                          ▼
                                    agent/ops.py
                       (start, wait, send, diff, apply, close)
                           │            │            │
            ┌──────────────┤            │            │
            ▼              ▼            ▼            ▼
    agent/session.py  agent/worktree.py store.py   spawns
    (files on disk)   (git worktrees)  (audit log)   │
                                                     ▼
                                       agent/worker.py (detached process per session)
                                         ├─ env.py (throwaway HOME, minimal env)
                                         ├─ agent/acp.py ──► `agy acp` (multi-turn session)
                                         │                     └─ every tool step ─► agent/hook.py ─► agent/policy.py
                                         ├─ agent/browser.py ─► headless Chrome (local addresses only)
                                         └─ optional dev server (your `serve` command)
```

| Module | Job |
|---|---|
| `cli.py`, `mcp_server.py` | Thin entry points exposing `agent_*` / `list_profiles` tools and CLI subcommands. |
| `config.py` | Settings in three layers: built-in defaults ← user file ← project file. A project file can only append to `deny_paths` and can't touch `agent`. |
| `context.py` | Workspace file collection and git diffs under `PathPolicy`: inside workspace only, regular text files, `deny_paths` excluded. |
| `env.py` | Throwaway `HOME` / `APPDATA` / `XDG_*` profile setup and minimal OS environment allowlist. |
| `profiles.py`, `profiles/` | Agent prompt templates plus JSON Schemas for final reports (`ui-build`, `ui-test`, `agent`). |
| `store.py`, `lock.py`, `proc.py` | Hash-chained audit log, atomic JSON writes, cross-process file locks, process-tree kills. |
| `agent/ops.py` | Short-lived session operations shared by MCP and CLI. |
| `agent/session.py` | On-disk session directory (`meta.json`, `events.jsonl`, `inbox/`, `artifacts/`). |
| `agent/worktree.py` | Creates, links dependency dirs, diffs, builds patches, applies, and removes git worktrees. |
| `agent/worker.py` | Detached process per session owning `agy acp`, Chrome, and the optional dev server. |
| `agent/acp.py` | Minimal Agent Client Protocol (JSON-RPC 2.0 over stdio) client. |
| `agent/hook.py`, `agent/policy.py` | Fail-closed `PreToolUse` allow/deny policy gate run before every tool step. |
| `agent/browser.py` | Isolated loopback-only headless Chrome for `agy`'s browser subagent. |

## Session workflow

```text
agent_start ──► agent_wait ⟲ (until state = idle) ──► read the report
                                                          │
                      ┌───────────────────────────────────┤
                      ▼                                   ▼
               agent_diff / agent_artifacts        not right yet?
               (code changes, screenshots)          agent_send("feedback") ──► agent_wait ⟲
                      │
              looks good? ──► agent_apply ──► agent_close
                                 (your working tree, no commit)   (worktree and branch removed,
                                                                   or kept with keep_branch)
```

Every MCP call returns quickly. The long-running work runs in the detached background worker, and
`agent_wait` polls for at most `wait_cap_s` (default 120 s) before returning progress so far.

| Profile | Purpose | Final report fields |
|---|---|---|
| `ui-build` *(default)* | Implements UI in the worktree, runs project checks, optionally checks in the browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | Browser QA with screenshots; may write only under `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | General coding tasks | Same shape as `ui-build` |

## Inside a session

1. **`agent_start` (`ops.py`):**
   - verifies `agent.enabled`, validates the profile (`kind == "agent"`), checks any `url` against `allow_hosts` and `serve` against `allow_serve_commands`, and checks `active_count() < max_sessions`;
   - creates the session folder and a git worktree on branch `gemini/<id>` from `base`;
   - links `link_dirs` (default `node_modules`) from your workspace into the worktree;
   - renders the task prompt with nonce-tagged context files and the report JSON Schema (`ui-test` prepends `/browser `);
   - spawns the detached worker and returns `session_id`.

2. **Worker preparation (`worker.py`):**
   - writes `policy.json` for this session;
   - builds a throwaway `HOME` via `env.py` and installs `hooks.json` + a platform hook launcher pointing at `gemini_bridge.agent.hook`;
   - starts the optional `serve` dev server (its port must be free) and waits for `url` to respond;
   - starts the isolated Chrome (`BrowserHost`) when a browser check may run;
   - fails the session here, before any quota is spent, if `serve` does not come up or a `browser_first` profile has no Chrome (a resumed session carries on with a warning);
   - launches `agy acp --disable-telemetry --sandbox` with the worktree as `cwd`.

3. **ACP handshake (`acp.py`):**
   - `initialize`, then `session/new` (or `session/load` when resuming an idle session);
   - selects the configured model and `thought_level`;
   - sends the task via `session/prompt`.

4. **Per-step policy enforcement (`hook.py`, `policy.py`):**
   - `agy` runs `hook.py` before every tool call (main agent and subagents alike);
   - every decision is appended to `hook.jsonl` under `hook.lock`;
   - ACP `session/request_permission` (for commands) consults the same policy;
   - if a completed tool step was never recorded in `hook.jsonl`, `strict` mode cancels and fails the session.

5. **Turn completion & follow-ups:**
   - if `agy`'s async browser subagent ran, the worker waits until hook activity goes quiet (20 s) and sends one follow-up turn to collect its result;
   - screenshots and artifacts are harvested into `artifacts/`;
   - the last ` ```json ` block is validated against the profile's schema (with one automatic fix-it retry if invalid);
   - prompts the bridge adds itself end with a `subturn_end` event; `turn_end` marks the end of the whole turn, and `agent_wait` returns when the state settles;
   - the session transitions to `idle` and watches `inbox/` for `agent_send` follow-ups until `idle_timeout_s` (after which the worker exits, and a later `agent_send` respawns and resumes via `session/load`). `inbox.lock` covers the worker's last look at the inbox and its shutdown, so a message sent at that moment is never lost.

Session states: `starting → working ⇄ idle`, ending in `failed`, `cancelled`, `timed_out`, or `closed`. `orphaned` means the worker stopped without writing a terminal state; `agent_send` then kills whatever it left running and resumes the session with a new worker.

## Data flow & state layout

```text
          Claude / CLI                                   Worker process                       agy acp
               │                                               │                                 │
 agent_start ──┼─► meta.json (task, worktree, prompt) ─────────┤                                 │
               │                                               ├─ session/prompt ───────────────►│
               │                                               │◄── session/update (messages,    │
               │                                               │     tools, plan, usage) ────────┤
               │                                               │                                 ├─► hook.py ◄─ policy.json
               │                                               │◄── hook.jsonl (allow/deny) ─────┼───┘
               │      events.jsonl ◄── condensed events ───────┤                                 │
 agent_wait ◄──┼──────┘ (+ meta.json: state, report)           │                                 ├─► writes files in the worktree
 agent_send ───┼─► inbox/<ts>.json ───────────────────────────►│ (next turn)                     ├─► Chrome ─► local dev server
 agent_diff ◄──┼── git diff of the worktree vs base commit     │                                 │
 agent_artifacts ◄── artifacts/*.png ◄── copied from .gemini-bridge-artifacts/ and browser output
 agent_apply ──┼─► patch (temporary index) ─► `git apply` on your working tree
 all ops ──────┴─► log.jsonl (hash-chained audit log)
```

Everything lives in `<state_dir>` (`%LOCALAPPDATA%\gemini-bridge` on Windows, `~/.local/state/gemini-bridge` elsewhere):

```text
agent/sessions/<id>/   meta.json, events.jsonl, inbox/, artifacts/, policy.json, hook.jsonl,
                       home/ (agy's throwaway profile), worker.log, serve.log, chrome.log
agent/worktrees/<id>/  the git worktree Gemini edits
log.jsonl              shared hash-chained audit log
```

The session directory is the only channel between the MCP/CLI side and the worker, so either side can restart without losing the session.
