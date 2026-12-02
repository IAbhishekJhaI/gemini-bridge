# Security model

## What the bridge guarantees

- **Gemini gets no tools that act.** Every call passes Antigravity permission rules that deny `read_file(*)`, `write_file(*)`, `command(*)`, `read_url(*)`, `mcp(*)` and `unsandboxed(*)`, plus `--sandbox`. Config can add rules but can't remove these.
- **Fail closed on tool use.** The bridge watches agy's event stream. If any tool step finishes without being blocked, or any MCP tool is loaded, the call becomes `CONTAINMENT_VIOLATION`: the reply is discarded and the call is not retried. This also covers tools no permission rule reaches, such as subagents and scheduling.
- **No access to your real profile.** Each call runs with a fresh temporary `HOME` / `USERPROFILE` (and `APPDATA` / `LOCALAPPDATA` / `XDG_*`), which is deleted afterwards. So your MCP servers, Antigravity settings, memory and conversation history never load, and calls can't see each other.
- **No secrets in the environment.** agy gets only a short allowlist of OS variables (PATH, SYSTEMROOT, TEMP, ...). Anything else, such as API keys or tokens, is withheld unless you list it in `env_passthrough`.
- **Only what you send.** Gemini sees only the content the bridge assembles:
  - Paths are resolved, symlinks included, and must stay inside the workspace.
  - Only regular text files are sent.
  - Anything matching `deny_paths` (`.git`, `.env*`, keys, credential files, ...) is refused, or left out of directory listings and diffs.
- **Untrusted content is marked.** Files, diffs and earlier answers are wrapped in tags carrying a random per-call nonce. The prompts tell Gemini never to follow instructions inside them, and to report any attempt to steer a review.
- **A cloned repo can't reconfigure you.** A project's `.gemini-bridge.json` can only tighten settings. Project profiles can add new profile names but never replace yours.
- **Tamper-evident log.** Every call is appended to a hash-chained log. `gemini-bridge log` verifies it.

## What it does not protect against

- **What you send leaves your machine.** Whatever you pass goes to Google under your Antigravity account's terms. Don't send what you wouldn't paste into Gemini yourself.
- **`search_web` can't be denied** with agy's rules. Gemini may search the web with terms drawn from your prompt. Such calls are allowed but always reported in `flagged_tools`.
- **Prompt injection can still sway the reply.** Content you send can still influence Gemini's answer. Treat every reply as advisory.
- **No OS-level isolation from the caller.** The bridge's state directory is ordinary files owned by your user.
- **Unverified on macOS and Linux.** Isolation is verified on Windows (agy 1.5.18 and 1.5.19). On other platforms, `gemini-bridge doctor --live` checks that a call succeeds and that writes and commands are blocked. Run it after every agy update.

## Agent mode (opt-in): different guarantees

Agent mode (`agent_*` tools, `gemini-bridge agent ...`) is **off unless the user config sets
`"agent": {"enabled": true}`**. A project's `.gemini-bridge.json` cannot enable it or change any of
its settings. In this mode Gemini **does act**: it edits files and runs commands. The advisor
guarantees above do not apply. These do instead:

- **Isolated git worktree.** Each session works on its own `gemini/<id>` branch in a worktree under
  the bridge's state directory. Your working tree and index are untouched until you call
  `agent_apply`, which applies a patch to the working tree without committing. Uncommitted changes in
  your tree are never visible to the session.
- **Every tool step passes the bridge's policy.** The bridge installs an agy `PreToolUse` hook
  (matcher `*`) in the session's throwaway profile. It runs before every step of the agent and of
  its subagents, and fails closed (any error is a deny):
  - file reads and writes only inside the worktree (symlinks resolved), never `.git` or anything in
    `deny_paths`; `ui-test` sessions may only write under `.gemini-bridge-artifacts/`;
  - commands only from `allow_commands`, one plain command at a time: no shell operators, no
    path-qualified programs, `deny_commands` wins (push, remote/config changes, installs, ...);
  - no web search, subagents, swarms, workflows or schedules (configurable). The one exception is
    agy's browser agent;
  - browser navigation and fetches only to `allow_hosts` (loopback by default); unknown tools denied.
  ACP `session/request_permission` (raised for commands) is answered by the same policy.
- **Fail closed on unpoliced steps.** If agy reports a completed tool step that the hook never saw,
  the session is cancelled and marked `failed` (`strict`, on by default).
- **Throwaway profile, minimal environment.** As in advisor mode: a temp `HOME` per session, so your
  MCP servers, settings and memory never load, and only allowlisted environment variables.
- **Sandboxed browser.** The browser agent drives a Chrome the bridge starts itself, with a fresh
  profile (no cookies or logins), headless by default, and its network limited to loopback (a dead
  proxy for everything else, and host-resolver rules).
- **Audited.** Starts, follow-ups, applies and closes go into the same hash-chained log, and every
  denied step is reported to the caller.

What agent mode does **not** protect against:

- **Allowed commands run code from the worktree.** Gemini can edit `package.json` scripts, test files
  or build config and then run an allowed `npm run ...` / `pytest`, which executes that code with your
  user's rights. agy's `--sandbox` terminal restrictions, the minimal environment (no tokens) and the
  throwaway profile limit the damage, but the command allowlist is not a sandbox. Only enable agent
  mode on repositories you trust, and keep `allow_commands` short.
- **Linked dependency folders are shared.** `link_dirs` (default `node_modules`) are linked from your
  workspace into the worktree. Writes through them are denied by the policy, but a build script run by
  an allowed command could still modify them.
- **The repository's own `.agents/` folder loads.** Its rules and skills reach the session, and its
  hooks run as commands on your machine. How agy combines a repository hook's decision with the
  bridge's deny is not yet verified. `agent_start` warns when a repository has an `.agents/` folder.
- **Review before applying.** The diff is Gemini's work; treat it like a pull request from a stranger.

## Reporting

Please report vulnerabilities privately through the repository's security advisory page rather than in a public issue.
