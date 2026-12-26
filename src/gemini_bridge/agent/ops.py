"""Agent-mode operations shared by the MCP server and the CLI.

    start -> wait (repeat) -> diff / artifacts -> send (feedback) -> apply -> close

Every call is short: the long-running work happens in a detached worker per session
(agent/worker.py); these functions only read and write the session directory.
"""
from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from .. import BridgeError, proc
from ..config import Config
from ..context import Bundle, ContextError, PathPolicy, collect_files, git
from ..lock import LockTimeout, file_lock
from ..profiles import load_profile, render
from ..store import Store
from . import worktree as wt_mod
from .policy import ARTIFACTS_DIR, Policy
from .session import ACTIVE, TERMINAL, Session, SessionStore, pid_fields

EVENT_BUDGET = 24_000          # characters of events returned per wait call
DIFF_BUDGET = 60_000
PID_KEYS = ("agent_pid", "chrome_pid", "serve_pid", "worker_pid")     # the worker last: it owns the rest


# --- shared helpers -------------------------------------------------------------------------------

def _require(cfg: Config) -> dict:
    ag = cfg["agent"]
    if not ag.get("enabled"):
        raise BridgeError('agent mode is disabled in your user config ("agent.enabled": false)')
    return ag


def _session(cfg: Config, session_id: str) -> tuple[Session, dict]:
    s = SessionStore(cfg.state_dir).get(session_id)
    meta = s.read()
    if meta.get("workspace") != str(cfg.workspace):
        raise BridgeError(f"session {session_id!r} belongs to another workspace")
    return s, meta


def _log(cfg: Config, record: dict) -> None:
    try:
        Store(cfg.state_dir).log({"workspace": str(cfg.workspace), **record})
    except Exception:
        pass


def _check_serve(cfg: Config, ag: dict, serve: str) -> None:
    """`serve` runs outside agy, so no hook sees it: hold it to the same rules as a command."""
    # any path outside the workspace will do as the root: relative arguments stay inside it, and
    # absolute ones (the user's own checkout included) do not
    root = SessionStore(cfg.state_dir).worktrees_dir / "serve-check"
    pol = Policy(worktree=str(root), deny_paths=list(cfg["deny_paths"]), allow_hosts=list(ag["allow_hosts"]),
                 allow_commands=list(ag["allow_serve_commands"]), deny_commands=list(ag["deny_commands"]))
    decision, reason = pol.check_command(serve)
    if decision != "allow":
        raise BridgeError(f"serve command refused: {reason}. Allowed patterns are in "
                          "agent.allow_serve_commands (user config)")


def spawn_worker(cfg: Config, s: Session) -> int:
    token = secrets.token_hex(8)
    s.update(worker_token=token, heartbeat_ts=time.time(), worker_pid=None)
    try:
        pid = _popen_worker(cfg, s, token)
    except OSError:
        s.update(heartbeat_ts=None)
        raise
    s.update_as(token, **pid_fields("worker_pid", pid))
    return pid


