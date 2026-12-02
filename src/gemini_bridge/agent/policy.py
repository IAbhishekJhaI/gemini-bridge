"""Permission policy for delegated agent sessions.

`Policy.decide(tool_name, args)` returns ("allow" | "deny", reason). It is consulted from two places:
  * the agy PreToolUse hook (agent/hook.py), which sees EVERY tool step before it runs, including
    file writes that never raise an ACP permission request;
  * ACP `session/request_permission`, as a second layer for the tools that do ask.
Anything the policy does not recognise is denied. See SECURITY.md (Agent mode).
"""
from __future__ import annotations

import fnmatch
import json
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlparse

ARTIFACTS_DIR = ".gemini-bridge-artifacts"

READ_TOOLS = {"read_file", "view_file", "list_dir", "list_directory", "grep_search", "find_by_name",
              "codebase_search", "view_code_item", "view_file_outline", "search_files"}
WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content",
               "multi_replace_file_content", "delete_file", "move_file"}
COMMAND_TOOLS = {"run_command"}
HARMLESS_TOOLS = {"update_steps", "manage_task", "command_status", "read_terminal",
                  "send_command_input", "task_boundary", "notify_user"}
SUBAGENT_TOOLS = {"define_subagent", "invoke_subagent", "manage_subagents", "send_message",
                  "swarm", "run_workflow", "schedule"}
WEB_SEARCH_TOOLS = {"search_web"}
FETCH_TOOLS = {"read_url", "read_url_content", "fetch_url"}
QUESTION_TOOLS = {"ask_question"}
# agy's browser agent drives Chrome through its built-in DevTools MCP server
BROWSER_MCP_PREFIXES = ("mcp_chrome_devtools_", "mcp__chrome_devtools__", "mcp__chrome-devtools__")

_SHELL_META = re.compile(r"[;|&`$<>()\r\n]")
_URL = re.compile(r"\b(?:https?|wss?|file)://[^\s\"'<>]+", re.I)
_PATH_KEY = re.compile(r"(path|file|dir|target|cwd|location|uri)", re.I)


def _norm_path(p: str) -> str:
    p = p.strip()
    if p.lower().startswith("file://"):
        p = unquote(urlparse(p).path)
    # ACP locations come as "/C:/Users/..." on Windows
    if re.match(r"^/[A-Za-z]:[/\\]", p):
        p = p[1:]
    return p


def _tokens(cmd: str) -> list[str]:
    try:
        toks = shlex.split(cmd, posix=False)
    except ValueError:
        return []
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] and t[0] in "\"'" else t for t in toks]


def _match_argv(argv: list[str], pattern: str) -> bool:
    pat = pattern.split()
    if not pat:
        return False
    if pat[-1] == "*":
        head = pat[:-1]
        if len(argv) < len(head):
            return False
        argv_cmp = argv[:len(head)]
        pat_cmp = head
    else:
        if len(argv) != len(pat):
            return False
        argv_cmp, pat_cmp = argv, pat
    return all(fnmatch.fnmatchcase(a.lower(), p.lower()) for a, p in zip(argv_cmp, pat_cmp))


