"""On-disk state of agent sessions. Files are the only channel between the MCP server / CLI and
the detached worker that owns the agy process, so everything survives restarts of either side.

    <state_dir>/agent/sessions/<id>/
        meta.json        session metadata + state machine (atomic writes, guarded by meta.lock)
        events.jsonl     condensed event stream, one JSON object per line, with a growing `seq`
        inbox/           follow-up messages and control requests for the worker (one file each);
                         inbox.lock makes "is the worker still listening?" and posting one step
        artifacts/       screenshots and other files harvested from the session
        home/            the throwaway profile agy runs under
        *.log            wire log, agy stderr, dev-server output
    <state_dir>/agent/worktrees/<id>/   the git worktree the session works in

States:  starting -> working <-> idle        terminal: failed | cancelled | timed_out | closed
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import time
from pathlib import Path

from .. import BridgeError, proc
from ..lock import file_lock
from ..store import atomic_write_json, new_id, now_iso, retry_busy, safe_id

ACTIVE = ("starting", "working", "idle")
TERMINAL = ("failed", "cancelled", "timed_out", "closed")
HEARTBEAT_STALE_S = 30


def pid_fields(key: str, pid: int) -> dict:
    """meta fields that identify a process even after its pid has been reused."""
    return {key: pid, f"{key}_started": proc.start_time(pid)}


class Session:
    def __init__(self, root: Path, session_id: str):
        self.id = safe_id(session_id, "session_id")
        self.dir = root / "sessions" / self.id
        self.meta_path = self.dir / "meta.json"
        self.events_path = self.dir / "events.jsonl"
        self.inbox = self.dir / "inbox"
        self.artifacts = self.dir / "artifacts"
        self.home = self.dir / "home"

    # --- meta -------------------------------------------------------------------
    def exists(self) -> bool:
        return self.meta_path.is_file()

    def read(self) -> dict:
        try:
            return json.loads(retry_busy(lambda: self.meta_path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            raise BridgeError(f"unknown session {self.id!r}") from None

    def update(self, **fields) -> dict:
        return self._update(None, fields)

    def update_as(self, token: str | None, **fields) -> dict:
        """update(), skipped when another worker has taken the session over since."""
        return self._update((token,), fields)

    def _update(self, owner: tuple | None, fields: dict) -> dict:
        with file_lock(self.dir / "meta.lock", timeout_s=30):
            meta = self.read()
            if owner is not None and meta.get("worker_token") != owner[0]:
                return meta
            meta.update(fields)
            meta["updated"] = now_iso()
            atomic_write_json(self.meta_path, meta)
            return meta

    def worker_alive(self, meta: dict | None = None) -> bool:
        meta = meta or self.read()
        hb, pid = meta.get("heartbeat_ts"), meta.get("worker_pid")
        if not hb or (time.time() - float(hb)) >= HEARTBEAT_STALE_S:
            return False
        # a worker that was killed, or could not write its goodbye, leaves a fresh heartbeat behind
        return not pid or proc.pid_alive(int(pid), meta.get("worker_pid_started"))

    def effective_state(self, meta: dict | None = None) -> str:
        meta = meta or self.read()
        st = meta.get("state", "failed")
        if st in ("starting", "working") and not self.worker_alive(meta):
            # starting gets a grace period before the first heartbeat lands
            if st == "starting" and time.time() - float(meta.get("created_ts", 0)) < HEARTBEAT_STALE_S:
                return st
            return "orphaned"
        return st

    # --- events -----------------------------------------------------------------
    def last_seq(self) -> int:
        if not self.events_path.exists():
            return 0
        last = 0
        with open(self.events_path, encoding="utf-8") as f:
            for line in f:
                try:
                    last = int(json.loads(line).get("seq", last))
                except (json.JSONDecodeError, ValueError, AttributeError):
                    continue
        return last

    def read_events(self, since: int = 0) -> list[dict]:
        if not self.events_path.exists():
            return []
        out = []
        with open(self.events_path, encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(e, dict) and int(e.get("seq", 0)) > since:
                    out.append(e)
        return out

    # --- inbox ------------------------------------------------------------------
    def inbox_lock(self):
        """Held by agent_send while it posts, and by the worker from its last look at the inbox until
        it has fully shut down. Not reentrant."""
        return file_lock(self.dir / "inbox.lock", timeout_s=90, poll_s=0.05)

    def has_mail(self) -> bool:
        return self.inbox.exists() and any(self.inbox.glob("*.json"))

    def post(self, kind: str, **body) -> Path:
        """Queue a message for the worker: kind is 'message', 'cancel' or 'close'."""
        self.inbox.mkdir(parents=True, exist_ok=True)
        name = f"{time.time_ns():020d}-{secrets.token_hex(3)}.json"
        p = self.inbox / name
        atomic_write_json(p, {"kind": kind, "ts": now_iso(), **body})
        return p

    def take_inbox(self) -> list[dict]:
        if not self.inbox.exists():
            return []
        out = []
        for p in sorted(self.inbox.glob("*.json")):
            try:
                text = retry_busy(lambda: p.read_text(encoding="utf-8"))
                retry_busy(p.unlink)
            except OSError:
                continue            # still there: picked up on the next poll, never delivered twice
            try:
                out.append(json.loads(text))
            except json.JSONDecodeError:
                pass
        return out


class EventWriter:
    """Single writer of events.jsonl (the worker). Appends are line-buffered and fsynced."""

    def __init__(self, session: Session):
        self.s = session
        self.seq = session.last_seq()
        self._lock = threading.Lock()

    def emit(self, type_: str, **fields) -> dict:
        with self._lock:
            self.seq += 1
            ev = {"seq": self.seq, "ts": now_iso(), "type": type_, **fields}
            self.s.dir.mkdir(parents=True, exist_ok=True)
            with open(self.s.events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return ev


class SessionStore:
    def __init__(self, state_dir: Path):
        self.root = state_dir / "agent"
        self.sessions_dir = self.root / "sessions"
        self.worktrees_dir = self.root / "worktrees"

    def get(self, session_id: str) -> Session:
        s = Session(self.root, session_id)
        if not s.exists():
            raise BridgeError(f"unknown session {session_id!r}")
        return s

    def create(self, meta: dict) -> Session:
        sid = new_id("a")
        s = Session(self.root, sid)
        for d in (s.dir, s.inbox, s.artifacts, s.home):
            d.mkdir(parents=True, exist_ok=True)
        now = now_iso()
        atomic_write_json(s.meta_path, {"session_id": sid, "created": now, "updated": now,
                                        "created_ts": time.time(), "state": "starting", **meta})
        return s

    def all(self) -> list[Session]:
        if not self.sessions_dir.exists():
            return []
        return [Session(self.root, p.name) for p in sorted(self.sessions_dir.iterdir())
                if (p / "meta.json").is_file()]

    def active_count(self, workspace: str | None = None) -> int:
        n = 0
        for s in self.all():
            try:
                meta = s.read()
            except BridgeError:
                continue
            if workspace and meta.get("workspace") != workspace:
                continue
            if s.effective_state(meta) in ("starting", "working") or (
                    meta.get("state") == "idle" and s.worker_alive(meta)):
                n += 1
        return n
