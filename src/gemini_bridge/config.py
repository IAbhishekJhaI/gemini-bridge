"""Layered configuration.

    built-in defaults  <-  user config file  <-  project file (safe keys only)

The user file (``%APPDATA%/gemini-bridge/config.json`` or ``~/.config/gemini-bridge/config.json``,
or ``$GEMINI_BRIDGE_CONFIG``) may set anything. A project file (``<workspace>/.gemini-bridge.json``)
comes from the repository being worked on, which may be untrusted, so it can only add to
``deny_paths``: it can never change which program runs, its environment, or any agent policy.
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from . import BridgeError

APP = "gemini-bridge"
PROJECT_FILE = ".gemini-bridge.json"

AGENT_DEFAULTS = {
    "enabled": True,                  # user config may set false to disable agent tools
    "command": ["agy"],
    "default_profile": "ui-build",
    "model": "gemini-4-neon-high",
    "effort": "high",
    "max_sessions": 2,
    "session_timeout_s": 3600,
    "turn_timeout_s": 900,
    "wait_cap_s": 120,
    "sandbox_flag": True,
    "env_passthrough": [],
    "copy_from_home": [],
    # argv patterns, token by token; a trailing "*" token matches any remaining arguments.
    # Whatever the pattern, path-like arguments must resolve inside the worktree (agent/policy.py).
    "allow_commands": [
        "npm run *", "npm test", "npm test *", "npx vitest *", "npx tsc *", "npx eslint *",
        "npx prettier *", "npx playwright test *", "pnpm run *", "pnpm test", "pnpm test *",
        "yarn run *", "yarn test", "yarn test *", "pytest", "pytest *", "python -m pytest *",
        "git status", "git status *", "git diff", "git diff *", "git log", "git log *",
        "git show *", "git add *", "git ls-files", "git ls-files *", "git grep *",
        "ls", "ls *", "dir", "dir *", "Get-ChildItem", "Get-ChildItem *", "Get-Content *", "cat *",
        "type *", "rg *", "node --check *", "node --version", "npm --version",
    ],
    "deny_commands": [
        "git push", "git push *", "git remote *", "git config *", "git worktree *",
        "git checkout *", "git switch *", "git reset *", "git rebase *", "git merge *",
        "npm install *", "npm install", "npm ci", "npm ci *", "npm publish *",
    ],
    # `serve` of agent_start: checked like allow_commands, but Gemini itself cannot run these
    "allow_serve_commands": [
        "npm run *", "npm start", "npm start *", "pnpm run *", "pnpm dev", "pnpm dev *",
        "pnpm start", "pnpm start *", "yarn run *", "yarn dev", "yarn dev *", "yarn start",
        "yarn start *", "bun run *", "npx vite", "npx vite *", "npx next dev", "npx next dev *",
        "python -m http.server", "python -m http.server *", "python3 -m http.server",
        "python3 -m http.server *", "python manage.py runserver", "python manage.py runserver *",
        "flask run", "flask run *", "uvicorn *",
    ],
    "allow_hosts": ["localhost", "127.0.0.1", "[::1]"],
    "link_dirs": ["node_modules"],    # shared from the main workspace into worktrees
    "mcp_servers": [],                # ACP mcpServers entries the bridge passes to every session
    "browser": True,                  # allow agy's browser agent (navigation limited to allow_hosts)
    "browser_executable": None,       # Chrome path; None = auto-detect
    "browser_headless": True,
    "allow_web_search": False,
    "allow_subagents": False,
    "idle_timeout_s": 900,            # worker exits after this long idle; agent_send resumes it
    "strict": True,                   # cancel a session when a tool ran without a permission check
    "serve_ready_timeout_s": 90,
}

DEFAULTS = {
    "max_context_bytes": 400_000,
    "max_prompt_bytes": 500_000,
    "deny_paths": [
        ".git", ".env*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
        "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc",
        ".git-credentials", "*.kdbx", "credentials.json", "secrets.*", ".aws", ".ssh", ".gnupg",
    ],
    "state_dir": None,
    "agent": {},
}

# Keys a project file may set. Lists are appended (can only add restrictions).
PROJECT_KEYS = {"deny_paths"}
APPEND_KEYS = {"deny_paths"}


def config_dir() -> Path:
    if v := os.environ.get("GEMINI_BRIDGE_CONFIG_DIR"):
        return Path(v)
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / APP
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / APP


def default_state_dir() -> Path:
    if v := os.environ.get("GEMINI_BRIDGE_STATE_DIR"):
        return Path(v)
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / APP


def user_config_path() -> Path:
    v = os.environ.get("GEMINI_BRIDGE_CONFIG")
    return Path(v) if v else config_dir() / "config.json"


def _read_json(p: Path) -> dict:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise BridgeError(f"{p}: invalid JSON ({e})") from e
    if not isinstance(data, dict):
        raise BridgeError(f"{p}: top level must be an object")
    return data


@dataclass
class Config:
    raw: dict
    workspace: Path
    sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    config_file: str | None = None       # the user config file that was read, if any

    @property
    def state_dir(self) -> Path:
        v = self.raw.get("state_dir")
        return Path(v).expanduser() if v else default_state_dir()

    def __getitem__(self, key: str):
        return self.raw[key]


def _merge_user(base: dict, user: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in user.items():
        if k == "agent":
            if not isinstance(v, dict):
                raise BridgeError("'agent' must be an object")
            out["agent"] = {**out.get("agent", {}), **v}
        elif k == "deny_paths" and not isinstance(v, list):
            raise BridgeError("'deny_paths' must be a list")
        elif k in DEFAULTS:
            out[k] = v
    return out


def _merge_project(cfg: dict, proj: dict, warnings: list[str]) -> dict:
    out = copy.deepcopy(cfg)
    for k, v in proj.items():
        if k not in PROJECT_KEYS:
            warnings.append(f"{PROJECT_FILE}: ignored key {k!r} (only allowed in the user config)")
            continue
        if k in APPEND_KEYS and isinstance(v, list):
            out[k] = [*out.get(k, []), *[str(x) for x in v]]
    return out


def _finish(raw: dict) -> dict:
    for k in ("max_context_bytes", "max_prompt_bytes"):
        raw[k] = int(raw[k])
    ag = {**AGENT_DEFAULTS, **(raw.get("agent") or {})}
    if isinstance(ag["command"], str):
        ag["command"] = [ag["command"]]
    if not ag["command"] or not all(isinstance(c, str) for c in ag["command"]):
        raise BridgeError("agent: 'command' must be a non-empty list of strings")
    for k in ("allow_commands", "deny_commands", "allow_serve_commands", "allow_hosts", "link_dirs", "mcp_servers",
              "env_passthrough", "copy_from_home"):
        if not isinstance(ag[k], list):
            raise BridgeError(f"agent: {k!r} must be a list")
    for k in ("max_sessions", "session_timeout_s", "turn_timeout_s", "wait_cap_s", "serve_ready_timeout_s",
              "idle_timeout_s"):
        ag[k] = int(ag[k])
    ag["enabled"] = bool(ag["enabled"])
    raw["agent"] = ag
    return raw


def load(workspace: Path | str | None = None, config_file: Path | str | None = None) -> Config:
    ws = Path(workspace or os.getcwd()).resolve()
    sources, warnings = ["built-in defaults"], []
    raw = copy.deepcopy(DEFAULTS)
    up = Path(config_file) if config_file else user_config_path()
    used = None
    if up.is_file():
        raw = _merge_user(raw, _read_json(up))
        sources.append(str(up))
        used = str(up.resolve())
    pp = ws / PROJECT_FILE
    if pp.is_file():
        raw = _merge_project(raw, _read_json(pp), warnings)
        sources.append(str(pp))
    return Config(_finish(raw), ws, sources, warnings, used)