@dataclass
class Policy:
    worktree: str                                  # the session's working directory (absolute)
    write_scope: str = "worktree"                  # "worktree" | "artifacts"
    read_roots: list[str] = field(default_factory=list)    # extra read-only roots (linked dirs)
    deny_paths: list[str] = field(default_factory=list)
    allow_commands: list[str] = field(default_factory=list)
    deny_commands: list[str] = field(default_factory=list)
    allow_hosts: list[str] = field(default_factory=lambda: ["localhost", "127.0.0.1", "[::1]"])
    allow_web_search: bool = False
    allow_subagents: bool = False
    browser: bool = True
    mcp_servers: list[str] = field(default_factory=list)

    # --- (de)serialisation (the hook process loads the policy from the session dir) ----------
    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=2)

    @classmethod
    def load(cls, path: Path) -> "Policy":
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})

    # --- helpers ------------------------------------------------------------------------------
    @property
    def _root(self) -> Path:
        return Path(self.worktree).resolve()

    def _resolve(self, p: str) -> Path | None:
        p = _norm_path(p)
        if not p:
            return None
        cand = Path(p)
        try:
            return (cand if cand.is_absolute() else self._root / cand).resolve()
        except (OSError, RuntimeError):
            return None

    @staticmethod
    def _within(full: Path, root: Path) -> bool:
        try:
            full.relative_to(root)
            return True
        except ValueError:
            return False

    def _denied_name(self, full: Path, root: Path) -> bool:
        try:
            rel = full.relative_to(root).as_posix()
        except ValueError:
            return False
        parts = PurePosixPath(rel).parts
        pats = [d.lower() for d in self.deny_paths]
        return any(fnmatch.fnmatchcase(part.lower(), pat) for part in parts for pat in pats)

    @staticmethod
    def paths_in(args: dict) -> list[str]:
        out: list[str] = []
        for k, v in (args or {}).items():
            if not _PATH_KEY.search(k) or "content" in k.lower():
                continue
            if isinstance(v, str) and v.strip():
                out.append(v)
            elif isinstance(v, list):
                out += [x for x in v if isinstance(x, str) and x.strip()]
        return out

    @staticmethod
    def urls_in(args) -> list[str]:
        return _URL.findall(json.dumps(args, ensure_ascii=False)) if args else []

    def _host_ok(self, url: str) -> bool:
        try:
            u = urlparse(url)
        except ValueError:
            return False
        if u.scheme.lower() == "file":
            return False
        host = (u.hostname or "").lower()
        allowed = {h.lower().strip("[]") for h in self.allow_hosts}
        return host.strip("[]") in allowed

    # --- decisions ------------------------------------------------------------------------------
    def check_read(self, paths: list[str]) -> tuple[str, str]:
        if not paths:
            return "deny", "read without a path"
        roots = [self._root] + [Path(r).resolve() for r in self.read_roots]
        for p in paths:
            full = self._resolve(p)
            if full is None or not any(self._within(full, r) for r in roots):
                return "deny", f"read outside the workspace: {p}"
            if self._within(full, self._root) and self._denied_name(full, self._root):
                return "deny", f"denied path (deny_paths): {p}"
        return "allow", "read inside the workspace"

    def check_write(self, paths: list[str]) -> tuple[str, str]:
        if not paths:
            return "deny", "write without a path"
        root = self._root
        scope = root / ARTIFACTS_DIR if self.write_scope == "artifacts" else root
        for p in paths:
            full = self._resolve(p)
            if full is None or not self._within(full, root):
                return "deny", f"write outside the workspace: {p}"
            if not self._within(full, scope.resolve() if scope.exists() else scope):
                return "deny", f"this session may only write under {ARTIFACTS_DIR}/: {p}"
            if self._denied_name(full, root):
                return "deny", f"denied path (deny_paths): {p}"
            if full.name == ".git" or ".git" in full.relative_to(root).parts:
                return "deny", f"writes inside .git are not allowed: {p}"
        return "allow", "write inside the workspace"

    def check_command(self, cmd: str) -> tuple[str, str]:
        cmd = (cmd or "").strip()
        if not cmd:
            return "deny", "empty command"
        if _SHELL_META.search(cmd):
            return "deny", "shell operators (; | & ` $ < > parentheses) are not allowed; run one plain command"
        argv = _tokens(cmd)
        if not argv:
            return "deny", "could not parse the command"
        if "/" in argv[0] or "\\" in argv[0]:
            return "deny", "run programs by bare name, not by path"
        for pat in self.deny_commands:
            if _match_argv(argv, pat):
                return "deny", f"command is denied by policy ({pat})"
        bad = self._bad_arg(argv[1:])
        if bad:
            return "deny", bad
        for pat in self.allow_commands:
            if _match_argv(argv, pat):
                return "allow", f"allowlisted ({pat})"
        return "deny", "command is not on the allowlist"

    def _bad_arg(self, args: list[str]) -> str | None:
        """Path-like arguments must stay inside the workspace (or read roots); URLs must be local."""
        roots = [self._root] + [Path(r).resolve() for r in self.read_roots]
        for a in args:
            v = a.split("=", 1)[1] if a.startswith("-") and "=" in a else a
            if not v or v.startswith("-"):
                continue
            if "://" in v:
                if not self._host_ok(v):
                    return f"command argument points outside the allowed hosts: {v}"
                continue
            if not (re.match(r"^[A-Za-z]:", v) or v.startswith(("~", "/", "\\", ".")) or "/" in v or "\\" in v):
                continue
            if v.startswith("~"):
                return f"command argument outside the workspace: {v}"
            # "HEAD:src/a.ts" (git rev:path) -> check the path part; a single letter is a drive
            full = self._resolve(v.split(":", 1)[1] if re.match(r"^[^\\/:]{2,}:[^\\/]", v) else v)
            if full is None or not any(self._within(full, r) for r in roots):
                return f"command argument outside the workspace: {v}"
        return None

    def check_urls(self, urls: list[str], *, require: bool) -> tuple[str, str]:
        if not urls:
            return ("deny", "no URL given") if require else ("allow", "no URL involved")
        bad = [u for u in urls if not self._host_ok(u)]
        if bad:
            return "deny", f"only local hosts are allowed ({', '.join(self.allow_hosts)}): {bad[0]}"
        return "allow", "local URL"

    def decide(self, tool: str, args: dict | None) -> tuple[str, str]:
        name = (tool or "").lower()
        args = args or {}
        if name in HARMLESS_TOOLS:
            return "allow", "bookkeeping tool"
        if name in READ_TOOLS:
            return self.check_read(self.paths_in(args))
        if name in WRITE_TOOLS:
            return self.check_write(self.paths_in(args))
        if name in COMMAND_TOOLS:
            cmd = args.get("CommandLine") or args.get("command") or args.get("Command") or ""
            if isinstance(cmd, list):
                cmd = " ".join(map(str, cmd))
            cwd = args.get("Cwd") or args.get("cwd")
            if cwd and self.check_read([str(cwd)])[0] != "allow":
                return "deny", f"command working directory is outside the workspace: {cwd}"
            return self.check_command(str(cmd))
        if name in QUESTION_TOOLS:
            return "deny", "no human is available in this session; choose sensibly and note it in your report"
        if name in WEB_SEARCH_TOOLS:
            return ("allow", "web search enabled by config") if self.allow_web_search \
                else ("deny", "web search is disabled for delegated sessions")
        if name == "invoke_subagent" and str(args.get("TypeName", "")).lower() == "browser":
            # `/browser` runs agy's built-in browser agent as a subagent; its own steps are gated too
            if not self.browser:
                return "deny", "the browser is disabled for this session"
            return self.check_urls(self.urls_in(args), require=False)
        if name in ("manage_subagents", "send_message") and self.browser:
            # the browser subagent reports back to the main agent with send_message
            return "allow", "talking to the browser subagent"
        if name.startswith(BROWSER_MCP_PREFIXES):
            if not self.browser:
                return "deny", "the browser is disabled for this session"
            d, r = self.check_urls(self.urls_in(args), require=False)
            if d != "allow":
                return d, r
            paths = self.paths_in(args)
            return self.check_write(paths) if paths else ("allow", "browser action")
        if name in SUBAGENT_TOOLS:
            return ("allow", "subagents enabled by config") if self.allow_subagents \
                else ("deny", "subagents, swarms, workflows and schedules are disabled; do the work yourself")
        if name in FETCH_TOOLS:
            return self.check_urls(self.urls_in(args), require=True)
        if name.startswith("browser") or name.startswith("open_browser") or "browser" in name:
            if not self.browser:
                return "deny", "the browser is disabled for this session"
            return self.check_urls(self.urls_in(args), require=False)
        if name.startswith(("mcp__", "mcp_")):
            server = name.split("__")[1] if "__" in name else name[4:].split("_")[0]
            if server in {s.lower() for s in self.mcp_servers}:
                return "allow", f"MCP server {server} was provided by the bridge"
            return "deny", f"MCP server {server} is not allowed"
        return "deny", f"unknown tool {tool!r} is not allowed by the bridge policy"


