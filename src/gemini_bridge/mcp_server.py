"""MCP server (stdio). Register it with Claude Code or any MCP client:

    claude mcp add gemini-bridge -- gemini-bridge mcp

The workspace is $GEMINI_BRIDGE_WORKSPACE, or the directory the client starts the server in.
"""
from __future__ import annotations

import os
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP

from . import BridgeError, config, core
from .profiles import list_profiles as _list_profiles
from .store import Store

INSTRUCTIONS = """\
gemini-bridge asks Google Gemini for an independent second opinion. Gemini runs with no tools:
it cannot read files, run commands or browse. It sees only what you pass (the question, the
files you list, or the git diff), so include the files that matter. Calls take from about 30
seconds to several minutes and run one at a time. Answers are advisory, never an approval:
weigh them, verify them, and tell the user where you disagree."""

mcp = FastMCP("gemini-bridge", instructions=INSTRUCTIONS)


def _cfg() -> config.Config:
    return config.load(Path(os.environ.get("GEMINI_BRIDGE_WORKSPACE") or os.getcwd()))


async def _run(fn, **kwargs) -> dict:
    try:
        cfg = _cfg()
        return await anyio.to_thread.run_sync(lambda: fn(cfg, **kwargs))
    except BridgeError as e:
        return {"status": "REJECTED", "output": None, "error": str(e)}


@mcp.tool()
async def ask_gemini(question: str, files: list[str] | None = None, thread_id: str | None = None,
                     profile: str | None = None, ref: str | None = None,
                     advisor: str | None = None) -> dict:
    """Ask Gemini (a different vendor) for a second opinion on anything: a design, a bug, a plan,
    an explanation, a piece of code.

    Args:
        question: the full question. Gemini has no other context, so be explicit.
        files: workspace-relative files or directories to include as context (read from disk,
            or from git at `ref`). .git, .env*, keys, credentials and paths outside the workspace
            are refused.
        thread_id: continue an earlier conversation (returned by a previous call). Earlier
            questions and answers are replayed to Gemini. Omit to start a new thread.
        profile: reply format. "ask" (default, structured), "chat" (free Markdown),
            "design-review", or a custom one; see list_profiles.
        ref: read `files` from this git revision instead of the working tree.
        advisor: a named advisor from the user's config (for example a faster model).

    Returns status ("OK" or an error status), output, thread_id and rounds_left.
    """
    return await _run(core.ask, question=question, files=files, thread_id=thread_id,
                      profile=profile, ref=ref, advisor=advisor)


@mcp.tool()
async def review_changes(base: str = "HEAD", head: str | None = None, focus: str | None = None,
                         profile: str | None = None, advisor: str | None = None) -> dict:
    """Have Gemini review a git diff of the workspace.

    Args:
        base: the revision to diff against (default HEAD).
        head: a commit to review. Omit to review uncommitted changes (staged, unstaged and
            untracked) against `base`. With a head, the diff starts at merge-base(base, head),
            which is what a pull request shows.
        focus: optional extra instructions, e.g. "concurrency in the cache layer".
        profile: "code-review" (default), "security-review", or a custom review profile.
        advisor: a named advisor from the user's config.

    Returns status, output (verdict, summary, findings with file and line), files sent and omitted.
    """
    return await _run(core.review, base=base, head=head, focus=focus, profile=profile, advisor=advisor)


@mcp.tool()
async def list_profiles() -> list[dict]:
    """List the available reply profiles (built-in, user and project) and what each is for."""
    try:
        return _list_profiles(_cfg())
    except BridgeError as e:
        return [{"status": "REJECTED", "error": str(e)}]


@mcp.tool()
async def get_thread(thread_id: str) -> dict:
    """Read a stored conversation thread: every round's question and Gemini's answer."""
    try:
        cfg = _cfg()
        t = Store(cfg.state_dir).load_thread(thread_id)
    except BridgeError as e:
        return {"status": "REJECTED", "error": str(e)}
    if t is None or t.get("workspace") != str(cfg.workspace):
        return {"status": "NOT_FOUND", "error": f"no thread {thread_id!r} for this workspace"}
    return {"status": "OK", **t}


# --- agent mode (registered only when the USER config sets agent.enabled) ----------------------

