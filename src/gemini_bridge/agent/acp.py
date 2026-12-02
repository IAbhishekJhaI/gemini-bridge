"""Minimal Agent Client Protocol (ACP) client: JSON-RPC 2.0 over a subprocess's stdio.

One reader thread parses the agent's stdout line by line and routes each message:
  * responses        -> wake the caller waiting in `request()`
  * requests         -> `on_request(method, params)`; its return value (or AcpError) is sent back
  * notifications    -> `on_notification(method, params)`
Standard library only. Writes are serialised with a lock, so handlers may run on the reader thread.
"""
from __future__ import annotations

import json
import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Callable

from .. import proc


class AcpError(Exception):
    def __init__(self, message: str, code: int = -32603, data: Any = None):
        super().__init__(message)
        self.code = code
        self.data = data


class AcpClosed(AcpError):
    pass


def _unsupported(method: str, params: dict) -> Any:
    raise AcpError(f"method not supported: {method}", -32601)


class _Pending:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: AcpError | None = None


class AcpClient:
    def __init__(self, cmd: list[str], *, cwd: str, env: dict,
                 on_request: Callable[[str, dict], Any] | None = None,
                 on_notification: Callable[[str, dict], None] | None = None,
                 stderr_path: Path | None = None, wire_log: Path | None = None):
        self.cmd = cmd
        self.cwd = cwd
        self.env = env
        self.on_request = on_request or _unsupported
        self.on_notification = on_notification or (lambda m, p: None)
        self.stderr_path = stderr_path
        self.wire_log = wire_log
        self._p: subprocess.Popen | None = None
        self._next_id = 0
        self._pending: dict[int, _Pending] = {}
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._closed = threading.Event()
        self._reader: threading.Thread | None = None
        self._stderr_fh = None

    # --- lifecycle --------------------------------------------------------------
    def start(self) -> None:
        kwargs: dict = {}
        if os.name == "nt":
            kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kwargs["start_new_session"] = True
        if self.stderr_path:
            self.stderr_path.parent.mkdir(parents=True, exist_ok=True)
            self._stderr_fh = open(self.stderr_path, "ab")
        self._p = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=self._stderr_fh or subprocess.DEVNULL, cwd=self.cwd,
                                   env=self.env, **kwargs)
        self._reader = threading.Thread(target=self._read_loop, name="acp-reader", daemon=True)
        self._reader.start()

    @property
    def pid(self) -> int | None:
        return self._p.pid if self._p else None

    @property
    def alive(self) -> bool:
        return self._p is not None and self._p.poll() is None and not self._closed.is_set()

    def close(self) -> None:
        if self._p is not None and self._p.poll() is None:
            try:
                self._p.stdin.close()
            except OSError:
                pass
            try:
                self._p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill_tree(self._p.pid)
                try:
                    self._p.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    pass
        self._closed.set()
        self._fail_all(AcpClosed("connection closed"))
        if self._stderr_fh:
            try:
                self._stderr_fh.close()
            except OSError:
                pass

    def kill(self) -> None:
        if self._p is not None and self._p.poll() is None:
            proc.kill_tree(self._p.pid)
        self.close()

    # --- sending ----------------------------------------------------------------
    def _send(self, msg: dict) -> None:
        line = json.dumps(msg, ensure_ascii=False)
        self._log(">", line)
        if self._p is None or self._p.poll() is not None:
            raise AcpClosed("agent process is not running")
        with self._write_lock:
            try:
                self._p.stdin.write((line + "\n").encode("utf-8"))
                self._p.stdin.flush()
            except (OSError, ValueError) as e:
                raise AcpClosed(f"write failed: {e}") from e

    def request(self, method: str, params: dict | None = None, timeout: float | None = None) -> Any:
        with self._lock:
            self._next_id += 1
            rid = self._next_id
            pend = self._pending[rid] = _Pending()
        try:
            self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
            if not pend.event.wait(timeout):
                raise AcpError(f"{method}: no response within {timeout}s", -32000)
        finally:
            with self._lock:
                self._pending.pop(rid, None)
        if pend.error:
            raise pend.error
        return pend.result

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # --- receiving --------------------------------------------------------------
    def _read_loop(self) -> None:
        assert self._p is not None and self._p.stdout is not None
        for raw in self._p.stdout:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            self._log("<", line)
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(msg, dict):
                continue
            try:
                self._dispatch(msg)
            except Exception:       # a bad handler must never kill the reader
                pass
        self._closed.set()
        self._fail_all(AcpClosed("agent process exited"))

    def _dispatch(self, msg: dict) -> None:
        method = msg.get("method")
        if method is None and "id" in msg:
            with self._lock:
                pend = self._pending.get(msg["id"])
            if pend is None:
                return
            if "error" in msg and msg["error"] is not None:
                err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                pend.error = AcpError(str(err.get("message", "error")), int(err.get("code", -32603)),
                                      err.get("data"))
            else:
                pend.result = msg.get("result")
            pend.event.set()
            return
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if "id" in msg:
            try:
                result = self.on_request(method, params)
                reply = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
            except AcpError as e:
                reply = {"jsonrpc": "2.0", "id": msg["id"],
                         "error": {"code": e.code, "message": str(e)}}
            except Exception as e:  # noqa: BLE001 - report, never crash the reader
                reply = {"jsonrpc": "2.0", "id": msg["id"],
                         "error": {"code": -32603, "message": f"client error: {e}"}}
            try:
                self._send(reply)
            except AcpClosed:
                pass
        else:
            self.on_notification(method, params)

    def _fail_all(self, err: AcpError) -> None:
        with self._lock:
            pend = list(self._pending.values())
        for p in pend:
            if not p.event.is_set():
                p.error = err
                p.event.set()

    def _log(self, direction: str, line: str) -> None:
        if not self.wire_log:
            return
        try:
            with open(self.wire_log, "a", encoding="utf-8") as f:
                f.write(f"{direction} {line}\n")
        except OSError:
            pass
