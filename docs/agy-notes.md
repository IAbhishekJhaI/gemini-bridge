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

## ACP mode (`agy acp`), used by agent mode

Probed on agy 1.5.20 (Windows 11) with `scripts/probe_acp.py`. Recheck after upgrades.

- `agy acp` speaks Agent Client Protocol JSON-RPC on stdio. `initialize` reports `loadSession: true`,
  image prompts, and session `resume` / `load` / `list` / `close`. `session/new` returns the model list
  (`gemini-4-neon-{low,medium,high,xhigh}`, orchestrators, ...), modes (`default`, `accept-edits`,
  `auto`, `plan`) and a `thought_level` config option. `session/set_model` works.
- `--app-data-dir` must be a **relative** name ("must not be absolute"). Pointing `HOME` / `USERPROFILE`
  / `APPDATA` / `LOCALAPPDATA` at a temp directory isolates the profile instead, and sign-in still works
  on Windows. The profile lives under `<HOME>/.gemini/antigravity-cli/` (conversations in `brain/<id>/`).
- Updates seen: `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`,
  `usage_update`, `session_info_update` (a title), `available_commands_update`, `config_option_update`.
  Tool calls carry `kind` (`edit`, `execute`, `search`, `other`), `rawInput` with agy's own argument
  names (`Path`, `Content`, `CommandLine`) and `locations` as `/C:/...` paths.
- **File writes do not raise `session/request_permission`** in the default mode, even outside the
  workspace. Only `run_command` asks (`kind: execute`, options `allow` / `deny`). So ACP permission
  requests alone cannot keep an agent inside a folder.
- **PreToolUse hooks cover every tool.** A `hooks.json` in `<HOME>/.gemini/config/` with
  `"matcher": "*"` runs before each step (main agent and subagents alike) and gets
  `{"toolCall": {"id", "name", "args"}}` on stdin. `{"decision": "deny", "reason"}` blocks the step
  ("tool call denied by pre-tool hook: <reason>") and the model is told not to work around it. Hook ids
  equal ACP `toolCallId`s. Hooks run through `cmd /c` on Windows, which mangles several quoted parts, so
  the bridge uses a launcher file next to `hooks.json`. A repository's own `.agents/` folder is also a
  customisation root (rules, skills, hooks).
- Tool names seen: `write_file`, `edit_file`, `read_file`, `run_command`, `manage_task`, `search_web`,
  `ask_question`, `update_steps`, `define_subagent`, `invoke_subagent`, `manage_subagents`,
  `send_message`, `schedule`, `swarm`, `run_workflow`, `list_resources`, `read_resource`.
- **Browser:** the CLI has no browser tool of its own. `/browser` makes the agent call
  `invoke_subagent` with `TypeName: "browser"`. That subagent drives Chrome through a built-in DevTools
  MCP server (`mcp_chrome_devtools_new_page`, `navigate_page`, `click`, `take_snapshot`,
  `take_screenshot` with `filePath`, `evaluate_script`, `list_pages`, ...) and reports back with
  `send_message`. It attaches to the Chrome whose user-data dir under `<HOME>` holds a
  `DevToolsActivePort` file, so the bridge starts its own Chrome there (`--remote-debugging-port=0`).
  The subagent runs asynchronously: the main turn can end ("waiting for its response") before it
  finishes, and its result arrives on the next turn.
- Without `--sandbox`, commands run unsandboxed (a denial reads "permission check failed for
  unsandboxed ..."). The bridge passes `--sandbox`; `git status` still works under it.