async def agent_start(task: str, profile: str | None = None, base: str = "HEAD",
                      files: list[str] | None = None, url: str | None = None,
                      serve: str | None = None, model: str | None = None) -> dict:
    """Delegate a task to Gemini running in Antigravity, in an isolated git worktree. Returns at once.

    Gemini works on its own branch with real tools, under the bridge's policy: file edits only
    inside the worktree, an allowlist of build/test commands, no pushing or installs, network
    only to local hosts, and a sandboxed local Chrome for the browser agent.

    Workflow: agent_start -> agent_wait (repeat until state is "idle") -> read the report, then
    agent_diff / agent_artifacts -> agent_send to give feedback (another turn) -> agent_apply to
    copy the changes into the user's working tree -> agent_close. Review the diff before applying.

    Args:
        task: what to do. Gemini sees only this, the repository and the files you list: be explicit.
        profile: "ui-build" (default; implement UI and run checks), "ui-test" (QA the running app in a
            browser, screenshots, no source edits) or "agent" (general task). See list_profiles.
        base: git revision the worktree starts from (default HEAD; uncommitted changes are not included).
        files: workspace files to paste into the task prompt as extra context.
        url: local URL of the running app (http://localhost:PORT/...) for browser checks.
        serve: command that starts the app inside the worktree (e.g. "npm run dev"); needs `url`.
        model: an agy model id, e.g. "gemini-4-neon-high" or "gemini-4-neon-low".
    """
    from .agent import ops
    return await _run(ops.start, task=task, profile=profile, base=base, files=files, url=url,
                      serve=serve, model=model)


async def agent_wait(session_id: str, since: int = 0, timeout_s: float | None = None) -> dict:
    """Wait (up to the configured cap, default 120 s) for a session to make progress or finish a turn.

    Returns the session state ("working", "idle" = turn finished, or failed/cancelled/timed_out/
    orphaned), new events since `since` (messages, tool steps, denied actions, plan, report), and
    `next_since` to pass on the next call. When state is "idle", read `report`.
    """
    from .agent import ops
    return await _run(ops.wait, session_id=session_id, since=since, timeout_s=timeout_s)


async def agent_status(session_id: str) -> dict:
    """Current state, report, counts of changed files and denied actions for a session."""
    from .agent import ops
    return await _run(ops.status, session_id=session_id)


async def agent_send(session_id: str, message: str) -> dict:
    """Send a follow-up message (review feedback, a correction, the next step) as a new turn."""
    from .agent import ops
    return await _run(ops.send, session_id=session_id, message=message)


async def agent_diff(session_id: str, full: bool = False) -> dict:
    """The session's changes against its base commit: file list, stat and unified diff."""
    from .agent import ops
    return await _run(ops.diff, session_id=session_id, full=full)


async def agent_artifacts(session_id: str) -> dict:
    """Screenshots and other files the session produced, as local paths you can open and view."""
    from .agent import ops
    return await _run(ops.artifacts, session_id=session_id)


async def agent_apply(session_id: str, three_way: bool = False) -> dict:
    """Apply the session's changes to the user's working tree (no commit). Review agent_diff first.

    Fails with CONFLICT if the patch does not apply cleanly; three_way=true then attempts a 3-way
    merge, which stages the result in the index.
    """
    from .agent import ops
    return await _run(ops.apply, session_id=session_id, three_way=three_way)


async def agent_cancel(session_id: str) -> dict:
    """Stop a session's current work. The worktree is kept for agent_diff / agent_apply."""
    from .agent import ops
    return await _run(ops.cancel, session_id=session_id)


async def agent_close(session_id: str, keep_branch: bool = False) -> dict:
    """End a session and remove its worktree. keep_branch=true first commits its changes onto its
    gemini/<id> branch and keeps the branch for a later merge."""
    from .agent import ops
    return await _run(ops.close, session_id=session_id, keep_branch=keep_branch)


async def agent_list(all_workspaces: bool = False) -> dict:
    """Agent sessions for this workspace (or all), with their states."""
    from .agent import ops
    return await _run(ops.list_sessions, all_workspaces=all_workspaces)


AGENT_TOOLS = (agent_start, agent_wait, agent_status, agent_send, agent_diff, agent_artifacts,
               agent_apply, agent_cancel, agent_close, agent_list)


def register_agent_tools(server: FastMCP | None = None) -> bool:
    """Add the agent tools if the user config enables agent mode. Returns whether it did."""
    try:
        enabled = bool(_cfg()["agent"]["enabled"])
    except BridgeError:
        enabled = False
    if enabled:
        for fn in AGENT_TOOLS:
            (server or mcp).tool()(fn)
    return enabled


def main() -> None:
    register_agent_tools()
    mcp.run()


if __name__ == "__main__":
    main()
