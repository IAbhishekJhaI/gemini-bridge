# gemini-bridge

[![CI](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/IAbhishekJhaI/gemini-bridge/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Status: Alpha](https://img.shields.io/badge/status-alpha-orange.svg)](#what-you-need)

**Put Google's Gemini on Claude Code's team, as a reviewer or as a helper, with the safety on.**

You're building something with Claude Code. gemini-bridge lets Claude bring in **Gemini**, a completely different AI from a different company, in two ways:

- 🔍 **Advisor mode: a second opinion.** Claude sends Gemini a plan, a file, or your changes. Gemini reads them and says what's wrong. Different AIs make different mistakes, so a second pair of eyes catches what the first one missed.
- 🛠️ **Agent mode: a helper that does the work.** Claude hands Gemini a real coding task, like "add a CSV export endpoint", "fix this failing test", "build this component", or "click through the signup page and screenshot anything broken". Gemini does it in a **separate copy of your project**, Claude checks the result, and nothing lands in your real files until it's approved.

Both are locked down. In advisor mode Gemini can't touch anything. In agent mode every single action Gemini tries is checked against a strict allow-list first.

> Not affiliated with Google or Anthropic.

---

## The two modes side by side

| | 🔍 **Advisor mode** | 🛠️ **Agent mode** |
|---|---|---|
| **Think of it as** | A reviewer you can ask anything | A teammate you can hand a task to |
| **Good for** | Second opinions, code reviews, security reviews, "which approach is better?" | Features, bug fixes, refactors, UI work, running your tests, testing your app in a browser with screenshots |
| **What Gemini can do** | Only read what you send it. Every tool is switched off. | Edit files, run approved commands, and use a browser, but only inside its own copy of your project |
| **Touches your project?** | Never | Only when you run `agent_apply` after looking at the changes |
| **You get back** | A clear verdict, plus a list of issues with file, line and severity | A report, the code changes (diff) and screenshots |
| **How long** | Seconds to a few minutes | Minutes; it runs in the background while Claude checks in |
| **Turned on** | Always | You switch it on once in your settings ([how](#step-6-turn-on-agent-mode)) |

You don't need to learn any commands for either one. After setup you just talk to Claude Code normally:

| 🔍 Advisor mode | 🛠️ Agent mode |
|---|---|
| *"Get a second opinion from Gemini on this migration plan"* | *"Have Gemini add a dark-mode toggle to the header, then review its diff"* |
| *"Have Gemini do a security review of my uncommitted changes"* | *"Start the dev server and have Gemini test the signup flow and share screenshots"* |
| *"Ask Gemini which of these two designs is better"* | *"Let Gemini build the settings page while you work on the API"* |

---

## Why you'd want this

**Advisor mode**
- **Claude can be confidently wrong.** So can any AI. Asking a different AI is the cheapest way to catch that before it ships.
- **Clear answers, not a wall of text.** Reviews come back as approve / request changes / comment, plus a list of issues. If Gemini answers in the wrong format, the bridge asks once more; if it's still wrong, it tells you instead of handing you garbage.

**Agent mode**
- **Two AIs working, one checking the other.** Gemini builds or tests, and Claude reviews Gemini's diff and screenshots before anything is applied. You get a second worker *and* a built-in reviewer.
- **Real browser testing.** Gemini can open your running app, click around, and bring back screenshots of what it saw. Useful for UI work, where "it compiles" doesn't mean "it looks right".
- **Your project stays clean.** Gemini works on its own branch in its own folder. Don't like the result? Close the session and it's gone.

**Both modes**
- **Safe by default.** Gemini's own command-line tool can normally edit files and run anything. The bridge switches that off (advisor) or checks every step (agent), and stops if something slips past.
- **Everything is logged.** Every call goes into a log on your machine that can't be quietly edited afterwards.
- **No extra API key.** It uses your existing Antigravity account.

---

## How it works (the 30-second version)

```text
                         ┌─ 🔍 Advisor: picks only the files/diff you asked for (skips .env, keys…)
                         │     runs Gemini in a fresh, empty, throwaway setup with every tool OFF
                         │     checks the answer's format, saves the conversation for follow-ups
You / Claude Code ──► gemini-bridge ──► Antigravity CLI (agy) ──► Gemini
                         │
                         └─ 🛠️ Agent: makes a separate copy of your repo (git worktree, branch gemini/<id>)
                               runs Gemini there in the background; every file edit, command and
                               web page is checked first; a private headless Chrome for browser tests
                               you review the diff + screenshots, then apply or throw it away
```

It talks to Gemini through Google's **Antigravity CLI** (`agy`), so it uses your existing Antigravity account and plan.

---

## What you need

- **Python 3.10 or newer** and **git**
- **[Antigravity CLI (`agy`)](https://antigravity.google)** installed and **signed in once** (run `agy` in a terminal and finish the login)
- **Claude Code** (or any other app that supports MCP servers), if you want Claude to use it
- **For agent mode:** your project has to be a **git repo**, and you need **Google Chrome or Chromium** installed for the browser features
- Calls use up your Antigravity plan's quota. Agent sessions run longer, so they use more.

> **Alpha status:** It's tested for real on Windows 11 (advisor mode with `agy` 1.5.18–1.5.19, agent mode with 1.5.20). The automated tests run on Windows, macOS and Linux, but real Gemini calls haven't been tried on macOS/Linux yet. `gemini-bridge doctor --live` tells you whether it works on your machine.

---

## Setup

### Easiest way: let Claude Code set it up

1. **Sign in to `agy` yourself first.** Open a terminal, run `agy`, and finish the login. Claude can't do this part because it's an interactive login.
2. **Paste this into Claude Code:**

```text
Set up gemini-bridge (https://github.com/IAbhishekJhaI/gemini-bridge) for me:
1. Check that Python 3.10+, git and the Antigravity CLI (agy) are on my PATH.
   If agy is missing or not signed in, stop and tell me — I'll sign in myself.
2. Clone the repo and install it with `pipx install .`. If pipx isn't installed,
   don't install it into my global or user Python (it can upgrade packages other
   tools depend on): put pipx in its own venv, or install gemini-bridge into a
   dedicated venv and put its script on my PATH.
3. Run `gemini-bridge doctor --live` and show me the result. Stop if any check fails.
4. Register it: `claude mcp add --scope user gemini-bridge -- gemini-bridge mcp`
5. Set MCP_TOOL_TIMEOUT=600000 persistently for my OS and shell.
6. Agent mode: explain in two lines what it allows, point me to the agent section
   of SECURITY.md, and ask whether I want it on. Only if I say yes, add
   {"agent": {"enabled": true}} to my USER config file (`gemini-bridge config`
   shows where), never to a project file, and check Chrome or Chromium is installed.
When done, tell me to restart Claude Code.
```

3. **Restart Claude Code completely** (quit and reopen) so it picks up the new tools and settings.
4. Try one of each: *"Get a second opinion from Gemini on this file"* and *"Have Gemini add a loading spinner to the submit button, then show me its diff"*.

### Manual way

#### Step 1: Install it

```sh
git clone https://github.com/IAbhishekJhaI/gemini-bridge.git
cd gemini-bridge
pipx install .
```

`pipx` puts the tool in its own little sandbox so it can't clash with your other Python stuff. Don't have pipx? Install it the way [pipx's docs](https://pipx.pypa.io/stable/installation/) suggest for your system (e.g. `scoop install pipx` on Windows, `brew install pipx` on macOS, `sudo apt install pipx` on Ubuntu). Avoid `pip install --user pipx` into the Python your other projects use: it can upgrade packages those projects depend on and break them. (`pip install .` also works, but it installs into whatever Python is active.)

#### Step 2: Check it works

```sh
gemini-bridge doctor --live
```

This makes two short real calls to Gemini (they count against your quota):
1. A simple "are you there?" call, which also checks that Gemini has no tools available.
2. A test where Gemini is asked to write a file and run a command. Both must fail. You want to see `write_file=ERROR, run_command=ERROR`.

Every line should say `[PASS]`.

#### Step 3: Connect it to Claude Code

```sh
claude mcp add --scope user gemini-bridge -- gemini-bridge mcp
```

#### Step 4: Give Gemini enough time to answer

Gemini can take anywhere from 15 seconds to a few minutes on a big question, which is longer than Claude Code waits by default. Raise the limit to 10 minutes:

- **Windows (PowerShell):** `setx MCP_TOOL_TIMEOUT 600000`
- **macOS / Linux:** add `export MCP_TOOL_TIMEOUT=600000` to your `~/.zshrc` or `~/.bashrc`

#### Step 5: Restart Claude Code and check

```sh
claude mcp get gemini-bridge
```

It should say `Connected`. Advisor mode is ready. Claude Code runs the bridge inside whatever project folder you open, so Gemini only ever works on that project.

#### Step 6: Turn on agent mode

Agent mode lets Gemini edit files and run commands (in its own copy), so you switch it on yourself, once. **Read the [agent section of SECURITY.md](SECURITY.md#agent-mode-opt-in-different-guarantees) first.**

1. Find your **user** settings file. `gemini-bridge config` shows the path:
   - Windows: `%APPDATA%\gemini-bridge\config.json`
   - macOS / Linux: `~/.config/gemini-bridge/config.json`
2. Create it if it doesn't exist, and put this in:

```json
{
  "agent": {
    "enabled": true
  }
}
```

3. Make sure Chrome or Chromium is installed if you want browser testing (or set `agent.browser_executable` to its path).
4. Restart Claude Code. The `agent_*` tools now show up.

It has to be your **user** settings file. A project's own settings file can't turn agent mode on, so a repo you download can't switch it on behind your back.

<details>
<summary><strong>Using a different MCP app (JSON config)</strong></summary>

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

## Using advisor mode 🔍

### From Claude Code

Just ask in plain English. Claude picks the right tool:

| You say something like… | Claude uses |
|---|---|
| "Ask Gemini what it thinks of this plan / file / idea" | `ask_gemini` |
| "Have Gemini review my changes" / "…since main" | `review_changes` |
| "Continue that Gemini conversation" | `ask_gemini` with the same `thread_id` |
| "What review styles does Gemini have?" | `list_profiles` |
| "Show me the whole Gemini conversation" | `get_thread` |

| Tool | What it does |
|---|---|
| `ask_gemini(question, files?, thread_id?, profile?, ref?, advisor?)` | Ask anything, with optional files or folders from your project (from disk, or from a git `ref`). Returns a `thread_id` for follow-ups. |
| `review_changes(base="HEAD", head?, focus?, profile?, advisor?)` | Review your uncommitted changes (staged, unstaged and new files), or a range of commits. |
| `list_profiles()` | List all review styles. |
| `get_thread(thread_id)` | Read every round of a saved conversation. |

None of these change your project. Gemini's answer is **advice, not approval**: treat it like one extra reviewer's opinion.

### From your terminal

```sh
# Ask a question, with a file attached
gemini-bridge ask "Is a single Postgres table with row locks enough to prevent double-spend?" -f docs/adr-007.md

# Ask a follow-up in the same conversation
gemini-bridge ask "What would you change first?" --thread t-20261128T101500Z-a1b2c3

# Review your uncommitted changes
gemini-bridge review

# Security-focused review of a branch compared to main
gemini-bridge review --base main --head feature/x -p security-review --focus "token handling"
```

### Advisor profiles (review styles)

| Profile | Good for | What you get back |
|---|---|---|
| `ask` *(default)* | General questions | answer, key points, risks, open questions |
| `chat` | Free-form chat | plain Markdown |
| `design-review` | "Which approach is better?" | recommendation, reasoning, alternatives with pros/cons, risks |
| `code-review` *(default for reviews)* | Reviewing changes | verdict (`approve` / `request_changes` / `comment`), summary, findings (file, line, severity, issue, fix) |
| `security-review` | Security checks | same as `code-review`, focused on security |

---

## Using agent mode 🛠️

> 💡 **Commit (or stash) your work before starting a session.** Gemini's copy starts from your last **commit**, so uncommitted changes aren't in it.

### How a session goes

```text
1. agent_start   Claude gives Gemini a task. A separate copy of your repo is made, Gemini starts working.
2. agent_wait    Claude checks in (repeat until Gemini is done): messages, steps taken, blocked actions.
3. Review        Claude looks at Gemini's report, agent_diff (the code changes), agent_artifacts (screenshots).
4. Not right?    agent_send: Claude sends feedback, Gemini keeps going → back to step 2.
5. Looks good?   agent_apply: the changes are copied into your project (not committed).
6. Done          agent_close: the copy is deleted.
```

You usually just say what you want, and Claude runs this loop for you:

| You say something like… | What happens |
|---|---|
| "Have Gemini build X" | `agent_start` with the `ui-build` profile, then wait → review → apply |
| "Have Gemini test the login page in the browser" | `agent_start` with the `ui-test` profile and your dev server URL; you get findings + screenshots |
| "Tell Gemini to use our Button component instead" | `agent_send` with that feedback |
| "Show me what Gemini changed" | `agent_diff` |
| "Apply Gemini's changes" | `agent_apply` |
| "Stop Gemini" | `agent_cancel` (keeps the copy so you can look) |

### Agent tools

| Tool | What it does |
|---|---|
| `agent_start(task, profile?, base?, files?, url?, serve?, model?)` | Makes the separate copy (worktree) on branch `gemini/<id>` and starts Gemini in the background. Returns right away. `serve` starts your dev server; `url` is the page to test. |
| `agent_wait(session_id, since?, timeout_s?)` | Waits (up to `wait_cap_s`, default 120s) and returns what happened: messages, steps, blocked actions, plan, final report. Call again with `next_since` until it's `idle`. |
| `agent_status(session_id)` | Current state, report, number of changed files, number of blocked actions. |
| `agent_send(session_id, message)` | Send feedback or a follow-up instruction (wakes the worker back up if it went idle). |
| `agent_diff(session_id, full?)` | Show what Gemini changed. |
| `agent_artifacts(session_id)` | List screenshots and output files so Claude can look at them. |
| `agent_apply(session_id, three_way?)` | Copy Gemini's changes into your real project (doesn't commit). |
| `agent_cancel(session_id)` | Stop the current work but keep the copy around to inspect. |
| `agent_close(session_id, keep_branch?)` | End the session and delete the copy (optionally save the changes onto `gemini/<id>` first). |
| `agent_list(all_workspaces?)` | List sessions and their states. |

### From your terminal

```sh
gemini-bridge agent start -p ui-build "Add a dark-mode toggle to the header" \
  --serve "npm run dev" --url http://localhost:5173/
gemini-bridge agent wait <session_id> --follow
gemini-bridge agent diff <session_id>
gemini-bridge agent send <session_id> "Use the existing Button component instead of a raw <button>"
gemini-bridge agent apply <session_id>
gemini-bridge agent close <session_id>
```

### Agent profiles (job types)

| Profile | Good for | Final report has |
|---|---|---|
| `ui-build` *(default)* | Building UI in the copy, running the project's checks, optionally looking at it in the browser | `summary`, `files_changed`, `commands_run`, `how_to_verify`, `screenshots`, `open_issues` |
| `ui-test` | Clicking through the app in a browser and taking screenshots. Can only write to `.gemini-bridge-artifacts/` | `verdict`, `summary`, `findings`, `coverage`, `screenshots`, `blockers` |
| `agent` | General coding tasks | same as `ui-build` |

---

## How each mode keeps you safe

### 🔍 Advisor mode
- Gemini runs with **every tool denied**, in a fresh throwaway profile with a minimal environment, and the prompt goes in privately (not on the command line).
- Only the files or diff you asked for are sent. Secret-looking files (`.git`, `.env*`, keys, credential files) are **never** sent, not even inside a diff.
- If any tool still runs, or tools get loaded, the answer is thrown away and you get `CONTAINMENT_VIOLATION`.
- One call at a time, and each one is recorded in a log that can't be quietly edited.

### 🛠️ Agent mode
- Gemini works in a **separate git worktree** (branch `gemini/<id>`), never in your project folder.
- **Every step** (read a file, write a file, run a command, open a page) goes through the bridge's safety check first (`PreToolUse` hook). If the check fails or errors, the step is blocked.
- Files: only inside the copy, never `.git` or anything in `deny_paths`.
- Commands: only from `allow_commands` (build, test, read-only git). No `git push`, no package installs, no shell tricks like `&&` or pipes.
- Browser: its own headless Chrome with a fresh profile (none of your logins or cookies) that can only reach your own machine (`localhost`).
- `strict` (on by default): if any step ever ran without going through the check, the session is cancelled and marked failed.
- Nothing reaches your project until `agent_apply`, and even then nothing is committed.

> ⚠️ **The honest catch with agent mode:** Gemini is allowed to run your build/test commands, and it can edit the files those commands run (like `package.json` scripts). So only use agent mode on projects you trust, and always look at the diff before applying. Full details in [SECURITY.md](SECURITY.md).

---

## Settings

You don't need to change anything except `agent.enabled` if you want agent mode. Your settings file is here:
- **Windows:** `%APPDATA%\gemini-bridge\config.json`
- **macOS / Linux:** `~/.config/gemini-bridge/config.json`
- **Or anywhere you like:** point `$GEMINI_BRIDGE_CONFIG` at it

Example (every key is optional):

```json
{
  "default_advisor": "gemini",
  "advisors": {
    "gemini": { "model": "gemini-4-neon-high", "effort": "high", "timeout_s": 600 },
    "fast":   { "model": "gemini-4-neon-low",  "effort": "low",  "timeout_s": 180 }
  },
  "default_profile": "ask",
  "max_rounds": 10,
  "deny_paths": [".git", ".env*", "*.pem", "*.key", "id_rsa*"],
  "agent": {
    "enabled": true,
    "max_sessions": 2,
    "allow_hosts": ["localhost", "127.0.0.1", "[::1]"]
  }
}
```

<details>
<summary><strong>🔍 Advisor settings explained</strong></summary>

| Key | What it does |
|---|---|
| `advisors.<name>` | `command` (default `["agy"]`), `model` (see `agy models`), `effort`, `timeout_s`, `fresh_profile` (`true`), `minimal_env` (`true`), `env_passthrough`, `copy_from_home`, `sandbox_flag` (`true`). |
| `default_advisor`, `default_profile` | Which advisor and profile to use when none is given. |
| `deny_paths` | File patterns that are **never** sent to Gemini, not even inside a diff. Built-in list covers `.git`, `.env*`, keys, keystores and credential files. Setting this key replaces the list. |
| `extra_deny` | Extra Antigravity permission deny rules. The built-in lockdown rules can't be removed. |
| `max_rounds` | Max back-and-forth rounds in one conversation (default `10`). |
| `max_context_bytes`, `max_prompt_bytes` | Size limits for attached context and the whole prompt (`400000` / `500000`). |
| `retries` | How many times to re-ask if Gemini replies in the wrong format (default `1`). |
| `log_outputs` | Also save Gemini's replies in the log (default `true`). |
| `state_dir` | Where logs, conversations and agent sessions are stored. Default `%LOCALAPPDATA%\gemini-bridge` (Windows) or `~/.local/state/gemini-bridge` (or `$GEMINI_BRIDGE_STATE_DIR`). |

</details>

<details>
<summary><strong>🛠️ Agent settings explained (all under <code>"agent"</code>)</strong></summary>

| Key | Default | What it does |
|---|---|---|
| `enabled` | `false` | Turns agent mode on (user settings only). |
| `model`, `effort` | `gemini-4-neon-high`, `high` | Which Gemini model and how hard it thinks. |
| `max_sessions` | `2` | How many sessions can run at once. |
| `turn_timeout_s`, `session_timeout_s`, `idle_timeout_s` | `900`, `3600`, `900` | Time limits in seconds. Idle workers stop and wake up again on `agent_send`. |
| `wait_cap_s` | `120` | Longest a single `agent_wait` waits (keep it below `MCP_TOOL_TIMEOUT`). |
| `allow_commands`, `deny_commands` | build/test/git-read; push/installs | Command patterns (`*` at the end = wildcard). `deny_commands` always wins. Setting either one replaces its default list. |
| `allow_hosts` | `["localhost", "127.0.0.1", "[::1]"]` | Hosts the browser and fetches may visit. |
| `link_dirs` | `["node_modules"]` | Folders linked into the copy so builds work without reinstalling. |
| `browser`, `browser_headless`, `browser_executable` | `true`, `true`, `null` (auto) | Browser on/off, hidden window, custom Chrome path. |
| `allow_web_search`, `allow_subagents` | `false` | Loosen the rules on purpose. |
| `strict` | `true` | Fail the session if any step skipped the safety check. |
| `mcp_servers` | `[]` | Extra MCP servers to pass into each session. |

Sessions and their copies live in `<state_dir>/agent/sessions/<id>/` and `<state_dir>/agent/worktrees/<id>/`.

</details>

<details>
<summary><strong>Project settings and custom profiles</strong></summary>

**Project settings (`<project>/.gemini-bridge.json`)** can only make things *stricter*: `default_profile`, `default_review_profile`, `default_advisor`, a lower `max_rounds`, turning `review_include_files` off, and adding to `deny_paths` / `extra_deny`. Everything else (including `agent` and `advisors`) is ignored with a warning, so a repo you downloaded can't weaken the safety settings, turn on agent mode, or swap in a different command.

**Making your own advisor profile:** create `<config-dir>/profiles/<name>/` with:
- `profile.json`: `{"kind": "ask" | "review", "description": "...", "schema": "schema.json" | null}`
- `prompt.md`: the prompt template. Wrap untrusted parts in tags that use `{nonce}`. Must include `{question}` (for `ask`) or `{diff}` (for `review`).
- `schema.json` *(optional)*: a JSON Schema with top-level `"type": "object"`. Stick to `type`, `properties`, `required`, `enum`, `items` and `additionalProperties`.

Placeholders: `ask` → `{question}` `{files}` `{omitted}` `{thread}` `{round}` `{max_rounds}` `{nonce}`; `review` → `{diff}` `{files}` `{omitted}` `{focus}` `{base}` `{head}` `{nonce}`. Easiest start: copy a built-in one from `src/gemini_bridge/profiles/`.

**Who wins:** your own profiles can replace built-in ones. A repo can ship extra profiles in `<repo>/.gemini-bridge/profiles/`, but those can only **add** new names, never replace built-in or your own.

</details>

---

## When something goes wrong

### Statuses you might see

| Status | What happened | What to do |
|---|---|---|
| `OK` | Got a valid answer. | Nothing. |
| `ADVISOR_ERROR` | `agy` failed: not installed, not signed in, out of quota, etc. | Run `agy` in a terminal and check you're signed in; run `gemini-bridge doctor --live`. |
| `TIMEOUT` | Gemini took too long and was stopped. | Ask a smaller question, or raise `timeout_s` in settings. |
| `SCHEMA_INVALID` | Gemini answered in the wrong format, even after one retry. | Try again, or use the `chat` profile for free-form answers. |
| `CONTAINMENT_VIOLATION` | A tool ran (or tools got loaded) even though everything should be blocked. The answer was thrown away and not retried. | Don't ignore it: check [SECURITY.md](SECURITY.md) and open an issue with `gemini-bridge log` output. |
| `SAFETY_FILTER` | Google's safety filter blocked the prompt. | Rephrase the question. |
| `BUSY` | Advisor: another call was running too long. Agent: `max_sessions` sessions are already running. | Wait and retry, or cancel/close an agent session (`agent_list` shows them). |
| `ROUND_LIMIT_EXCEEDED` | The conversation hit `max_rounds`. | Start a new conversation. |
| `NO_CHANGES` | Nothing to review. | Make sure you have changes, or pick a different `base`/`head`. |
| `REJECTED` | The bridge refused: bad path, a secret file, unknown profile, or too big. | Check the message; it says why. |

### Common problems

**Claude doesn't see the Gemini tools.** Fully restart Claude Code, then run `claude mcp get gemini-bridge`. It should say `Connected`.

**Claude says the tool call timed out, but Gemini was still thinking.** `MCP_TOOL_TIMEOUT` isn't set, or Claude Code wasn't restarted after setting it. See [Step 4](#step-4-give-gemini-enough-time-to-answer).

**The `agent_*` tools are missing.** `"agent": {"enabled": true}` has to be in your **user** settings file (not the project's), and Claude Code needs a restart. `gemini-bridge config` shows which settings are active.

**"agent sessions need a git repository".** Agent mode only works inside a git repo. Run `git init` and make a first commit.

**Gemini's copy doesn't have my latest changes.** The copy starts from your last commit. Commit first, then start the session.

**A command Gemini needed was blocked.** It isn't in `allow_commands` (or it's in `deny_commands`). Check the blocked actions in `agent_wait`/`agent_status`. If you trust it, add it to `agent.allow_commands` in your user settings. Setting that key **replaces** the default list, so copy the current list from `gemini-bridge config` and add yours to it.

**Browser testing doesn't work / "Chrome not found".** Install Chrome or Chromium, or set `agent.browser_executable` to its path. Only `localhost` is reachable unless you add hosts to `allow_hosts`.

**The build fails in Gemini's copy because dependencies are missing.** Folders in `link_dirs` (default `node_modules`) are linked into the copy, so install dependencies in your project first. Gemini isn't allowed to install packages itself.

---

## More docs

- **[SECURITY.md](SECURITY.md)**: exactly what is and isn't protected, for both modes.
- **[docs/architecture.md](docs/architecture.md)**: how the pieces fit together, with diagrams.
- **[docs/agy-notes.md](docs/agy-notes.md)**: notes on how `agy` behaves (headless mode, ACP mode, hooks, browser).

---

## For contributors

```sh
python -m venv .venv
.venv/bin/pip install -e .                 # Windows: .venv\Scripts\pip install -e .
python -m unittest discover -s tests -v    # offline tests (use a fake agy, no Gemini calls)
python tests/live_check.py                 # real check against Gemini
python scripts/probe_acp.py --hook --chrome # re-test agy ACP, hooks, and browser
```

Want to add another AI besides Gemini? Subclass `gemini_bridge.adapters.base.Adapter` and register it in `src/gemini_bridge/adapters/__init__.py`.

## License

[MIT](LICENSE)
