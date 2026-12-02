# How gemini-bridge works

gemini-bridge connects Claude Code (or any MCP client, or your shell) to Google's Gemini, running
through Antigravity's command-line tool `agy`. It has two modes with very different trust levels:

| | **Advisor mode** (always on) | **Agent mode** (opt-in) |
|---|---|---|
| Purpose | A second opinion: answer a question, review a diff | Delegated work: build UI, QA it in a browser, other tasks |
| Gemini's tools | None, everything blocked | Real tools, checked one by one by the bridge's rules |
| Touches your code? | Never | Only in a separate git worktree, until you choose to apply |
| Duration | One call, 15 s to a few minutes | A session of several turns, minutes to an hour |

See [README.md](../README.md) for setup and [SECURITY.md](../SECURITY.md) for the exact guarantees of each mode.

## Components

```
Claude Code ──MCP stdio──► mcp_server.py ─┐
your shell ──argv────────► cli.py ────────┤
                                          │
          ┌───────────── advisor ─────────┴──────── agent ──────────────┐
          ▼                                                             ▼
      core.py                                                   agent/ops.py
   (ask, review)                                      (start, wait, send, diff, apply, close)
   │   │    │                                             │          │             │
   │   │    └► store.py: threads, hash-chained log ◄──────┤          │             │
   │   └► profiles.py: prompt + schema                    │          │             │
   └► context.py: files, git diff, path rules             ▼          ▼             ▼
          │                                   agent/session.py  agent/worktree.py  spawns
          ▼                                   (files on disk)   (git worktrees)       │
   adapters/agy.py ─► `agy -p` (one turn, all tools blocked)                          ▼
                                                    agent/worker.py (one detached process per session)
                                                      ├─ agent/acp.py ──► `agy acp` (multi-turn session)
                                                      │                     └─ every tool step ─► agent/hook.py ─► agent/policy.py
                                                      ├─ agent/browser.py ─► headless Chrome (local addresses only)
                                                      └─ optional dev server (your `serve` command)
```

| Module | Job |
|---|---|
| `cli.py`, `mcp_server.py` | Thin entry points. The `agent_*` MCP tools are registered only when agent mode is enabled. |
| `core.py` | Advisor operations `ask` and `review`, and the single gated advisor call. |
| `config.py` | Settings in three layers: built-in defaults ← user file ← project file. A project file can only tighten, and can't touch `agent`. |
| `context.py` | What Gemini may see: paths inside the workspace, text files only, `deny_paths` (`.git`, `.env*`, keys, ...) left out. |
| `profiles.py`, `profiles/` | Prompt templates plus JSON Schemas for replies and final reports. |
| `adapters/agy.py` | The locked-down `agy -p` call for advisor mode, and the throwaway-profile environment both modes use. |
| `store.py`, `lock.py` | Advisor threads, the hash-chained audit log, cross-process file locks. |
| `agent/ops.py` | Agent operations shared by MCP and CLI. Every call is short. |
| `agent/session.py` | The session folder: metadata, event stream, inbox. |
| `agent/worktree.py` | Creates, diffs, exports, applies and removes git worktrees. |
| `agent/worker.py` | One detached process per session that owns agy, Chrome and the dev server. |
| `agent/acp.py` | Minimal Agent Client Protocol (JSON-RPC over stdio) client. |
| `agent/hook.py`, `agent/policy.py` | The allow/deny check run before every tool step. |
| `agent/browser.py` | The isolated Chrome for agy's browser agent. |

## Advisor mode

1. **Request.** Claude calls `ask_gemini(question, files)` or `review_changes(base, head)`.
2. **Gather context.** `context.py` reads the files or builds the git diff. Paths must stay inside the workspace, and `.env`, keys, `.git` and binaries are left out.
3. **Build the prompt.** `profiles.py` fills a template. Untrusted content goes inside tags carrying a random nonce, so it can't fake the end of its own section.
4. **One call at a time.** A global lock is taken, then `agy -p` runs in a throwaway HOME with minimal environment variables, every tool blocked, and the prompt on stdin.
5. **Check.** If agy's output shows any tool actually ran, the call fails as `CONTAINMENT_VIOLATION`. A schema-checked reply gets one fresh retry if it's malformed.
6. **Record and reply.** The thread is saved, a hash-chained log entry is written, and the structured answer goes back.

```
question / files / git range
   │  (path rules, deny_paths, size limits)
   ▼
context bundle ──+ profile template + thread history + nonce──► prompt
   │
   ▼
agy -p (temp HOME, minimal env, all tools denied) ── stdin: prompt, stdout: events
   │
   ▼
tool-use check + JSON Schema check (one retry)
   ├──► threads/<id>.json   (ask, when OK)
   ├──► log.jsonl           (always; hash-chained)
   └──► reply to Claude / the shell
```

