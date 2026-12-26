"""Stand-in for `agy acp` so the agent-mode tests run anywhere, without Gemini.

Speaks ACP JSON-RPC on stdio like agy 1.5.20 and, like agy, runs the PreToolUse hooks it finds in
$HOME/.gemini/config/hooks.json before every tool step (a "deny" blocks the step). run_command also
asks the client through session/request_permission after the hook allows it, as agy does.

Markers in the prompt text choose what the fake agent does, in order:
    FAKE_WRITE=<rel path>:<content>   write a file (path relative to the session cwd)
    FAKE_CMD=<command, _ for spaces>  run_command (nothing is executed)
    FAKE_SHOT                         write .gemini-bridge-artifacts/shot.png
    FAKE_NOHOOK=<rel path>            write a file WITHOUT consulting the hook (an unpoliced step)
    FAKE_SLEEP                        work for up to 60 s, stopping early on session/cancel
    FAKE_NOREPORT                     end without a report (until asked for "only the report")
    FAKE_ERROR                        fail the prompt with a JSON-RPC error
Otherwise the final message carries a valid report for the profile (ui-test or build/agent).
"""
import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

OUT_LOCK = threading.Lock()
PENDING = {}
NEXT_ID = [1000]
SESSIONS = {}
CANCEL = threading.Event()

BUILD_REPORT = {"summary": "done", "files_changed": [], "commands_run": [], "how_to_verify": ["look"],
                "screenshots": [], "open_issues": []}
TEST_REPORT = {"verdict": "pass", "summary": "looks fine", "findings": [], "coverage": ["home"],
               "screenshots": [], "blockers": []}


def send(msg):
    with OUT_LOCK:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def notify(sid, update):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": update}})


def ask_client(method, params, timeout=30):
    NEXT_ID[0] += 1
    rid = NEXT_ID[0]
    ev = threading.Event()
    PENDING[rid] = [ev, None]
    send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
    ev.wait(timeout)
    return PENDING.pop(rid)[1]


def run_hook(cwd, name, args, tid):
    home = os.environ.get("HOME") or os.environ.get("USERPROFILE") or ""
    hooks = Path(home) / ".gemini" / "config" / "hooks.json"
    if not hooks.exists():
        return "allow", ""
    cfg = json.loads(hooks.read_text(encoding="utf-8"))
    for hook in cfg.values():
        for group in hook.get("PreToolUse", []):
            m = group.get("matcher", "*")
            if m not in ("*", "") and not re.fullmatch(m, name):
                continue
            for h in group.get("hooks", []):
                payload = json.dumps({"toolCall": {"id": tid, "name": name, "args": args},
                                      "cwd": str(cwd), "hookEventName": "PreToolUse"})
                r = subprocess.run(h["command"], shell=True, cwd=str(hooks.parent), input=payload.encode(),
                                   capture_output=True, timeout=h.get("timeout", 30))
                try:
                    out = json.loads(r.stdout.decode() or "{}")
                except json.JSONDecodeError:
                    return "deny", "hook output unreadable"
                if out.get("decision") == "deny":
                    return "deny", out.get("reason", "")
    return "allow", ""


def tool(sid, cwd, name, kind, args, title, *, hook=True, action=None):
    tid = f"call_{uuid.uuid4().int % 10**18}"
    notify(sid, {"sessionUpdate": "tool_call", "toolCallId": tid, "title": title, "kind": kind,
                 "status": "pending", "rawInput": args})
    if hook:
        decision, reason = run_hook(cwd, name, args, tid)
        if decision == "deny":
            notify(sid, {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": "failed",
                         "rawOutput": f"tool call denied by pre-tool hook: {reason}"})
            return False
    if name == "run_command":
        res = ask_client("session/request_permission", {"sessionId": sid, "toolCall": {
            "toolCallId": tid, "title": title, "kind": kind, "rawInput": args},
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]})
        chosen = ((res or {}).get("outcome") or {}).get("optionId")
        if chosen != "allow":
            notify(sid, {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": "failed",
                         "rawOutput": "user denied permission"})
            return False
    if action:
        action()
    notify(sid, {"sessionUpdate": "tool_call_update", "toolCallId": tid, "status": "completed",
                 "rawOutput": {"output": "ok", "exit_code": 0} if name == "run_command" else {}})
    return True


