"""A dedicated Chrome for one session's browser agent.

agy's browser agent drives Chrome through its built-in Chrome DevTools MCP server, which attaches
to the Chrome whose user-data dir (under the session's throwaway HOME) holds a DevToolsActivePort
file. The bridge starts that Chrome itself, so the agent never touches the user's real browser:

  * fresh profile (no cookies, logins or extensions of the user's own Chrome)
  * headless by default
  * network limited to loopback: every other host goes to a dead proxy, and DNS for anything
    but the allowed local names fails, so clicking an outbound link cannot reach the internet
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .. import proc

CANDIDATES = {
    "nt": [r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
           r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
           r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe"],
    "darwin": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
    "linux": ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser"],
}


def find_chrome(configured: str | None = None) -> str | None:
    if configured:
        return configured if Path(configured).exists() or shutil.which(configured) else None
    key = "nt" if os.name == "nt" else ("darwin" if sys.platform == "darwin" else "linux")
    for c in CANDIDATES[key]:
        p = os.path.expandvars(c)
        if Path(p).is_file():
            return p
        if found := shutil.which(p):
            return found
    return None


def user_data_dir(home: Path) -> Path:
    """Where Chrome keeps its default profile, relative to a (throwaway) HOME."""
    if os.name == "nt":
        return home / "AppData" / "Local" / "Google" / "Chrome" / "User Data"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Google" / "Chrome"
    return home / ".config" / "google-chrome"


class BrowserHost:
    def __init__(self, exe: str, home: Path, allow_hosts: list[str], headless: bool = True,
                 log: Path | None = None):
        self.exe = exe
        self.udd = user_data_dir(home)
        self.allow_hosts = [h.strip("[]") for h in allow_hosts]
        self.headless = headless
        self.log = log
        self.p: subprocess.Popen | None = None
        self._fh = None

    def args(self) -> list[str]:
        names = [h for h in self.allow_hosts if not h.replace(".", "").isdigit() and ":" not in h]
        rules = "MAP * ~NOTFOUND" + "".join(f", EXCLUDE {h}" for h in names)
        a = [self.exe, f"--user-data-dir={self.udd}", "--remote-debugging-port=0",
             "--no-first-run", "--no-default-browser-check", "--disable-sync",
             "--disable-background-networking", "--disable-component-update",
             "--disable-default-apps", "--disable-extensions",
             "--proxy-server=http://127.0.0.1:9",        # dead proxy for every non-loopback request
             f"--host-resolver-rules={rules}", "--window-size=1366,900"]
        if self.headless:
            a.append("--headless=new")
        return [*a, "about:blank"]

    def start(self, timeout_s: float = 30) -> tuple[bool, str]:
        self.udd.mkdir(parents=True, exist_ok=True)
        port_file = self.udd / "DevToolsActivePort"
        if port_file.exists():
            port_file.unlink()
        kwargs: dict = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        if self.log:
            self._fh = open(self.log, "ab")
        self.p = subprocess.Popen(self.args(), stdin=subprocess.DEVNULL,
                                  stdout=self._fh or subprocess.DEVNULL,
                                  stderr=subprocess.STDOUT if self._fh else subprocess.DEVNULL, **kwargs)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if port_file.exists() and port_file.stat().st_size > 0:
                return True, f"Chrome ready ({port_file.read_text(encoding='utf-8').splitlines()[0]})"
            if self.p.poll() is not None:
                return False, f"Chrome exited with code {self.p.returncode}"
            time.sleep(0.3)
        return False, f"Chrome did not report a debugging port within {timeout_s:.0f}s"

    def stop(self) -> None:
        if self.p is not None and self.p.poll() is None:
            proc.kill_tree(self.p.pid)
        if self._fh:
            try:
                self._fh.close()
            except OSError:
                pass