def from_config(agent_cfg: dict, *, worktree: Path, write_scope: str, read_roots: list[Path],
                deny_paths: list[str], browser: bool = True) -> Policy:
    names = []
    for s in agent_cfg.get("mcp_servers", []):
        if isinstance(s, dict) and s.get("name"):
            names.append(str(s["name"]))
    return Policy(worktree=str(worktree.resolve()), write_scope=write_scope,
                  read_roots=[str(p) for p in read_roots], deny_paths=list(deny_paths),
                  allow_commands=list(agent_cfg.get("allow_commands", [])),
                  deny_commands=list(agent_cfg.get("deny_commands", [])),
                  allow_hosts=list(agent_cfg.get("allow_hosts", [])),
                  allow_web_search=bool(agent_cfg.get("allow_web_search", False)),
                  allow_subagents=bool(agent_cfg.get("allow_subagents", False)),
                  browser=browser, mcp_servers=names)


def acp_tool_name(tool_call: dict) -> str:
    """Best-effort agy tool name for an ACP toolCall (ACP only carries `kind` and a title)."""
    kind = (tool_call.get("kind") or "").lower()
    title = str(tool_call.get("title") or "")
    if title.startswith("Run ") and kind in ("other", "", "fetch", "search"):
        # agy titles generic steps "Run <tool_name>" (e.g. Run mcp_chrome_devtools_click)
        name = title[4:].strip().split()[0] if title[4:].strip() else ""
        if re.fullmatch(r"[A-Za-z0-9_\-]+", name):
            return name
    return {"read": "read_file", "edit": "write_file", "delete": "delete_file", "move": "move_file",
            "execute": "run_command", "fetch": "read_url", "search": "grep_search"}.get(kind, kind or "unknown")


def acp_args(tool_call: dict) -> dict:
    raw = tool_call.get("rawInput") if isinstance(tool_call.get("rawInput"), dict) else {}
    args = dict(raw)
    locs = [l.get("path") for l in tool_call.get("locations") or [] if isinstance(l, dict) and l.get("path")]
    if locs and not Policy.paths_in(args):
        args["Path"] = locs[0] if len(locs) == 1 else locs
    return args

