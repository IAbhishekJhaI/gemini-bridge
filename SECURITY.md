# Security model

In gemini-bridge, Gemini runs as a delegated coding/QA agent inside Google's Antigravity CLI (`agy acp`):
it **does act** (reads files, edits files, runs allowlisted commands, and optionally drives a local browser).
This document describes the exact boundaries enforced and what the bridge does **not** protect against.

## What the bridge guarantees

- **Isolated git worktree.** Each session works on its own `gemini/<id>` branch in a worktree under
  the bridge's state directory (`<state_dir>/agent/worktrees/<id>/`). Your working tree and index
  are untouched until you call `agent_apply`, which applies a patch to the working tree without
  committing. Uncommitted changes in your working tree are not visible to the session.
- **Every tool step passes the bridge's policy.** The bridge installs an `agy` `PreToolUse` hook
  (matcher `*`) in the session's throwaway profile. It runs before every step of the agent and of
  its subagents, and fails closed (any error, missing policy, or malformed payload returns `deny`):
  - file reads and writes only inside the worktree (symlinks resolved), never `.git` or anything in
    `deny_paths`; `ui-test` sessions may only write under `.gemini-bridge-artifacts/` and only run
    read-only commands, whatever `allow_commands` says;
  - commands only from `allow_commands`, one plain command at a time: no shell operators, no
    path-qualified programs, `deny_commands` wins (push, remote/config changes, installs, ...).
    Arguments may not name `.git` or `deny_paths` files or leave the worktree, and options that turn
    a read-only program into one that writes, executes, or reads hidden and ignored files (`git --output`,
    `git grep -O`, `rg --pre`, `rg --no-ignore`, ...) are refused;
  - no web search, subagents, swarms, workflows, or schedules by default (configurable). The one
    exception is `agy`'s built-in browser subagent;
  - browser navigation and fetches only to `allow_hosts` (loopback by default); unknown tools denied.
  ACP `session/request_permission` (raised for commands) is answered by the same policy.
- **The `serve` command is checked too.** It runs outside `agy`, so `agent_start` holds it to the same
  rules, against its own list (`allow_serve_commands`), before creating anything.
- **No links in applied patches.** `agent_apply` refuses a patch that adds or changes a symlink or
  submodule.
- **Fail closed on unpoliced steps.** If `agy` reports a completed tool step that the hook never saw,
  the session is cancelled and marked `failed` (`strict: true` by default).
- **Throwaway profile and minimal environment.** Each session runs with a temporary `HOME` /
  `USERPROFILE` (and `APPDATA` / `LOCALAPPDATA` or `XDG_*`), so your real MCP servers, Antigravity
  settings, memory, and conversation history never load. Only a short OS environment allowlist is
  passed unless you explicitly list variables in `agent.env_passthrough`.
- **Sandboxed browser.** The browser agent drives a Chrome instance started by the bridge, with a
  fresh profile (no cookies, logins, or extensions), headless by default, and network restricted to
  `allow_hosts` (loopback by default) via a dead proxy (`127.0.0.1:9`) and host-resolver rules.
- **Untrusted content is marked.** Attached files are validated against `PathPolicy` (inside the
  workspace, regular text files only, `deny_paths` refused/omitted) and wrapped in tags carrying a
  random per-session nonce.
- **A cloned repo cannot reconfigure you.** A project's `.gemini-bridge.json` can only append to
  `deny_paths`; all `agent` settings and `state_dir` are ignored with a warning. Project profiles
  under `.gemini-bridge/profiles/` can only add new names, never override built-in or user profiles.
- **Tamper-evident audit log.** Session starts, follow-ups, applies, cancels, closes, and worker
  exits are appended to a hash-chained `log.jsonl` (`gemini-bridge log` verifies it), and every
  denied step is reported to the caller.

## What it does not protect against

- **Allowed commands run code from the worktree.** Gemini can edit `package.json` scripts, test files,
  or build config and then run an allowlisted `npm run ...` / `pytest`, which executes that code with
  your user's privileges. `agy`'s `--sandbox`, the minimal environment (no tokens), and the throwaway
  profile limit the blast radius, but the command allowlist is not an OS sandbox. Only use
  gemini-bridge on repositories you trust, and keep `allow_commands` short.
- **Committed secrets stay readable.** Commands cannot name a `deny_paths` file, but `git log -p`,
  `git show`, `git grep` or `rg` over the whole tree can still show the contents of one that is
  committed. Keep secrets out of git.
- **Linked dependency folders are shared.** `link_dirs` (default `node_modules`) are linked from your
  workspace into the worktree. Direct tool writes through them are denied by the policy, but a build
  script run by an allowlisted command could still modify them.
- **The repository's own `.agents/` folder loads.** Its rules and skills reach the session, and its
  hooks run as commands on your machine. How `agy` combines a repository hook's decision with the
  bridge's deny is not yet verified. `agent_start` emits a notice when a repository has `.agents/`.
- **What you send leaves your machine.** Files, tasks, and repo contents accessed in the worktree go
  to Google under your Antigravity account's terms.
- **Prompt injection can still sway output.** Repo contents or web pages tested in the browser can
  influence Gemini's decisions. Always inspect `agent_diff` before running `agent_apply`.
- **No OS-level isolation from the caller.** The bridge's state directory is ordinary files owned by
  your user.
- **Unverified on macOS and Linux.** Live isolation has been verified on Windows 11 (`agy` 1.5.20).
  Run `gemini-bridge doctor --live` on your platform and after every `agy` upgrade.

## Reporting

Please report vulnerabilities privately through the repository's security advisory page rather than in a public issue.