## Agent mode

### Workflow (what Claude does)

```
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

Every call returns quickly. The long-running work happens in a background worker, and `agent_wait` waits at most `wait_cap_s` (default 120 s) before returning progress so far.

| Profile | Does | Final report |
|---|---|---|
| `ui-build` (default) | Implements UI in the worktree, runs the project's checks, may look at the result in the browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | QA in the browser with screenshots; may write only under `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | Any other task | Same shape as `ui-build` |

### Inside a session

**1. `agent_start`** (in `ops.py`, takes a few seconds):

- checks that agent mode is enabled in your user config, that the profile is an agent profile, that any URL is local, and that fewer than `max_sessions` are running;
- creates the session folder and a git worktree on branch `gemini/<id>`;
- links `node_modules` from your project into the worktree, so builds work without installing;
- renders the task prompt, which includes the report schema Gemini must fill in (`ui-test` prompts start with `/browser`);
- starts the detached worker and returns the session ID.

**2. The worker prepares** (`worker.py`):

- writes `policy.json`, the rules for this session;
- creates a throwaway HOME and puts agy's `hooks.json` in it, pointing at `hook.py`;
- starts the dev server if you gave one, waits for the URL to answer, and starts the isolated Chrome when a browser is needed;
- runs `agy acp --sandbox` with the worktree as its working folder and a minimal environment.

**3. The worker connects over ACP** (Agent Client Protocol, JSON-RPC over stdio):

- `initialize`, then `session/new` (or `session/load` to resume after the worker has exited);
- picks the model and effort level;
- sends the task with `session/prompt`.

**4. While Gemini works:**

- **Before each tool step**, agy runs `hook.py`. It loads `policy.json` and returns allow or deny:
  - reads and writes only inside the worktree, never `.git` or `deny_paths`;
  - commands only from the allowlist, one plain command at a time, with every path argument inside the worktree;
  - browser and fetches only to local hosts;
  - no web search, no extra subagents (agy's browser agent is the one exception);
  - anything unknown, or any error in the hook itself, is a deny.
- **Event streams.** Each decision is appended to `hook.jsonl`. agy also sends progress updates (messages, tool steps, plan), which the worker condenses into `events.jsonl`.
- **Backstop.** If a step completed that the hook never saw, the session is stopped and marked `failed`.

**5. When the turn ends:**

- If Gemini started the browser agent, the worker waits until its steps go quiet, then sends one follow-up asking for the result. The browser agent runs in the background, so the main turn can end before it finishes.
- Screenshots are copied into `artifacts/`.
- The final report is taken from the last ` ```json ` block and checked against the profile's schema; if it's missing or invalid, the worker asks once more.
- The state becomes `idle`.

**6. Afterwards:**

- the worker waits for follow-up messages in `inbox/` and runs each one as a new turn;
- after `idle_timeout_s` (default 15 minutes) it exits, and `agent_send` restarts it and resumes the same conversation;
- cancel, close, timeouts and policy violations all end with agy, Chrome and the dev server being killed.

Session states: `starting → working ⇄ idle`, ending in `failed`, `cancelled`, `timed_out` or `closed`. `orphaned` means the worker stopped without recording a final state.

### Data flow

```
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

Everything lives in the state folder (`%LOCALAPPDATA%\gemini-bridge` on Windows, `~/.local/state/gemini-bridge` elsewhere):

```
agent/sessions/<id>/   meta.json, events.jsonl, inbox/, artifacts/, policy.json, hook.jsonl,
                       home/ (agy's throwaway profile), worker.log, serve.log, chrome.log
agent/worktrees/<id>/  the git worktree Gemini edits
threads/, log.jsonl    advisor threads and the shared audit log
```

The session folder is the only channel between Claude's side and the worker, so either side can restart without losing the session.

### Safety layers

1. **Opt-in.** Agent mode exists only if your user config enables it; a repository's config can't.
2. **Worktree isolation.** Your files and index stay untouched until `agent_apply`, which applies a patch to the working tree without committing.
3. **Hook on every tool step.** It fails closed: any error means deny.
4. **Backstop.** A step that ran without passing the hook stops the session.
5. **Throwaway profile and minimal environment.** None of your MCP servers or settings load, and API keys and tokens in your environment aren't passed on.
6. **Sandboxed Chrome.** Fresh profile, headless, and network limited to local addresses.
7. **Audit.** Every start, follow-up, apply and close is logged, and every blocked action is reported to Claude.

What it doesn't protect against: allowed build and test commands run code Gemini can edit, for example a changed script in `package.json`. Use agent mode only on repositories you trust, and review the diff before applying. [SECURITY.md](../SECURITY.md#agent-mode-opt-in-different-guarantees) lists every limitation.
