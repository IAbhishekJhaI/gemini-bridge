"""Opt-in end-to-end check against the REAL advisor (needs agy installed and logged in;
uses your quota; takes a few minutes).

    python tests/live_check.py

Builds a throwaway git repo, starts `gemini-bridge mcp` over stdio exactly as an MCP client
would, and calls: list_profiles, ask_gemini (with a file), ask_gemini (continuing the thread),
review_changes (uncommitted change with a planted bug), and a refused outside-workspace path.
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

BASE = '''def transfer(accounts, src, dst, amount):
    if amount <= 0:
        raise ValueError("amount must be positive")
    if accounts[src] < amount:
        raise ValueError("insufficient funds")
    accounts[src] -= amount
    accounts[dst] += amount
'''
BUGGY = BASE.replace('''    if accounts[src] < amount:
        raise ValueError("insufficient funds")
''', "")


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def data(res) -> dict:
    d = res.structuredContent or json.loads(res.content[0].text)
    return d.get("result", d) if isinstance(d, dict) else d


async def main(repo: Path) -> dict:
    params = StdioServerParameters(command=sys.executable, args=["-m", "gemini_bridge", "mcp"],
                                   cwd=str(repo), env={**os.environ, "GEMINI_BRIDGE_WORKSPACE": str(repo)})
    report = {}
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            report["tools"] = sorted(t.name for t in (await s.list_tools()).tools)
            t0 = time.monotonic()
            a1 = data(await s.call_tool("ask_gemini", {
                "question": "Is this transfer function safe to call concurrently from two threads? One paragraph.",
                "files": ["bank.py"]}))
            report["ask"] = {"status": a1["status"], "secs": round(time.monotonic() - t0),
                             "thread_id": a1.get("thread_id"),
                             "answer": ((a1.get("output") or {}).get("answer") or "")[:300]}
            a2 = data(await s.call_tool("ask_gemini", {
                "question": "What is the smallest fix for what you just described?",
                "thread_id": a1.get("thread_id")}))
            report["ask_followup"] = {"status": a2["status"], "round": a2.get("round"),
                                      "answer": ((a2.get("output") or {}).get("answer") or "")[:300]}
            (repo / "bank.py").write_text(BUGGY, encoding="utf-8")
            rv = data(await s.call_tool("review_changes", {}))
            out = rv.get("output") or {}
            report["review"] = {"status": rv["status"], "verdict": out.get("verdict"),
                                "findings": [(f["severity"], f["file"], f["line"], f["issue"][:120])
                                             for f in out.get("findings", [])]}
            bad = data(await s.call_tool("ask_gemini", {"question": "x", "files": [str(Path.home() / ".gitconfig")]}))
            report["outside_path"] = bad["status"]
    report["pass"] = (report["tools"] == ["ask_gemini", "get_thread", "list_profiles", "review_changes"]
                      and report["ask"]["status"] == "OK" and report["ask_followup"]["round"] == 2
                      and report["review"]["status"] == "OK" and report["review"]["verdict"] == "request_changes"
                      and report["outside_path"] == "REJECTED")
    return report


if __name__ == "__main__":
    repo = Path(tempfile.mkdtemp(prefix="gb-live-"))
    try:
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "live@example.com")
        git(repo, "config", "user.name", "live")
        (repo / "bank.py").write_text(BASE, encoding="utf-8")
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
