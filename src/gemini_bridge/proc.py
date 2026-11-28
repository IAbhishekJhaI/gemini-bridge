"""Run a subprocess with stdin, a hard timeout, and a whole-process-tree kill."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass


@dataclass
class ProcResult:
    returncode: int | None
    stdout: str
    stderr: str
    exec_ms: int
    timed_out: bool
    pid: int | None = None


def kill_tree(pid: int) -> None:
    if os.name == "nt":
        # stdin=DEVNULL: never inherit an MCP stdio pipe
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                       stdin=subprocess.DEVNULL, check=False, timeout=30)
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def run(cmd: list[str], *, stdin: str = "", cwd: str | None = None,
        env: dict | None = None, timeout_s: float = 600) -> ProcResult:
    """The child gets its own process group so a timeout kills it and everything it spawned."""
    kwargs: dict = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    start = time.monotonic()
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=cwd, env=env, text=True,
                         encoding="utf-8", errors="replace", **kwargs)
    timed_out = False
    try:
        out, err = p.communicate(stdin, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(p.pid)
        try:
            out, err = p.communicate(timeout=10)
        except subprocess.TimeoutExpired:   # a grandchild still holds the pipes
            for s in (p.stdout, p.stderr):
                try:
                    s.close()
                except OSError:
                    pass
            out, err = "", "pipes abandoned after kill"
    except BaseException:
        kill_tree(p.pid)
        raise
    return ProcResult(p.returncode, out or "", err or "",
                      int((time.monotonic() - start) * 1000), timed_out, p.pid)
