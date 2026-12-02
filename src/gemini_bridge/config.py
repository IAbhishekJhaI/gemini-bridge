"""Layered configuration.

    built-in defaults  <-  user config file  <-  project file (safe keys only)

The user file (``%APPDATA%/gemini-bridge/config.json`` or ``~/.config/gemini-bridge/config.json``,
or ``$GEMINI_BRIDGE_CONFIG``) may set anything. A project file (``<workspace>/.gemini-bridge.json``)
comes from the repository being worked on, which may be untrusted, so it can only choose
defaults and tighten limits: it can never change which program runs, the environment it gets,
or loosen the tool lockdown.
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

# Always denied to the advisor. Config can add rules (extra_deny) but never remove these.
LOCKDOWN_DENY = ("read_file(*)", "write_file(*)", "command(*)", "read_url(*)", "mcp(*)", "unsandboxed(*)")

ADVISOR_DEFAULTS = {
    "adapter": "agy",
    "command": ["agy"],
    "model": "gemini-4-neon-high",
    "effort": "high",
    "timeout_s": 600,
    "kill_grace_s": 30,
    "fresh_profile": True,
    "minimal_env": True,
    "env_passthrough": [],
    "copy_from_home": [],
    "sandbox_flag": True,
}

AGENT_DEFAULTS = {
    "enabled": False,                 # agent tools exist only when the USER config turns them on
    "transport": "acp",               # acp (live per-tool permission) | print (agy rules only)
    "command": ["agy"],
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
    "default_advisor": "gemini",
    "advisors": {"gemini": {}},
    "default_profile": "ask",
    "default_review_profile": "code-review",
    "max_rounds": 10,
    "max_context_bytes": 400_000,
    "max_prompt_bytes": 500_000,
    "lock_timeout_s": 1800,
    "retries": 1,
    "review_include_files": True,
    "deny_paths": [
        ".git", ".env*", "*.pem", "*.key", "*.p12", "*.pfx", "*.keystore", "*.jks",
        "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".netrc", ".npmrc", ".pypirc",
        ".git-credentials", "*.kdbx", "credentials.json", "secrets.*", ".aws", ".ssh", ".gnupg",
    ],
    "extra_deny": [],
    "flag_tools": ["search_web"],
    "log_outputs": True,
    "state_dir": None,
    "agent": {},
}

# Keys a project file may set. Lists are appended (can only add restrictions).
PROJECT_KEYS = {"default_profile", "default_review_profile", "default_advisor", "max_rounds",
                "deny_paths", "extra_deny", "review_include_files"}
APPEND_KEYS = {"deny_paths", "extra_deny"}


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

    def advisor(self, name: str | None = None) -> tuple[str, dict]:
        name = name or self.raw["default_advisor"]
        advisors = self.raw["advisors"]
        if name not in advisors:
            raise BridgeError(f"unknown advisor {name!r} (configured: {', '.join(sorted(advisors))})")
        return name, advisors[name]

    @property
    def advisor_names(self) -> list[str]:
        return sorted(self.raw["advisors"])

    @property
    def state_dir(self) -> Path:
        v = self.raw.get("state_dir")
        return Path(v).expanduser() if v else default_state_dir()

    @property
    def lockdown_deny(self) -> list[str]:
        extra = [r for r in self.raw.get("extra_deny", []) if r not in LOCKDOWN_DENY]
        return [*LOCKDOWN_DENY, *extra]

    def __getitem__(self, key: str):
        return self.raw[key]


def _merge_user(base: dict, user: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in user.items():
        if k == "advisors":
            if not isinstance(v, dict) or not v:
                raise BridgeError("'advisors' must be a non-empty object")
            out["advisors"] = v            # replaces the built-in set
        elif k == "agent":
            if not isinstance(v, dict):
                raise BridgeError("'agent' must be an object")
            out["agent"] = {**out.get("agent", {}), **v}
        elif k in ("deny_paths", "flag_tools", "extra_deny") and not isinstance(v, list):
            raise BridgeError(f"{k!r} must be a list")
        else:
            out[k] = v
    return out


def _merge_project(cfg: dict, proj: dict, warnings: list[str]) -> dict:
    out = copy.deepcopy(cfg)
    for k, v in proj.items():
        if k not in PROJECT_KEYS:
            warnings.append(f"{PROJECT_FILE}: ignored key {k!r} (only allowed in the user config)")
            continue
        if k in APPEND_KEYS:
            if isinstance(v, list):
                out[k] = [*out.get(k, []), *[str(x) for x in v]]
        elif k == "max_rounds":
            out[k] = min(int(out[k]), int(v))      # may only tighten
        elif k == "review_include_files":
            out[k] = bool(out[k]) and bool(v)      # may only tighten
        else:
            out[k] = v
    return out


def _finish(raw: dict) -> dict:
    raw["advisors"] = {name: {**ADVISOR_DEFAULTS, **(a or {})} for name, a in raw["advisors"].items()}
    for name, a in raw["advisors"].items():
        if isinstance(a["command"], str):
            a["command"] = [a["command"]]
        if not a["command"] or not all(isinstance(c, str) for c in a["command"]):
            raise BridgeError(f"advisor {name!r}: 'command' must be a non-empty list of strings")
    if raw["default_advisor"] not in raw["advisors"]:
        raise BridgeError(f"default_advisor {raw['default_advisor']!r} is not in 'advisors'")
    for k in ("max_rounds", "max_context_bytes", "max_prompt_bytes", "retries"):
        raw[k] = int(raw[k])
    raw["lock_timeout_s"] = float(raw["lock_timeout_s"])
    ag = {**AGENT_DEFAULTS, **(raw.get("agent") or {})}
    if isinstance(ag["command"], str):
        ag["command"] = [ag["command"]]
    if not ag["command"] or not all(isinstance(c, str) for c in ag["command"]):
        raise BridgeError("agent: 'command' must be a non-empty list of strings")
    if ag["transport"] not in ("acp", "print"):
        raise BridgeError("agent: 'transport' must be 'acp' or 'print'")
    for k in ("allow_commands", "deny_commands", "allow_hosts", "link_dirs", "mcp_servers",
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
