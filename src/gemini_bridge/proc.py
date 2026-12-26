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
    """Kill a process the bridge started, with everything it spawned. On POSIX every such process
    leads its own group (start_new_session), so the pid is the group id; a pid that has since been
    reused by an ordinary process is not a group leader and is left alone."""
    if os.name == "nt":
        # stdin=DEVNULL: never inherit an MCP stdio pipe
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True,
                       stdin=subprocess.DEVNULL, check=False, timeout=30)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _win_process(pid: int) -> tuple[bool, int | None]:
    """(running, creation time) of a Windows process; (True, None) if it may not be inspected."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x00100000 | 0x1000, False, pid)            # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() != 87, None                # ERROR_INVALID_PARAMETER: no such pid
    try:
        t = [wintypes.FILETIME() for _ in range(4)]
        created = None
        if k.GetProcessTimes(h, *(ctypes.byref(x) for x in t)):
            created = (t[0].dwHighDateTime << 32) | t[0].dwLowDateTime
        return k.WaitForSingleObject(h, 0) != 0, created          # 0: signalled, i.e. it has exited
    finally:
        k.CloseHandle(h)


def start_time(pid: int) -> int | None:
    """Tells two processes with the same pid apart. Windows reuses pids quickly; None elsewhere, where
    kill_tree only ever hits group leaders."""
    return _win_process(pid)[1] if os.name == "nt" else None


def pid_alive(pid: int, started: int | None = None) -> bool:
    """Whether the process is running. With `started` (from start_time), a reused pid does not count."""
    if os.name == "nt":
        running, created = _win_process(pid)
        return running and (started is None or created is None or created == started)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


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
