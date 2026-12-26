"""Permission policy for delegated agent sessions.

`Policy.decide(tool_name, args)` returns ("allow" | "deny", reason). It is consulted from two places:
  * the agy PreToolUse hook (agent/hook.py), which sees EVERY tool step before it runs, including
    file writes that never raise an ACP permission request;
  * ACP `session/request_permission`, as a second layer for the tools that do ask.
Anything the policy does not recognise is denied. See SECURITY.md.
"""
from __future__ import annotations

import fnmatch
import json
import os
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
HARMLESS_TOOLS = {"update_steps", "command_status", "read_terminal", "task_boundary", "notify_user"}
TASK_ACTIONS = {"list", "status", "kill"}      # manage_task; anything else could feed input to a process
SUBAGENT_TOOLS = {"define_subagent", "invoke_subagent", "manage_subagents", "send_message",
                  "swarm", "run_workflow", "schedule"}
WEB_SEARCH_TOOLS = {"search_web"}
FETCH_TOOLS = {"read_url", "read_url_content", "fetch_url"}
QUESTION_TOOLS = {"ask_question"}
# agy's browser agent drives Chrome through its built-in DevTools MCP server
BROWSER_MCP_PREFIXES = ("mcp_chrome_devtools_", "mcp__chrome_devtools__", "mcp__chrome-devtools__")

# The only commands a session that may write nothing but artefacts can run, whatever the user's
# allow_commands say (a command has to match both lists).
READONLY_COMMANDS = [
    "git status", "git status *", "git diff", "git diff *", "git log", "git log *", "git show",
    "git show *", "git ls-files", "git ls-files *", "git grep *", "ls", "ls *", "dir", "dir *",
    "Get-ChildItem", "Get-ChildItem *", "Get-Content *", "cat *", "type *", "rg *",
    "node --check *", "node --version", "npm --version",
]
FILE_READERS = {"cat", "type", "get-content", "gc"}
PATH_COMMANDS = FILE_READERS | {"ls", "dir", "get-childitem", "gci"}      # every argument is a path

# Long options are matched by prefix because git accepts unambiguous abbreviations.
GIT_BAD_LONG = ("--output", "--ext-diff", "--no-index", "--open-files-in-pager", "--exec-path",
                "--git-dir", "--work-tree")
# `git grep -O<cmd>` runs a program; letters that take a value end the cluster (`-eFOO`)
GIT_GREP_PAGER = re.compile(r"^-[^-efmABCO]*O")
RG_BAD_LONG = {"--pre", "--pre-glob", "--hostname-bin", "--hidden", "--unrestricted"}     # and --no-ignore*
RG_BAD_SHORT = re.compile(r"^-[^-efgtTABCEjmMrd]*[u.]")

# variables cmd.exe computes itself, so they are not in os.environ
CMD_DYNAMIC_VARS = {"CD", "DATE", "TIME", "RANDOM", "ERRORLEVEL", "CMDCMDLINE", "CMDEXTVERSION",
                    "HIGHESTNUMANODENUMBER", "FIRMWARE_TYPE", "__CD__", "__APPDIR__"}

_SHELL_META = re.compile(r"[;|&`$<>(){}\r\n]")
_GIT_REV_BRACES = re.compile(r"(?<=[\w@^~])[@^]\{[\w-]*\}")       # HEAD@{1}, HEAD^{commit}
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


def split_command(cmd: str) -> list[str]:
    """Split into arguments the way a shell would see them: quotes removed wherever they appear
    (`.e"n"v` is `.env`), backslashes kept because they are path separators on Windows."""
    lex = shlex.shlex(cmd, posix=True, punctuation_chars=False)
    lex.whitespace_split = True
    lex.commenters = ""
    lex.escape = ""
    try:
        return list(lex)
    except ValueError:
        return []


def _program(argv: list[str]) -> str:
    return re.sub(r"\.(exe|cmd|bat)$", "", argv[0].lower())


def _drop_no_pager(argv: list[str]) -> list[str]:
    """`git --no-pager x` is `git x` to every rule: the option is harmless, but hides the subcommand."""
    while _program(argv) == "git" and argv[1:2] == ["--no-pager"]:
        argv = [argv[0], *argv[2:]]
    return argv


