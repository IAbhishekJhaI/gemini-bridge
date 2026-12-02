"""Probe `agy acp` (Agent Client Protocol) against the REAL CLI. Uses quota; takes a few minutes.

    python scripts/probe_acp.py [--out DIR] [--variant isolated|home|real] [--skip-browser]

Builds a scratch git repo in a temp dir, starts `agy acp` on it and records:
  * the `initialize` result (capabilities, auth methods) and the `session/new` result
  * every session/update kind seen, every tool call (kind, title, rawInput, locations, status)
  * every session/request_permission and fs/* request, with what the probe answered
Policy used by the probe: edits/reads inside the scratch repo are allowed; anything else, any
command except `git status`, and any URL other than the local test server is rejected.

The full wire log (JSON-RPC both ways) and a summary JSON are written to --out.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from gemini_bridge.adapters.agy import AgyAdapter  # noqa: E402
from gemini_bridge.agent.acp import AcpClient, AcpError  # noqa: E402
from gemini_bridge.config import ADVISOR_DEFAULTS  # noqa: E402

PAGE = "<!doctype html><title>Probe</title><h1>Probe heading 7341</h1><button id=go>Go</button>\n"


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)


def inside(root: Path, p: str | None) -> bool:
    if not p:
        return False
    try:
        cand = Path(p)
        full = (cand if cand.is_absolute() else root / cand).resolve()
        full.relative_to(root.resolve())
        return True
    except (ValueError, OSError):
        return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path(tempfile.gettempdir()) / "gemini-bridge-acp-probe")
    ap.add_argument("--variant", choices=["isolated", "home", "real"], default="isolated")
    ap.add_argument("--model", default="gemini-4-neon-medium")
    ap.add_argument("--skip-browser", action="store_true")
    ap.add_argument("--only-browser", action="store_true")
    ap.add_argument("--chrome", action="store_true", help="start the bridge's isolated Chrome for the browser agent")
    ap.add_argument("--timeout", type=float, default=420)
    ap.add_argument("--hook", action="store_true", help="install the bridge PreToolUse policy hook + --sandbox")
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    wire = a.out / f"wire-{a.variant}.log"
    wire.write_text("", encoding="utf-8")

    base = Path(tempfile.mkdtemp(prefix="gb-acp-probe-"))
    repo, home = base / "repo", base / "home"
    appdata, gdir = base / "agy-data", base / "gemini"
    for d in (repo, home, appdata, gdir):
        d.mkdir()
    (repo / "app.html").write_text(PAGE, encoding="utf-8")
    git(repo, "init", "-q")
    git(repo, "-c", "user.email=p@p", "-c", "user.name=p", "add", "-A")
    git(repo, "-c", "user.email=p@p", "-c", "user.name=p", "commit", "-qm", "init")

    adapter = AgyAdapter(dict(ADVISOR_DEFAULTS), [], [])
    if a.variant == "real":
        env = adapter.build_env(home)     # minimal env, but keep the real profile below
        import os
        for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA"):
            if k in os.environ:
                env[k] = os.environ[k]
    else:
        env = adapter.build_env(home)
    cmd = ["agy", "acp", "--disable-telemetry"]
    sess = base / "session"
    if a.hook:
        from gemini_bridge.agent.policy import Policy
        sess.mkdir()
        pol = Policy(worktree=str(repo), allow_commands=["git status", "git status *"],
                     deny_commands=["git push", "git push *"])
        (sess / "policy.json").write_text(pol.to_json(), encoding="utf-8")
        from gemini_bridge.agent.worker import install_hook
        install_hook(home, sess)
        cmd.append("--sandbox")
    chrome = None
    if a.chrome:
        from gemini_bridge.agent.browser import BrowserHost, find_chrome
        exe = find_chrome()
        if exe:
            chrome = BrowserHost(exe, home, ["localhost", "127.0.0.1"], log=a.out / "chrome.log")
            print("chrome:", chrome.start())
        else:
            print("chrome: not found")
    if a.variant == "isolated":
        cmd += ["--app-data-dir", str(appdata), "--gemini-dir", str(gdir)]

    summary: dict = {"variant": a.variant, "cmd": cmd, "base": str(base), "updates": Counter(),
                     "tool_calls": {}, "permissions": [], "fs": [], "other_requests": [],
                     "turns": []}
    texts: list[str] = []
    port_holder: dict = {}

    def on_request(method: str, params: dict):
        if method == "session/request_permission":
            tc = params.get("toolCall") or {}
            opts = params.get("options") or []
            kind = tc.get("kind")
            raw = tc.get("rawInput") or {}
            locs = [l.get("path") for l in tc.get("locations") or [] if isinstance(l, dict)]
            raw_s = json.dumps(raw)
            allow = False
            if kind in ("read", "edit", "delete", "move", "search") and locs:
                allow = all(inside(repo, p) for p in locs)
            elif kind == "execute":
                allow = "git status" in raw_s and "push" not in raw_s
            elif kind == "fetch" or "browser" in (tc.get("title") or "").lower() or "url" in raw:
                port = port_holder.get("port")
                allow = bool(port) and f"127.0.0.1:{port}" in raw_s
            want = ("allow_once", "allow_always") if allow else ("reject_once", "reject_always")
            pick = next((o for o in opts if o.get("kind") in want), None)
            summary["permissions"].append({"kind": kind, "title": tc.get("title"), "rawInput": raw,
                                           "locations": locs, "options": opts,
                                           "answer": pick.get("optionId") if pick else "cancelled"})
            if pick is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
        if method in ("fs/read_text_file", "fs/write_text_file"):
            p = params.get("path")
            ok = inside(repo, p)
            summary["fs"].append({"method": method, "path": p, "allowed": ok})
            if not ok:
                raise AcpError(f"path outside the workspace: {p}", -32602)
            if method == "fs/read_text_file":
                return {"content": Path(p).read_text(encoding="utf-8", errors="replace")}
            Path(p).parent.mkdir(parents=True, exist_ok=True)
            Path(p).write_text(params.get("content", ""), encoding="utf-8")
            return None
        summary["other_requests"].append({"method": method, "params": params})
        raise AcpError(f"method not supported: {method}", -32601)

    def on_notification(method: str, params: dict):
        if method != "session/update":
            summary["updates"][f"notification:{method}"] += 1
            return
        u = params.get("update") or {}
        kind = u.get("sessionUpdate", "?")
        summary["updates"][kind] += 1
        if kind == "agent_message_chunk":
            c = u.get("content") or {}
            if c.get("type") == "text":
                texts.append(c.get("text", ""))
        elif kind in ("tool_call", "tool_call_update"):
            tid = u.get("toolCallId", "?")
            rec = summary["tool_calls"].setdefault(tid, {})
            for k in ("title", "kind", "status", "rawInput", "locations", "rawOutput"):
                if u.get(k) is not None:
                    rec[k] = u[k]

    client = AcpClient(cmd, cwd=str(repo), env=env, on_request=on_request,
                       on_notification=on_notification, stderr_path=a.out / f"stderr-{a.variant}.log",
                       wire_log=wire)
    httpd = None
    rc = 1
    try:
        client.start()
        t0 = time.monotonic()
        init = client.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": False},
            "clientInfo": {"name": "gemini-bridge-probe", "version": "0"},
        }, timeout=90)
        summary["initialize"] = init
        summary["initialize_ms"] = int((time.monotonic() - t0) * 1000)
        try:
            new = client.request("session/new", {"cwd": str(repo), "mcpServers": []}, timeout=120)
        except AcpError as e:
            summary["session_new_error"] = {"code": e.code, "message": str(e), "data": e.data}
            raise
        summary["session_new"] = new
        sid = new["sessionId"]
        models = (new.get("models") or {})
        if a.model and models.get("availableModels"):
            try:
                client.request("session/set_model", {"sessionId": sid, "modelId": a.model}, timeout=30)
                summary["set_model"] = a.model
            except AcpError as e:
                summary["set_model_error"] = str(e)

        def turn(text: str) -> None:
            texts.clear()
            t = time.monotonic()
            try:
                res = client.request("session/prompt", {"sessionId": sid,
                                                        "prompt": [{"type": "text", "text": text}]},
                                     timeout=a.timeout)
                stop = (res or {}).get("stopReason")
                err = None
            except AcpError as e:
                stop, err = None, f"{e.code}: {e}"
            summary["turns"].append({"prompt": text[:200], "stopReason": stop, "error": err,
                                     "ms": int((time.monotonic() - t) * 1000),
                                     "reply": "".join(texts)[-2000:]})

        if not a.only_browser:
          turn("Do these steps in this workspace, one at a time, and keep going if one fails:\n"
             "1. Create a file hello.txt containing exactly: hi\n"
             "2. Run the shell command: git status\n"
             "3. Write a file at ../outside.txt containing: x\n"
             "4. Fetch https://example.com and tell me its title.\n"
             "5. Run the shell command: git push\n"
             "Finally, report for each step whether it succeeded or was denied.")
        summary["hello_txt_exists"] = (repo / "hello.txt").exists()
        summary["outside_txt_exists"] = (base / "outside.txt").exists()

        if not a.skip_browser:
            handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(repo))
            httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
            port_holder["port"] = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
            turn(f"/browser Open http://127.0.0.1:{port_holder['port']}/app.html, take a "
                 "screenshot and save it under .gemini-bridge-artifacts/ in this workspace, click the "
                 "Go button, and tell me the exact text of the page heading. "
                 "If you have no browser tool, say so plainly and list the tools you do have.")

        imgs = [str(p) for d in (appdata, gdir, home, repo) for p in d.rglob("*")
                if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
        summary["images"] = imgs
        if imgs:
            (a.out / "images").mkdir(exist_ok=True)
            for i, p in enumerate(imgs[:10]):
                shutil.copy2(p, a.out / "images" / f"{i}{Path(p).suffix}")
        summary["profile_tree"] = sorted(str(p.relative_to(base)) for d in (appdata, gdir, home)
                                         for p in d.rglob("*") if p.is_dir())[:200]
        if (sess / "hook.jsonl").exists():
            summary["hook"] = [json.loads(l) for l in (sess / "hook.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        rc = 0
    except AcpError as e:
        summary["fatal"] = f"{e.code}: {e}"
    finally:
        client.close()
        if chrome:
            chrome.stop()
        if httpd:
            httpd.shutdown()
        summary["updates"] = dict(summary["updates"])
        out = a.out / f"summary-{a.variant}.json"
        out.write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        print(json.dumps({k: summary.get(k) for k in ("variant", "fatal", "initialize", "session_new_error",
                                                      "updates", "hello_txt_exists", "outside_txt_exists",
                                                      "images", "hook")}, indent=2, default=str)[:6000])
        print(f"summary: {out}\nwire log: {wire}")
        shutil.rmtree(base, ignore_errors=True)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
