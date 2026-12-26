"""Opt-in end-to-end check against the REAL Antigravity CLI (needs agy installed and logged in;
uses your quota; takes a few minutes).

    python tests/live_check.py

Builds a throwaway git repo, starts `gemini-bridge mcp` over stdio exactly as an MCP client
would, and calls: list_profiles, agent_start, agent_wait, agent_diff, agent_apply, agent_close,
and a refused non-local URL.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE = '''def greet(name: str) -> str:
    return f"Hello, {name}"
'''


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def data(res) -> dict:
    d = res.structuredContent or json.loads(res.content[0].text)
    return d.get("result", d) if isinstance(d, dict) else d


async def main(repo: Path) -> dict:
    params = StdioServerParameters(command=sys.executable, args=["-m", "gemini_bridge", "mcp"],
                                   cwd=str(repo), env={**os.environ, "GEMINI_BRIDGE_WORKSPACE": str(repo)})
    report: dict = {}
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            report["tools"] = sorted(t.name for t in (await s.list_tools()).tools)
            bad = data(await s.call_tool("agent_start", {
                "task": "check remote site", "profile": "ui-test", "url": "https://example.com"}))
            report["remote_url"] = bad["status"]

            t0 = time.monotonic()
            started = data(await s.call_tool("agent_start", {
                "task": "Add a farewell(name: str) -> str function to greet.py returning f'Bye, {name}'.",
                "profile": "agent",
            }))
            report["start"] = {"status": started["status"], "session_id": started.get("session_id")}
            sid = started["session_id"]
            since = 0
            waited = {}
            while True:
                waited = data(await s.call_tool("agent_wait", {"session_id": sid, "since": since}))
                since = waited.get("next_since", since)
                if waited.get("state") not in ("starting", "working"):
                    break
            report["wait"] = {"state": waited.get("state"), "secs": round(time.monotonic() - t0),
                              "files_changed": waited.get("files_changed")}
            diff = data(await s.call_tool("agent_diff", {"session_id": sid}))
            report["diff"] = {"status": diff["status"], "files": diff.get("files")}
            applied = data(await s.call_tool("agent_apply", {"session_id": sid}))
            report["apply"] = {"status": applied["status"], "files": applied.get("files")}
            closed = data(await s.call_tool("agent_close", {"session_id": sid}))
            report["close"] = {"state": closed.get("state")}

    expected_tools = [
        "agent_apply", "agent_artifacts", "agent_cancel", "agent_close", "agent_diff",
        "agent_list", "agent_send", "agent_start", "agent_status", "agent_wait", "list_profiles",
    ]
    report["pass"] = (
        report["tools"] == expected_tools
        and report["remote_url"] == "REJECTED"
        and report["start"]["status"] == "OK"
        and report["wait"]["state"] == "idle"
        and report["diff"]["status"] == "OK"
        and "greet.py" in (report["diff"]["files"] or [])
        and report["apply"]["status"] == "OK"
        and report["close"]["state"] == "closed"
    )
    return report


if __name__ == "__main__":
    repo = Path(tempfile.mkdtemp(prefix="gb-live-"))
    try:
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "live@example.com")
        git(repo, "config", "user.name", "live")
        (repo / "greet.py").write_text(BASE, encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-qm", "base")
        rep = anyio.run(main, repo)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        sys.exit(0 if rep["pass"] else 1)
    finally:
        def force(fn, path, _exc):
            os.chmod(path, 0o666)
            fn(path)
        shutil.rmtree(repo, onerror=force)
