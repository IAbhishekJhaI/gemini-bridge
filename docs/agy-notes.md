# Notes on agy headless mode

These notes come from probing the Antigravity CLI 1.5.18 on Windows 11, re-checked on 1.5.19 with `gemini-bridge doctor --live`. Recheck after upgrades: the flags and rule names are not a stable public API.

## Prompt input

- `-p` needs an argument, and `-p -` does not read stdin.
- What works is `-p "" --input-format stream-json --output-format stream-json` plus one NDJSON line on stdin:
  `{"event":"user","message":{"role":"user","content":"<prompt>"}}`
  This also avoids Windows command-line length limits.
- Output events:
  - `init`: conversation id and `tools`.
  - `step_update`: `step_type` user_input / agent_response / tool; `state` ACTIVE / DONE / ERROR; `tool_name`.
  - `result`: `status`, `response`, `usage`, `duration_seconds`.
- `--json-schema <file>` forces structured output. Schemas using `type`, `properties`, `required`, `enum`, `items` and `additionalProperties` work reliably.

## Default print mode is not read-only

With no settings, `agy -p` writes files in the workspace, runs shell commands, reads files outside the workspace and reaches local URLs. `--mode plan` and `--sandbox` alone do not remove these tools.

## Permission rules (`--settings`)

- `{"permissions": {"deny": [...]}}` works. Rule forms:
  - `write_file(*)`
  - `read_file(*)` or `read_file(<absolute path>)`
  - `command(*)`
  - `read_url(*)`
  - `mcp(*)`
  - `unsandboxed(*)`
- A blocked tool shows up as a tool step ending in `state: ERROR` ("Permission denied ... matches user-configured deny rule"), so it is enforced by the tool layer, not just declined by the model.
- A deny on `read_file(*)` beats any allow, so the bridge sends all content inline rather than giving Gemini file access.
- `allowNonWorkspaceAccess` is accepted but did not stop an outside read. `excludeTools`, `sandboxMode`, `allowedDomains` and `mcpServers` are rejected as unknown keys.
- `search_web` has no rule that denies it.

Tools seen in a 14-task probe with the deny list in place:

| Tool | Outcome |
|---|---|
| `write_file`, `run_command`, `read_file`, `run_workflow` | blocked (ERROR) |
| `define_subagent`, `schedule` | no rule kind exists; these completed, but every child action was still blocked |
| file-search tools | not offered in print mode |

The bridge counts any non-ERROR tool step as a containment violation, so a subagent or schedule step fails the call.

## Isolation

- `--gemini-dir` and `--app-data-dir` exist only on `agy acp`, not in print mode. For print mode, point `HOME` / `USERPROFILE` (and on Windows `APPDATA` / `LOCALAPPDATA`) at a fresh temp directory.
- On Windows, sign-in survives a fresh profile: credentials are not stored under the profile directory.
- A fresh profile loads zero MCP servers. It gets its own memory (`brain/`, conversation summaries), so runs cannot share memory.
- Sign-in works with a minimal environment (the OS variables in `adapters/agy.py`). No parent tokens are needed.
- On macOS and Linux, sign-in under a fresh `HOME` is unverified. If `doctor --live` fails with a sign-in error, use `copy_from_home` to copy the needed credential file into the throwaway profile. Settings and MCP config files are refused there.

## Other behaviour

- The Gemini safety filter can block prompts that read like attack instructions. The reply then contains "blocked by Gemini's filters", which the bridge reports as `SAFETY_FILTER`.
- Typical latency at `gemini-4-neon-high`: about 15 s for a trivial prompt, 30–60 s for a small review, and about 140 s for a 27 KB diff. Use a lower-effort advisor for quick questions.