def handle_prompt(rid, params):
    sid = params["sessionId"]
    cwd = Path(SESSIONS.get(sid, os.getcwd()))
    text = " ".join(b.get("text", "") for b in params.get("prompt", []) if isinstance(b, dict))
    CANCEL.clear()
    if "FAKE_ERROR" in text:
        send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": "fake failure"}})
        return
    notify(sid, {"sessionUpdate": "session_info_update", "title": "Fake task"})
    for m in re.finditer(r"FAKE_(WRITE|NOHOOK)=(\S+?)(?::(\S+))?(?=\s|$)", text):
        rel, content = m.group(2), m.group(3) or "x"
        target = (cwd / rel)
        args = {"Content": content, "Overwrite": True, "Path": str(target)}

        def do(t=target, c=content):
            t.parent.mkdir(parents=True, exist_ok=True)
            t.write_text(c, encoding="utf-8")
        tool(sid, cwd, "write_file", "edit", args, f"File {target}", hook=m.group(1) == "WRITE", action=do)
    for m in re.finditer(r"FAKE_CMD=(\S+)", text):
        cmd = m.group(1).replace("_", " ")
        tool(sid, cwd, "run_command", "execute", {"CommandLine": cmd}, cmd)
    if "FAKE_SHOT" in text:
        shot = cwd / ".gemini-bridge-artifacts" / "shot.png"

        def do_shot():
            shot.parent.mkdir(parents=True, exist_ok=True)
            shot.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        tool(sid, cwd, "write_file", "edit", {"Content": "png", "Path": str(shot)}, f"File {shot}", action=do_shot)
    stop = "end_turn"
    if "FAKE_SLEEP" in text:
        for _ in range(600):
            if CANCEL.is_set():
                stop = "cancelled"
                break
            time.sleep(0.1)
    if stop == "end_turn":
        notify(sid, {"sessionUpdate": "plan", "entries": [{"content": "do it", "status": "completed",
                                                            "priority": "medium"}]})
        if "FAKE_NOREPORT" in text and "only the report" not in text:
            body = "I did the work but forgot the report."
        else:
            report = TEST_REPORT if '"verdict"' in text else BUILD_REPORT
            body = "All done.\n\n```json\n" + json.dumps(report) + "\n```"
        half = len(body) // 2
        for chunk in (body[:half], body[half:]):
            notify(sid, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": chunk}})
    send({"jsonrpc": "2.0", "id": rid, "result": {"stopReason": stop}})


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method is None:                       # a response to one of our requests
            if rid in PENDING:
                PENDING[rid][1] = msg.get("result")
                PENDING[rid][0].set()
            continue
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {
                "loadSession": True}, "authMethods": []}})
        elif method in ("session/new", "session/load"):
            sid = params.get("sessionId") or str(uuid.uuid4())
            SESSIONS[sid] = params.get("cwd") or os.getcwd()
            if method == "session/load":         # like agy, stream the old conversation again first
                notify(sid, {"sessionUpdate": "tool_call", "toolCallId": "call_replayed", "kind": "edit",
                             "title": "REPLAYED step", "status": "completed", "rawInput": {}})
                notify(sid, {"sessionUpdate": "agent_message_chunk",
                             "content": {"type": "text", "text": "REPLAYED message"}})
            result = {"sessionId": sid, "models": {"availableModels": [{"modelId": "gemini-4-neon-high"},
                                                                        {"modelId": "gemini-4-neon-low"}],
                                                    "currentModelId": "gemini-4-neon-high"}}
            send({"jsonrpc": "2.0", "id": rid, "result": result if method == "session/new" else {}})
        elif method in ("session/set_model", "session/set_config_option", "session/set_mode"):
            send({"jsonrpc": "2.0", "id": rid, "result": {}})
        elif method == "session/prompt":
            threading.Thread(target=handle_prompt, args=(rid, params), daemon=True).start()
        elif method == "session/cancel":
            CANCEL.set()
        elif rid is not None:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no {method}"}})


if __name__ == "__main__":
    main()
