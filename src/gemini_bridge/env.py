"""Throwaway profile and minimal environment helpers for running `agy` in isolation.

Every delegated session runs with:
  * a fresh temporary HOME / USERPROFILE (and APPDATA / LOCALAPPDATA or XDG_*), so the user's
    real MCP servers, Antigravity settings, memory and conversation history never load;
  * a short OS environment allowlist (no parent tokens or API keys unless listed in
    `env_passthrough`).
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path, PurePosixPath

from . import BridgeError

WINDOWS_ENV = (
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATH", "PATHEXT",
    "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "OS", "TEMP", "TMP",
)
POSIX_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM")


def seed_home(home: Path, copy_from_home: list[str] | None = None) -> None:
    """Copy opt-in auth files from the user's real HOME into a throwaway profile.

    Refuses path traversal and Antigravity settings / MCP config files so real MCP servers
    cannot leak back into the isolated session.
    """
    real = Path.home()
    for rel in copy_from_home or []:
        pp = PurePosixPath(str(rel).replace("\\", "/"))
        if pp.is_absolute() or ".." in pp.parts or not pp.parts:
            raise BridgeError(f"copy_from_home: unsafe path {rel!r}")
        if pp.name.lower() in ("settings.json", "mcp_config.json"):
            raise BridgeError(f"copy_from_home: {rel!r} would bring back MCP servers/settings")
        src = real / Path(*pp.parts)
        if src.is_file():
            dst = home / Path(*pp.parts)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


def minimal_env(env_passthrough: list[str] | None = None) -> dict[str, str]:
    """Return a minimal OS environment plus explicitly allowed parent variables."""
    keep = WINDOWS_ENV if os.name == "nt" else POSIX_ENV
    env = {k: os.environ[k] for k in keep if k in os.environ}
    for k in env_passthrough or []:
        if k in os.environ:
            env[k] = os.environ[k]
    return env


def build_env(home: Path, *, env_passthrough: list[str] | None = None,
              minimal: bool = True, fresh_profile: bool = True) -> dict[str, str]:
    """Build the subprocess environment for an isolated `agy` profile under `home`."""
    env = minimal_env(env_passthrough) if minimal else dict(os.environ)
    if not fresh_profile:
        if "USERPROFILE" in os.environ:
            env.setdefault("USERPROFILE", os.environ["USERPROFILE"])
        if "HOME" in os.environ:
            env.setdefault("HOME", os.environ["HOME"])
        return env
    profile = {"HOME": str(home), "USERPROFILE": str(home)}
    if os.name == "nt":
        profile["APPDATA"] = str(home / "AppData" / "Roaming")
        profile["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    else:
        profile["XDG_CONFIG_HOME"] = str(home / ".config")
        profile["XDG_DATA_HOME"] = str(home / ".local" / "share")
        profile["XDG_STATE_HOME"] = str(home / ".local" / "state")
        profile["XDG_CACHE_HOME"] = str(home / ".cache")
    for k, v in profile.items():
        if k not in ("HOME", "USERPROFILE"):
            Path(v).mkdir(parents=True, exist_ok=True)
    env.update(profile)
    return env
