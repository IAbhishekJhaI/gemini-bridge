"""agy PreToolUse hook: the bridge's policy gate for every tool step of a delegated session.

Installed by the worker into the session's throwaway profile (~/.gemini/config/hooks.json) as

    "<python>" -m gemini_bridge.agent.hook "<session dir>"

agy sends {"toolCall": {"id", "name", "args"}, ...} on stdin and reads {"decision", "reason"}
from stdout. Every decision is appended to <session dir>/hook.jsonl for the worker to report.
Fails closed: any error, unreadable policy or malformed input is a "deny".
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def _decide(session_dir: Path, payload: dict) -> tuple[str, str, dict]:
    from .policy import Policy
    tc = payload.get("toolCall") or {}
    name = str(tc.get("name") or "")
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    policy = Policy.load(session_dir / "policy.json")
    decision, reason = policy.decide(name, args)
    return decision, reason, {"id": tc.get("id"), "name": name, "args": args}


def _record(session_dir: Path, entry: dict) -> None:
    try:
        from ..lock import file_lock
        line = json.dumps(entry, ensure_ascii=False)
        with file_lock(session_dir / "hook.lock", timeout_s=10, poll_s=0.02):
            with open(session_dir / "hook.jsonl", "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:       # logging must never turn a deny into a crash
        pass


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    decision, reason, call = "deny", "bridge policy hook failed; denying by default", {}
    session_dir = Path(argv[0]) if argv else None
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if session_dir is None:
            raise ValueError("no session directory given")
        decision, reason, call = _decide(session_dir, payload)
    except Exception as e:  # noqa: BLE001 - fail closed
        reason = f"bridge policy hook error ({e.__class__.__name__}); denied"
    if decision not in ("allow", "deny"):
        decision, reason = "deny", f"invalid policy decision {decision!r}"
    if session_dir is not None:
        _record(session_dir, {"ts": time.time(), "decision": decision, "reason": reason, **call})
    sys.stdout.write(json.dumps({"decision": decision, "reason": reason}))
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
