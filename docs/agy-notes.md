# Notes on `agy acp`

These notes come from probing the Antigravity CLI (`agy` 1.5.20 on Windows 11) with
`scripts/probe_acp.py`. Recheck after upgrades (`gemini-bridge doctor --live`): the CLI flags,
hook payload shape, and internal tool names are not a guaranteed stable API.

## ACP transport (`agy acp`)

- `agy acp` speaks Agent Client Protocol JSON-RPC 2.0 on stdio.
- `session/load` streams the whole old conversation again (messages and completed tool calls, with their
  original ids) before it answers; the worker ignores those updates (seen on 1.5.22).
- `initialize` reports `loadSession: true`, image prompts, and session `resume` / `load` / `list` / `close`.
- `session/new` returns the model list (`gemini-4-neon-{low,medium,high,xhigh}`, orchestrators, ...),
  modes (`default`, `accept-edits`, `auto`, `plan`), and a `thought_level` config option.
  `session/set_model` and `session/set_config_option` work.
- Updates seen: `agent_message_chunk`, `agent_thought_chunk`, `tool_call`, `tool_call_update`,
  `usage_update`, `session_info_update` (a title), `available_commands_update`, `config_option_update`.
- Tool calls carry `kind` (`edit`, `execute`, `search`, `other`), `rawInput` with `agy`'s own argument
  names (`Path`, `Content`, `CommandLine`), and `locations` as `/C:/...` paths on Windows.

## Profile isolation

- `--app-data-dir` must be a **relative** name ("must not be absolute"). Pointing `HOME` / `USERPROFILE`
  / `APPDATA` / `LOCALAPPDATA` (or `XDG_*` on POSIX) at a temp directory isolates the profile instead.
- On Windows, sign-in survives a fresh profile and minimal environment (`env.py`): credentials are not
  stored under the profile directory. The throwaway profile lives under `<HOME>/.gemini/antigravity-cli/`
  (conversations in `brain/<id>/`) and loads zero user MCP servers.
- On macOS and Linux, sign-in under a fresh `HOME` is unverified. If `doctor --live` fails with a
  sign-in error, use `agent.copy_from_home` to copy the needed auth file into the throwaway profile
  (`settings.json` and `mcp_config.json` are refused).

## Permissions and `PreToolUse` hooks

- **File writes do not raise `session/request_permission`** in the default mode, even outside the
  workspace. Only `run_command` asks (`kind: execute`, options `allow` / `deny`). So ACP permission
  requests alone cannot keep an agent inside a worktree.
- **`PreToolUse` hooks cover every tool.** A `hooks.json` in `<HOME>/.gemini/config/` with
  `"matcher": "*"` runs before each step (main agent and subagents alike) and gets
  `{"toolCall": {"id", "name", "args"}}` on stdin. Returning `{"decision": "deny", "reason": "..."}`
  blocks the step (`"tool call denied by pre-tool hook: <reason>"`) and tells the model not to work
  around it.
- Hook ids equal ACP `toolCallId`s (subagent steps arrive over ACP as `<conversation id>:call_...`
  while the hook sees `call_...`).
- On Windows, hooks run through `cmd /c`, which mangles multiple quoted arguments, so the bridge
  writes a `gb-hook.cmd` launcher next to `hooks.json` (`gb-hook.sh` on POSIX).
- A repository's own `.agents/` folder is also loaded as a customisation root (rules, skills, hooks).
- Without `--sandbox`, commands run unsandboxed. The bridge passes `--sandbox`; `git status` and
  standard build/test commands still work under it.
- `edit_file` takes `Path`, `Target` (the text to replace, not a path) and `Replacement`.
- Tool names observed: `write_file`, `edit_file`, `read_file`, `run_command`, `manage_task`,
  `search_web`, `ask_question`, `update_steps`, `define_subagent`, `invoke_subagent`,
  `manage_subagents`, `send_message`, `schedule`, `swarm`, `run_workflow`, `list_resources`,
  `read_resource`.

## Browser subagent

- The CLI has no direct browser tool. `/browser` (at the start of a user prompt) or calling
  `invoke_subagent` with `TypeName: "browser"` spawns `agy`'s built-in browser subagent.
- That subagent drives Chrome through a built-in DevTools MCP server (`mcp_chrome_devtools_new_page`,
  `navigate_page`, `click`, `take_snapshot`, `take_screenshot` with `filePath`, `evaluate_script`,
  `list_pages`, ...) and reports back with `send_message`.
- It attaches to the Chrome whose user-data dir under `<HOME>` holds a `DevToolsActivePort` file,
  so the bridge starts its own headless Chrome there (`--remote-debugging-port=0`) with a dead proxy
  and host-resolver rules limiting network access to local hosts.
- The subagent runs asynchronously: the main turn can end before the browser subagent finishes,
  so the worker waits for hook activity to go quiet and sends a follow-up turn to collect its result.