def _expands_env(cmd: str) -> bool:
    """True if cmd.exe would expand a %NAME% in it. Only real variable names count, so git formats
    such as `--format=%h%n%s` stay usable; a colon means a substring or replacement (%CD:~0,3%)."""
    names = {k.upper() for k in os.environ} | CMD_DYNAMIC_VARS
    return any(":" in seg or seg.upper() in names for seg in cmd.split("%")[1:-1] if seg)


def _arg_values(arg: str) -> list[str]:
    """The parts of an argument that may name a path: itself, or the value of a flag."""
    if not arg.startswith("-"):
        return [arg]
    if m := re.match(r"^--?[A-Za-z][\w-]*[=:](.*)$", arg, re.S):       # --flag=value, -Path:value
        return [m.group(1)]
    if m := re.match(r"^-[A-Za-z](.+)$", arg, re.S):                 # -fvalue
        return [m.group(1)]
    return []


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
        pats = [d.lower() for d in self.deny_paths] + [".git"]
        return any(fnmatch.fnmatchcase(part.lower(), pat) for part in parts for pat in pats)

    @staticmethod
    def paths_in(args: dict, *, text_edit: bool = False) -> list[str]:
        """Values of path-like arguments. With `text_edit`, `Target` is the text being replaced (agy's
        edit_file: Path, Target, Replacement), not a path."""
        out: list[str] = []
        skip_target = text_edit and "Path" in (args or {}) and "Replacement" in args
        for k, v in (args or {}).items():
            if skip_target and k == "Target":
                continue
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
                return "deny", f"denied path (deny_paths or .git): {p}"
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
                return "deny", f"denied path (deny_paths or .git): {p}"
        return "allow", "write inside the workspace"

    def _is_denied_part(self, text: str) -> bool:
        """True if any path component spelled in `text` is .git or matches deny_paths. Also undoes
        shell escapes (^ in cmd.exe, \\ in sh) and the trailing dots Windows ignores."""
        pats = [d.lower() for d in self.deny_paths] + [".git"]
        for spelled in {text, text.replace("^", ""), text.replace("\\", "")}:
            for part in re.split(r"[\\/:=,]", spelled.lower()):
                part = part.rstrip(". ")
                if part and any(fnmatch.fnmatchcase(part, pat) for pat in pats):
                    return True
                # a dot-file wildcard (`.e*`) that would match a denied name
                if part.startswith(".") and re.search(r"[*?\[]", part) and any(
                        fnmatch.fnmatchcase(pat.replace("*", ""), part) for pat in pats):
                    return True
        return False

    def check_command(self, cmd: str) -> tuple[str, str]:
        cmd = (cmd or "").strip()
        if not cmd:
            return "deny", "empty command"
        if _SHELL_META.search(_GIT_REV_BRACES.sub("", cmd)):
            return "deny", ("shell operators (; | & ` $ < > parentheses, braces) are not allowed; "
                            "run one plain command")
        if _expands_env(cmd):
            return "deny", "environment variables (%NAME%) are not allowed in commands"
        argv = split_command(cmd)
        if not argv:
            return "deny", "could not parse the command"
        argv = _drop_no_pager(argv)
        if "/" in argv[0] or "\\" in argv[0]:
            return "deny", "run programs by bare name, not by path"
        for pat in self.deny_commands:
            if _match_argv(argv, pat):
                return "deny", f"command is denied by policy ({pat})"
        readonly = any(_match_argv(argv, pat) for pat in READONLY_COMMANDS)
        if self.write_scope == "artifacts" and not readonly:
            return "deny", "this session may only run read-only commands (git status/diff/log, ls, rg, ...)"
        bad = self._bad_flag(argv) or self._bad_arg(argv, readonly)
        if bad:
            return "deny", bad
        for pat in self.allow_commands:
            if _match_argv(argv, pat):
                return "allow", f"allowlisted ({pat})"
        return "deny", "command is not on the allowlist"

    @staticmethod
    def _bad_flag(argv: list[str]) -> str | None:
        """Options that make an otherwise read-only program write files, run another program, or
        read files git and ripgrep skip by default."""
        prog, args = _program(argv), argv[1:]
        if prog == "git":
            if args and args[0].startswith("-") and args[0] not in ("--version", "--help"):
                return f"git options before the subcommand are not allowed: {args[0]}"
            for a in args[1:]:
                name = a.split("=", 1)[0]
                if len(name) > 2 and any(f.startswith(name) for f in GIT_BAD_LONG):
                    return f"git option is not allowed: {name}"
                if args[0] == "grep" and GIT_GREP_PAGER.match(a):
                    return f"git option is not allowed: {a} (it runs a program)"
        elif prog == "rg":
            for a in args:
                if a.split("=", 1)[0] in RG_BAD_LONG or a.startswith("--no-ignore") \
                        or RG_BAD_SHORT.match(a):
                    return f"rg option is not allowed: {a}"
        return None

    def _bad_arg(self, argv: list[str], readonly: bool) -> str | None:
        """Path-like arguments must stay inside the workspace and off deny_paths / .git; URLs must be
        local. Linked read-only dirs (read_roots) are the user's real files, so only read-only
        commands may name them."""
        prog = argv[0].lower()
        roots = [self._root]
        if readonly:
            roots += [Path(r).resolve() for r in self.read_roots]
        for arg in argv[1:]:
            if prog in FILE_READERS and re.search(r"[*?\[]", arg):
                return f"wildcards are not allowed with {argv[0]}; name one file, or use the file tools: {arg}"
            for v in _arg_values(arg):
                if "://" in v:
                    if not self._host_ok(v):
                        return f"command argument points outside the allowed hosts: {v}"
                    continue
                # PowerShell takes comma lists, and cmd.exe does not treat '...' as quoting
                pieces = [x for x in re.split(r"[,\s]+", v) if x] if prog in PATH_COMMANDS else [v]
                for piece in pieces:
                    if err := self._bad_path(piece, prog, roots):
                        return err
        return None

    def _bad_path(self, v: str, prog: str, roots: list[Path]) -> str | None:
        if not v:
            return None
        if self._is_denied_part(v):
            return f"command argument names a denied path (deny_paths or .git): {v}"
        if prog in PATH_COMMANDS and re.match(r"^[^:]{2,}:", v):
            return f"provider paths are not allowed: {v}"                 # Env:NAME, FileSystem::C:/x
        if v.startswith("~"):
            return f"command argument outside the workspace: {v}"
        # "HEAD:src/a.ts" (git rev:path) -> check the path part; a single letter is a drive
        target = v.split(":", 1)[1] if re.match(r"^[^\\/:]{2,}:[^\\/]", v) else v
        path_like = bool(re.match(r"^[A-Za-z]:", v) or v.startswith(("/", "\\", ".")) or "/" in v or "\\" in v)
        full = self._resolve(target)
        if full is None or not any(self._within(full, r) for r in roots):
            # a bare word is only a path if it exists (e.g. the node_modules link)
            if path_like or full is not None and full.exists():
                return f"command argument outside the workspace: {v}"
            return None
        if any(self._denied_name(full, r) for r in roots):        # short names and links, once resolved
            return f"command argument names a denied path (deny_paths or .git): {v}"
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
        if name == "manage_task":
            action = next((str(v).lower() for k, v in args.items() if k.lower() == "action"), "")
            return ("allow", "bookkeeping tool") if action in TASK_ACTIONS \
                else ("deny", f"manage_task may only {', '.join(sorted(TASK_ACTIONS))}")
        if name in READ_TOOLS:
            return self.check_read(self.paths_in(args))
        if name in WRITE_TOOLS:
            # ACP only says "edit", which acp_tool_name maps to write_file
            return self.check_write(self.paths_in(args, text_edit=name in ("edit_file", "write_file")))
        if name in COMMAND_TOOLS:
            cmd = args.get("CommandLine") or args.get("command") or args.get("Command") or ""
            if isinstance(cmd, list):
                cmd = " ".join(map(str, cmd))
            cwd = args.get("Cwd") or args.get("cwd")
            if cwd:
                full = self._resolve(str(cwd))
                if full is None or not self._within(full, self._root) or self._denied_name(full, self._root):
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

