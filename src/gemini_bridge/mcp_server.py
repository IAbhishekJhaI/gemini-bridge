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


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
