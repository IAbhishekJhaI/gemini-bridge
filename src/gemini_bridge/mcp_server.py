"""MCP server (stdio). Register it with Claude Code or any MCP client:

    claude mcp add --scope user gemini-bridge -- gemini-bridge mcp

The workspace is $GEMINI_BRIDGE_WORKSPACE, or the directory the client starts the server in.
"""
from __future__ import annotations

import os
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP

from . import BridgeError, config
from .profiles import list_profiles as _list_profiles

INSTRUCTIONS = """\
gemini-bridge delegates coding and UI QA tasks to Google Gemini running inside the Antigravity CLI
(`agy acp`), in an isolated git worktree on its own `gemini/<id>` branch. Every tool step passes
the bridge's policy hook (writes stay in the worktree, commands match an allowlist, and the
headless browser only reaches local hosts).

Workflow: agent_start -> agent_wait (repeat with since=next_since until state is "idle") -> read
the report, agent_diff and agent_artifacts -> agent_send for feedback -> agent_apply to copy
changes into the working tree (no commit) -> agent_close. Always review the diff before applying."""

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
async def list_profiles() -> list[dict]:
    """List the available agent profiles (built-in, user and project) and what each is for."""
    try:
        return _list_profiles(_cfg())
    except BridgeError as e:
        return [{"status": "REJECTED", "error": str(e)}]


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
        serve: command that starts the app inside the worktree (e.g. "npm run dev"); pass `url` too.
            Must match agent.allow_serve_commands, and nothing else may be using the url's port.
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
    """Register the agent tools unless disabled in the user config. Returns whether it did."""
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
