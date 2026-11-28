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

## Reporting

Please report vulnerabilities privately through the repository's security advisory page rather than in a public issue.