def _popen_worker(cfg: Config, s: Session, token: str) -> int:
    cmd = [sys.executable, "-m", "gemini_bridge.agent.worker", str(cfg.state_dir), s.id, token]
    log = open(s.dir / "worker.log", "ab")
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": log, "stderr": subprocess.STDOUT,
                    "cwd": str(s.dir), "close_fds": True}
    try:
        if os.name == "nt":
            base = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:   # outlive the MCP client's job object when it allows breakaway
                p = subprocess.Popen(cmd, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
            except OSError:
                p = subprocess.Popen(cmd, creationflags=base, **kwargs)
        else:
            p = subprocess.Popen(cmd, start_new_session=True, **kwargs)
    finally:
        log.close()
    return p.pid


def _changed_count(meta: dict) -> int | None:
    try:
        wt = wt_mod.Worktree.from_dict(meta["worktree"])
        out = git(wt.cwd, "status", "--porcelain", "--untracked-files=all", "--", ".")
    except (KeyError, ContextError, TypeError):
        return None
    skip = (*wt.links, ARTIFACTS_DIR)
    n = 0
    for line in out.decode("utf-8", errors="replace").splitlines():
        path = line[3:].strip().strip('"')
        if not any(path == x or path.startswith(x + "/") or f"/{x}/" in f"/{path}" for x in skip):
            n += 1
    return n


def _summary(s: Session, meta: dict) -> dict:
    state = s.effective_state(meta)
    out = {"session_id": s.id, "state": state, "profile": meta.get("profile"),
           "title": meta.get("title"), "task": (meta.get("task") or "")[:300],
           "branch": meta.get("branch"), "base": (meta.get("base_sha") or "")[:12],
           "worktree": meta.get("worktree", {}).get("path"), "turns": meta.get("turns", 0),
           "denied_count": meta.get("denied_count", 0), "files_changed": _changed_count(meta),
           "worker_running": s.worker_alive(meta), "created": meta.get("created"),
           "updated": meta.get("updated")}
    for k in ("report", "report_error", "error", "applied", "url", "usage"):
        if meta.get(k):
            out[k] = meta[k]
    if state == "orphaned":
        out["error"] = out.get("error") or "the worker stopped unexpectedly; see worker.log in the session dir"
    return out


def _condense(events: list[dict]) -> tuple[list[dict], int]:
    keep: list[dict] = []
    used = 0
    for e in reversed(events):
        e = {k: v for k, v in e.items() if v not in (None, [], "") and k not in ("trace",)}
        if e.get("type") == "message" and len(e.get("text", "")) > 6000:
            e["text"] = e["text"][:6000] + " …(truncated; full text in the report or get_events)"
        n = len(json.dumps(e, ensure_ascii=False))
        if keep and used + n > EVENT_BUDGET:
            break
        keep.append(e)
        used += n
    keep.reverse()
    return keep, len(events) - len(keep)


# --- operations -----------------------------------------------------------------------------------

def start(cfg: Config, *, task: str, profile: str | None = None, base: str = "HEAD",
          files: list[str] | None = None, url: str | None = None, serve: str | None = None,
          model: str | None = None) -> dict:
    ag = _require(cfg)
    task = (task or "").strip()
    if not task:
        raise BridgeError("task is empty")
    prof = load_profile(cfg, profile or ag.get("default_profile") or "ui-build")
    if prof.kind != "agent":
        raise BridgeError(f"profile {prof.name!r} is a {prof.kind} profile; agent sessions need an agent profile")
    if url:
        u = urlparse(url)
        hosts = {h.lower().strip("[]") for h in ag["allow_hosts"]}
        if u.scheme not in ("http", "https") or (u.hostname or "").lower().strip("[]") not in hosts:
            raise BridgeError(f"url must be http(s) on an allowed local host ({', '.join(ag['allow_hosts'])})")
    serve = (serve or "").strip() or None
    if serve:
        _check_serve(cfg, ag, serve)
    store = SessionStore(cfg.state_dir)
    policy = PathPolicy(cfg.workspace, cfg["deny_paths"])
    bundle = (collect_files(policy, list(files), ref=None, max_bytes=cfg["max_context_bytes"])
              if files else Bundle(sections={"files": "(none)"}))
    with file_lock(store.root / "start.lock", timeout_s=60):
        active = store.active_count()
        if active >= ag["max_sessions"]:
            return {"status": "BUSY", "error": f"{active} agent sessions are running (max_sessions="
                    f"{ag['max_sessions']}); wait for one, or cancel/close it"}
        s = store.create({"workspace": str(cfg.workspace), "profile": prof.name, "task": task,
                          "base": base or "HEAD", "url": url, "serve": serve, "model": model,
                          "config_file": cfg.config_file})
    try:
        wt = wt_mod.create(cfg.workspace, store.worktrees_dir / s.id, f"gemini/{s.id}",
                           base or "HEAD", ag["link_dirs"])
    except (ContextError, OSError) as e:
        s.update(state="failed", error=str(e))
        raise BridgeError(str(e)) from e
    prompt = render(prof.template, {
        "task": task, "files": bundle.sections["files"],
        "omitted": ("Not included (by policy or because binary): " + "; ".join(bundle.omitted))
        if bundle.omitted else "",
        "url": url or "(none)", "base": wt.base_sha[:12], "artifacts_dir": ARTIFACTS_DIR,
        "report_schema": json.dumps(prof.schema, indent=2) if prof.schema else "(free text)",
    })
    if prof.options.get("browser_first") and prof.options.get("browser", True) and ag.get("browser", True):
        prompt = "/browser " + prompt       # agy expands /browser only at the start of a user prompt
    if len(prompt.encode("utf-8")) > cfg["max_prompt_bytes"]:
        wt_mod.remove(wt)
        s.update(state="failed", error="prompt too large")
        raise BridgeError("the task prompt is over max_prompt_bytes; pass fewer files")
    s.update(worktree=wt.to_dict(), branch=wt.branch, base_sha=wt.base_sha, pending_prompt=prompt)
    spawn_worker(cfg, s)
    _log(cfg, {"op": "agent_start", "session_id": s.id, "profile": prof.name, "task": task[:500],
               "base": wt.base_sha, "files": bundle.files, "url": url, "serve": serve})
    out = {"status": "OK", "session_id": s.id, "state": "starting", "profile": prof.name,
           "branch": wt.branch, "base": wt.base_sha[:12], "worktree": str(wt.cwd),
           "files_sent": bundle.files, "files_omitted": bundle.omitted, "linked_dirs": wt.links,
           "next": "call agent_wait(session_id) until state is idle, then agent_diff / agent_artifacts"}
    if (cfg.workspace / ".agents").is_dir():
        out["notice"] = ("this repository has an .agents/ folder; its rules and skills load into the "
                         "session (tool calls are still gated by the bridge policy)")
    return out


def status(cfg: Config, session_id: str) -> dict:
    s, meta = _session(cfg, session_id)
    return {"status": "OK", **_summary(s, meta), "last_seq": s.last_seq()}


def wait(cfg: Config, session_id: str, since: int = 0, timeout_s: float | None = None) -> dict:
    ag = cfg["agent"]
    s, meta = _session(cfg, session_id)
    cap = float(ag["wait_cap_s"])
    limit = min(float(timeout_s), cap) if timeout_s else cap
    t0 = time.monotonic()
    since = int(since or 0)
    while True:
        meta = s.read()
        state = s.effective_state(meta)
        events = s.read_events(since)
        # the state says when the work is done; turn_end is written just before it changes
        settled = state not in ("starting", "working")
        if settled or any(e.get("type") in ("error", "violation") for e in events) \
                or time.monotonic() - t0 >= limit:
            break
        time.sleep(0.5)
    kept, dropped = _condense(events)
    out = {"status": "OK", **_summary(s, meta), "events": kept,
           "next_since": events[-1]["seq"] if events else since,
           "waited_s": round(time.monotonic() - t0, 1)}
    if dropped:
        out["events_omitted"] = dropped
    if out["state"] in ("starting", "working"):
        out["hint"] = "still working; call agent_wait again with since=next_since"
    return out


def send(cfg: Config, session_id: str, message: str) -> dict:
    _require(cfg)
    s, meta = _session(cfg, session_id)
    message = (message or "").strip()
    if not message:
        raise BridgeError("message is empty")
    try:
        # under the lock a worker is either listening or completely gone, never half-way out
        with s.inbox_lock():
            meta = s.read()
            state = s.effective_state(meta)
            if state in TERMINAL or state in ("closing",):
                raise BridgeError(f"session is {state}; start a new one")
            resumed = not s.worker_alive(meta)
            if resumed and not meta.get("worktree"):
                raise BridgeError("session has no worktree")
            if resumed:
                _kill_recorded(s, meta)          # what a crashed worker left behind, e.g. on the serve port
            s.post("message", text=message)
            s.update(state="working")  # so agent_wait does not return before the worker picks it up
            if resumed:
                spawn_worker(cfg, s)
    except LockTimeout as e:
        raise BridgeError(f"the session's worker is busy shutting down; try again ({e})") from e
    _log(cfg, {"op": "agent_send", "session_id": s.id, "message": message[:500]})
    return {"status": "OK", "session_id": s.id, "queued": True, "worker_restarted": resumed,
            "next": "call agent_wait(session_id, since=<last next_since>)"}


def diff(cfg: Config, session_id: str, full: bool = False) -> dict:
    s, meta = _session(cfg, session_id)
    wt = wt_mod.Worktree.from_dict(meta["worktree"])
    if not Path(wt.path).exists():
        raise BridgeError("the session's worktree no longer exists")
    b = wt_mod.diff(wt, cfg["deny_paths"], cfg["max_context_bytes"] * 4, include_files=full)
    hidden = (*wt.links, ARTIFACTS_DIR)
    omitted = [o for o in b.omitted if not any(o.startswith(h) or f"/{h}/" in o for h in hidden)]
    if not b.files:
        return {"status": "NO_CHANGES", "session_id": s.id, "files_omitted": omitted}
    text = b.sections["diff"]
    out = {"status": "OK", "session_id": s.id, "base": wt.base_sha[:12], "branch": wt.branch,
           "files": b.files, "files_omitted": omitted,
           "stat": wt_mod.patch_stat(Path(wt.repo_top), wt_mod.make_patch(wt)).strip(),
           "diff": text[:DIFF_BUDGET]}
    if len(text) > DIFF_BUDGET:
        out["diff_truncated"] = f"{len(text) - DIFF_BUDGET} more characters; read files in {wt.cwd}"
    if full:
        out["files_after"] = b.sections["files"][:DIFF_BUDGET]
    return out


def artifacts(cfg: Config, session_id: str) -> dict:
    s, meta = _session(cfg, session_id)
    items = []
    if s.artifacts.exists():
        for p in sorted(s.artifacts.iterdir()):
            if p.is_file():
                items.append({"name": p.name, "path": str(p), "bytes": p.stat().st_size})
    return {"status": "OK", "session_id": s.id, "artifacts": items,
            "note": "image paths can be opened with your file-reading tool to view screenshots"}


def apply(cfg: Config, session_id: str, three_way: bool = False) -> dict:
    s, meta = _session(cfg, session_id)
    state = s.effective_state(meta)
    if state in ("starting", "working"):
        raise BridgeError("the session is still working; wait until it is idle (or cancel it) first")
    wt = wt_mod.Worktree.from_dict(meta["worktree"])
    if not Path(wt.path).exists():
        raise BridgeError("the session's worktree no longer exists")
    top = Path(wt.repo_top)
    patch, links = wt_mod.make_checked_patch(wt)
    files = wt_mod.patch_files(top, patch)
    if not files and not links:
        return {"status": "NO_CHANGES", "session_id": s.id}
    policy = PathPolicy(top, cfg["deny_paths"])
    bad = [f for f in files if policy.denied(f)]
    if bad:
        return {"status": "REJECTED", "error": f"patch touches denied paths: {', '.join(bad[:5])}"}
    if links:
        return {"status": "REJECTED", "error": "patch adds or changes symlinks or submodules, which can point "
                f"outside the project: {', '.join(links[:5])}"}
    ok, msg = wt_mod.apply(top, patch, three_way=three_way)
    (s.dir / "last-apply.patch").write_bytes(patch)
    if ok:
        s.update(applied={"files": files, "three_way": three_way, "ts": time.time()})
    _log(cfg, {"op": "agent_apply", "session_id": s.id, "files": files, "ok": ok, "three_way": three_way})
    return {"status": "OK" if ok else "CONFLICT", "session_id": s.id, "message": msg, "files": files,
            "patch": str(s.dir / "last-apply.patch")}


def _kill_recorded(s: Session, meta: dict) -> None:
    """Kill every process the session's meta still names and wait until they are gone. A worker that
    shut down properly has cleared them all."""
    if not (meta.get("heartbeat_ts") or any(meta.get(k) for k in PID_KEYS)):
        return
    # after a crash the pids are old: never kill a stranger that has got one of them since
    procs = [(int(meta[k]), meta.get(f"{k}_started")) for k in PID_KEYS if meta.get(k)]
    killed = [p for p in procs if proc.pid_alive(*p)]
    for pid, _ in killed:
        try:
            proc.kill_tree(pid)
        except Exception:
            pass
    t0 = time.monotonic()
    while time.monotonic() - t0 < 5 and any(proc.pid_alive(*p) for p in killed):
        time.sleep(0.05)
    s.update(heartbeat_ts=None, **dict.fromkeys(PID_KEYS))


def _stop_worker(s: Session, kind: str, wait_s: float = 15) -> None:
    meta = s.read()
    if s.worker_alive(meta):
        s.post(kind)
        t0 = time.monotonic()
        while time.monotonic() - t0 < wait_s:
            time.sleep(0.5)
            if not s.worker_alive():
                break
    _kill_recorded(s, s.read())


def cancel(cfg: Config, session_id: str) -> dict:
    s, meta = _session(cfg, session_id)
    if s.effective_state(meta) in TERMINAL:
        return {"status": "OK", "session_id": s.id, "state": meta.get("state")}
    _stop_worker(s, "cancel")
    meta = s.read()
    if meta.get("state") not in TERMINAL:
        meta = s.update(state="cancelled")
    _log(cfg, {"op": "agent_cancel", "session_id": s.id})
    return {"status": "OK", "session_id": s.id, "state": meta.get("state"),
            "note": "the worktree is kept; agent_diff / agent_apply still work, agent_close removes it"}


def close(cfg: Config, session_id: str, keep_branch: bool = False) -> dict:
    s, meta = _session(cfg, session_id)
    _stop_worker(s, "close")
    meta = s.read()
    commit = None
    if meta.get("worktree"):
        wt = wt_mod.Worktree.from_dict(meta["worktree"])
        if Path(wt.path).exists():
            if keep_branch:
                commit = wt_mod.commit_all(wt, f"gemini-bridge {s.id}: {(meta.get('task') or '')[:60]}")
            wt_mod.remove(wt, keep_branch=keep_branch)
    s.update(state="closed", closed_keep_branch=keep_branch)
    _log(cfg, {"op": "agent_close", "session_id": s.id, "keep_branch": keep_branch, "commit": commit})
    out = {"status": "OK", "session_id": s.id, "state": "closed"}
    if keep_branch:
        out["branch"] = meta.get("branch")
        out["commit"] = commit
    return out


def list_sessions(cfg: Config, all_workspaces: bool = False) -> dict:
    out = []
    for s in SessionStore(cfg.state_dir).all():
        try:
            meta = s.read()
        except BridgeError:
            continue
        if not all_workspaces and meta.get("workspace") != str(cfg.workspace):
            continue
        out.append({"session_id": s.id, "state": s.effective_state(meta), "profile": meta.get("profile"),
                    "title": meta.get("title"), "task": (meta.get("task") or "")[:100],
                    "created": meta.get("created"), "turns": meta.get("turns", 0)})
    return {"status": "OK", "sessions": out,
            "active": sum(1 for x in out if x["state"] in ACTIVE)}
