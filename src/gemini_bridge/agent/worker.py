"""Detached worker that owns one agent session:
`python -m gemini_bridge.agent.worker <state_dir> <id> [<token>]`.

It runs `agy acp` in the session's git worktree under a throwaway profile, with the bridge's
PreToolUse policy hook installed, and talks to the outside world only through the session
directory (meta.json, events.jsonl, inbox/). See agent/session.py for the layout.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from jsonschema import Draft202012Validator

from .. import __version__, config as config_mod, env as env_mod, proc
from ..profiles import load_profile
from ..store import Store
from . import policy as policy_mod
from .acp import AcpClient, AcpError
from .browser import BrowserHost, find_chrome
from .session import EventWriter, Session, pid_fields
from .worktree import Worktree

HEARTBEAT_S = 5
MSG_LIMIT = 20_000
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
POLICED_KINDS = {"edit", "delete", "move", "execute", "fetch", "read", "search", "other"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


class StartupError(RuntimeError):
    """Something the task depends on (dev server, browser) did not start; no quota was spent."""


# --- helpers -------------------------------------------------------------------------------------

def _bare_id(tool_id) -> str:
    """Subagent steps arrive over ACP as "<conversation id>:call_..."; the hook sees "call_..."."""
    return str(tool_id).rsplit(":", 1)[-1]


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def _parse_json_object(text: str) -> tuple[dict | None, str | None]:
    t = text.strip()
    if m := _FENCE.match(t):
        t = m.group(1)
    try:
        obj = json.loads(t)
    except json.JSONDecodeError as e:
        return None, f"response is not JSON: {e}"
    if not isinstance(obj, dict):
        return None, "response JSON is not an object"
    return obj, None


def extract_report(text: str, schema: dict | None) -> tuple[dict | None, str | None]:
    """The last ```json block of the final message, validated against the profile schema."""
    if schema is None:
        t = text.strip()
        return ({"text": t}, None) if t else (None, "empty final message")
    blocks = _JSON_FENCE.findall(text or "")
    candidates = list(reversed(blocks)) or [text or ""]
    last_err = "no ```json report block in the final message"
    for c in candidates:
        obj, err = _parse_json_object(c)
        if obj is None:
            last_err = err or last_err
            continue
        errors = sorted(Draft202012Validator(schema).iter_errors(obj), key=lambda e: list(e.path))
        if not errors:
            return obj, None
        last_err = "schema: " + "; ".join(
            f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message[:160]}" for e in errors[:3])
    return None, last_err


def install_hook(home: Path, session_dir: Path) -> Path:
    """Put the bridge's PreToolUse hook into the throwaway profile's global customisation root."""
    cfgdir = home / ".gemini" / "config"
    cfgdir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    if os.name == "nt":
        # agy runs hooks through `cmd /c`, which mangles several quoted parts: use a launcher
        (cfgdir / "gb-hook.cmd").write_text(
            f'@"{py}" -m gemini_bridge.agent.hook "{session_dir}"', encoding="utf-8")
        command = "gb-hook.cmd"
    else:
        sh = cfgdir / "gb-hook.sh"
        sh.write_text(f"#!/bin/sh\nexec {shlex.quote(py)} -m gemini_bridge.agent.hook "
                      f"{shlex.quote(str(session_dir))}\n", encoding="utf-8")
        sh.chmod(0o755)
        command = "./gb-hook.sh"
    hooks = {"gemini-bridge-policy": {"PreToolUse": [
        {"matcher": "*", "hooks": [{"type": "command", "command": command, "timeout": 30}]}]}}
    p = cfgdir / "hooks.json"
    p.write_text(json.dumps(hooks, indent=2), encoding="utf-8")
    return p


class DevServer:
    """Optional `serve` command started in the worktree; tree-killed when the session ends."""

    def __init__(self, cmd: str, cwd: Path, env: dict, log: Path):
        self.cmd, self.cwd, self.env, self.log = cmd, cwd, env, log
        self.p: subprocess.Popen | None = None

    def start(self) -> None:
        argv = policy_mod.split_command(self.cmd)          # exactly what the policy checked
        if not argv:
            raise ValueError("could not parse the command")
        exe = shutil.which(argv[0], path=self.env.get("PATH")) or argv[0]
        kwargs: dict = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        self._fh = open(self.log, "ab")
        self.p = subprocess.Popen([exe, *argv[1:]], cwd=str(self.cwd), env=self.env,
                                  stdin=subprocess.DEVNULL, stdout=self._fh, stderr=subprocess.STDOUT,
                                  **kwargs)

    @staticmethod
    def port_in_use(url: str) -> bool:
        """Whether something already answers at the url's port (it would pass for our server)."""
        u = urlparse(url)
        try:
            socket.create_connection((u.hostname or "localhost", u.port or (443 if u.scheme == "https" else 80)),
                                     timeout=1).close()
            return True
        except OSError:
            return False

    def exited_early(self, within_s: float = 1.5) -> int | None:
        """Exit code if the command ends within `within_s`, else None."""
        try:
            return self.p.wait(timeout=within_s) if self.p else None
        except subprocess.TimeoutExpired:
            return None

    def wait_ready(self, url: str, timeout_s: float) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout_s
        last = "no response"
        while time.monotonic() < deadline:
            if self.p is not None and self.p.poll() is not None:
                return False, f"serve command exited with code {self.p.returncode}"
            try:
                with urllib.request.urlopen(url, timeout=3) as r:     # noqa: S310 - local URL from the caller
                    if r.status < 500:
                        return True, f"HTTP {r.status}"
            except urllib.error.HTTPError as e:
                if e.code < 500:
                    return True, f"HTTP {e.code}"
                last = f"HTTP {e.code}"
            except (urllib.error.URLError, OSError) as e:
                last = str(e)
            time.sleep(1)
        return False, f"not ready after {timeout_s:.0f}s ({last})"

    def stop(self) -> None:
        if self.p is not None and self.p.poll() is None:
            proc.kill_tree(self.p.pid)
            try:
                self.p.wait(timeout=5)             # until then Windows keeps its files and folders locked
            except subprocess.TimeoutExpired:
                pass
        try:
            self._fh.close()
        except Exception:
            pass


# --- the worker ----------------------------------------------------------------------------------

class Worker:
    def __init__(self, state_dir: Path, session_id: str, token: str | None = None):
        self.token = token                 # proves the session is still ours (Session.update_as)
        self.s = Session(state_dir / "agent", session_id)
        self.meta = self.s.read()
        self.cfg = config_mod.load(self.meta["workspace"], self.meta.get("config_file"))
        self.ag = self.cfg["agent"]
        self.ev = EventWriter(self.s)
        self.wt = Worktree.from_dict(self.meta["worktree"])
        self.profile = load_profile(self.cfg, self.meta["profile"])
        self.client: AcpClient | None = None
        self.acp_sid: str | None = None
        self.server: DevServer | None = None
        self.chrome: BrowserHost | None = None
        self._browser_enabled = False
        self.stop = threading.Event()
        self._buf: list[str] = []
        self._turn_text: list[str] = []
        self._tools: dict[str, dict] = {}
        self._resuming = bool(self.meta.get("acp_session_id"))
        self._hook_lock = threading.Lock()                # guards the hook log fields below
        self._hook_ids: set[str] = set()
        self._hook_offset = int(self.meta.get("hook_offset") or 0)     # bytes already reported
        self._load_old_hook_ids()
        # counted here, not in self.meta: several threads replace that with snapshots of any age
        self._denied = int(self.meta.get("denied_count") or 0)
        self._turns = int(self.meta.get("turns") or 0)
        self._replaying = False            # session/load streams the old conversation again
        self._violation: str | None = None
        self._deferred: list[dict] = []
        self._subagent_live = False
        self._last_hook_ts = 0.0
        self._usage: dict = {}
        self._lock = threading.Lock()
        self._hb: threading.Thread | None = None
        self._down = False
        self.created_ts = float(self.meta.get("created_ts") or time.time())

    # --- bookkeeping ---------------------------------------------------------------------------
    def set_state(self, state: str, **extra) -> None:
        with self.s.inbox_lock():       # agent_send checks the state and sets "working" in one step
            self._set_state(state, **extra)

    def _set_state(self, state: str, **extra) -> None:
        self.meta = self.s.update(state=state, **extra)
        self.ev.emit("state", state=state, **{k: v for k, v in extra.items() if k in ("error", "reason")})

    def _set_idle(self) -> None:
        """Idle, unless a message is already waiting: then stay "working" so agent_wait keeps waiting."""
        with self.s.inbox_lock():
            if not (self._deferred or self.s.has_mail()):
                self._set_state("idle")

    def _heartbeat(self) -> None:
        while not self.stop.is_set():
            try:
                fields = {"heartbeat_ts": time.time(), **pid_fields("worker_pid", os.getpid())}
                if self._usage:
                    fields["usage"] = self._usage
                self.s.update_as(self.token, **fields)
            except Exception:
                pass
            self.stop.wait(HEARTBEAT_S)

    def _flush_message(self) -> None:
        with self._lock:
            text = "".join(self._buf).strip()
            self._buf.clear()
        if text:
            self.ev.emit("message", text=text[:MSG_LIMIT], truncated=len(text) > MSG_LIMIT)

    def _load_old_hook_ids(self) -> None:
        """Ids of the steps earlier workers of this session reported, in case agy replays them."""
        try:
            with open(self.s.dir / "hook.jsonl", "rb") as f:
                old = f.read(self._hook_offset)
        except FileNotFoundError:
            return
        for h in self._hook_lines(old):
            if h.get("id"):
                self._hook_ids.add(_bare_id(h["id"]))

    @staticmethod
    def _hook_lines(data: bytes) -> list[dict]:
        out = []
        for line in data.splitlines():
            try:
                h = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(h, dict):
                out.append(h)
        return out

    def _drain_hook_log(self) -> None:
        """Report hook decisions logged since the last call. Runs on the reader and main threads."""
        with self._hook_lock:
            try:
                with open(self.s.dir / "hook.jsonl", "rb") as f:
                    f.seek(self._hook_offset)
                    data = f.read()
            except FileNotFoundError:
                return
            data = data[:data.rfind(b"\n") + 1]        # a half-written last line waits for the next call
            if not data:
                return
            for h in self._hook_lines(data):
                if h.get("id"):
                    self._hook_ids.add(_bare_id(h["id"]))
                self._last_hook_ts = time.monotonic()
                if h.get("name") == "invoke_subagent" and h.get("decision") == "allow":
                    self._subagent_live = True
                if h.get("decision") == "deny":
                    args = h.get("args") if isinstance(h.get("args"), dict) else {}
                    self.ev.emit("denied", tool=h.get("name"), reason=h.get("reason"),
                                 command=args.get("CommandLine"),
                                 paths=policy_mod.Policy.paths_in(args, text_edit=h.get("name") == "edit_file")[:3])
                    self._denied += 1
            self._hook_offset += len(data)
            self.meta = self.s.update(hook_offset=self._hook_offset, denied_count=self._denied)

    def _hook_saw(self, tool_id) -> bool:
        """Whether the policy hook logged this step; looks twice in case its line is just landing."""
        for wait_s in (0, 0.05):
            time.sleep(wait_s)
            self._drain_hook_log()
            with self._hook_lock:
                if _bare_id(tool_id) in self._hook_ids:
                    return True
        return False

    # --- ACP callbacks (reader thread) -------------------------------------------------------------
    def on_request(self, method: str, params: dict):
        if method == "session/request_permission":
            tc = params.get("toolCall") or {}
            pol = policy_mod.Policy.load(self.s.dir / "policy.json")
            decision, reason = pol.decide(policy_mod.acp_tool_name(tc), policy_mod.acp_args(tc))
            want = ("allow_once", "allow_always") if decision == "allow" else ("reject_once", "reject_always")
            opts = params.get("options") or []
            pick = next((o for o in opts if o.get("kind") in want), None)
            if tc.get("toolCallId"):
                with self._hook_lock:
                    self._hook_ids.add(_bare_id(tc["toolCallId"]))
            if decision == "deny":
                self.ev.emit("denied", tool=tc.get("title"), reason=reason, via="acp")
            if pick is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
        # fs/read_text_file and fs/write_text_file land here too: `initialize` does not offer them, and
        # serving them would be a way to files that no hook sees
        raise AcpError(f"method not supported by gemini-bridge: {method}", -32601)

    def on_notification(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
        if self._replaying and kind in ("agent_message_chunk", "tool_call", "tool_call_update", "plan"):
            return                          # reported when it first happened
        if kind == "agent_message_chunk":
            c = u.get("content") or {}
            if c.get("type") == "text":
                with self._lock:
                    self._buf.append(c.get("text", ""))
                    self._turn_text.append(c.get("text", ""))
        elif kind in ("tool_call", "tool_call_update"):
            self._flush_message()
            tid = str(u.get("toolCallId") or "?")
            rec = self._tools.setdefault(tid, {"id": tid})
            for k in ("title", "kind", "status", "rawInput", "locations"):
                if u.get(k) is not None:
                    rec[k] = u[k]
            if u.get("rawOutput") is not None:
                rec["rawOutput"] = u["rawOutput"]
            if rec.get("status") in ("completed", "failed") and not rec.get("_reported"):
                rec["_reported"] = True
                self._report_tool(rec)
        elif kind == "plan":
            entries = [{"step": e.get("content"), "status": e.get("status")}
                       for e in u.get("entries") or [] if isinstance(e, dict)]
            self.ev.emit("plan", steps=entries)
        elif kind == "usage_update":
            self._usage = {k: v for k, v in u.items() if k != "sessionUpdate"}
        elif kind == "session_info_update" and u.get("title"):
            self.meta = self.s.update(title=u["title"])

    def _report_tool(self, rec: dict) -> None:
        raw = rec.get("rawInput") if isinstance(rec.get("rawInput"), dict) else {}
        title = str(rec.get("title") or "")
        if title == "Run update_steps":
            steps = raw.get("steps") or []
            if steps:
                self.ev.emit("plan", steps=[{"step": s.get("title"), "status": s.get("status")}
                                            for s in steps if isinstance(s, dict)])
            return
        out = rec.get("rawOutput")
        err = out if isinstance(out, str) and rec.get("status") == "failed" else None
        if err and "denied by pre-tool hook" in err:
            return                                       # already reported as a `denied` event
        exit_code = out.get("exit_code") if isinstance(out, dict) else None
        self.ev.emit("tool", id=rec["id"], title=title[:200], kind=rec.get("kind"),
                     status=rec.get("status"), command=raw.get("CommandLine"),
                     paths=policy_mod.Policy.paths_in(raw, text_edit=rec.get("kind") == "edit")[:3], exit_code=exit_code,
                     error=(err or None) and err[:500])
        # backstop: a completed tool step the policy hook never saw
        if rec.get("status") == "completed" and rec.get("kind") in POLICED_KINDS \
                and not self._hook_saw(rec["id"]):
            self.ev.emit("violation", tool=title[:200], kind=rec.get("kind"),
                         reason="tool ran without passing the bridge policy hook")
            if self.ag.get("strict", True):
                self._violation = f"unpoliced tool step: {title[:120]}"

    # --- lifecycle -------------------------------------------------------------------------------
    def _prepare_profile(self) -> dict:
        home = self.s.home
        home.mkdir(parents=True, exist_ok=True)
        read_roots = [str((Path(self.meta["workspace"]) / n).resolve()) for n in self.wt.links]
        opts = self.profile.options or {}
        pol = policy_mod.from_config(
            self.ag, worktree=self.wt.cwd, write_scope=opts.get("write_scope", "worktree"),
            read_roots=[Path(r) for r in read_roots], deny_paths=self.cfg["deny_paths"],
            browser=bool(self.ag.get("browser", True)) and bool(opts.get("browser", True)))
        self._browser_enabled = pol.browser
        (self.s.dir / "policy.json").write_text(pol.to_json(), encoding="utf-8")
        install_hook(home, self.s.dir)
        env_mod.seed_home(home, self.ag["copy_from_home"])
        return env_mod.build_env(home, env_passthrough=self.ag["env_passthrough"])

    def _connect(self, env: dict) -> None:
        cmd = [*self.ag["command"], "acp", "--disable-telemetry"]
        if self.ag.get("sandbox_flag", True):
            cmd.append("--sandbox")
        self.client = AcpClient(cmd, cwd=str(self.wt.cwd), env=env, on_request=self.on_request,
                                on_notification=self.on_notification,
                                stderr_path=self.s.dir / "agy-stderr.log",
                                wire_log=self.s.dir / "wire.log" if self.ag.get("wire_log") else None)
        self.client.start()
        self.meta = self.s.update(**pid_fields("agent_pid", self.client.pid))
        init = self.client.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "gemini-bridge", "version": __version__},
        }, timeout=120)
        caps = (init or {}).get("agentCapabilities") or {}
        mcp_servers = [s for s in self.ag.get("mcp_servers", []) if isinstance(s, dict)]
        resume_id = self.meta.get("acp_session_id")
        if resume_id and caps.get("loadSession"):
            self._replaying = True
            try:
                self.client.request("session/load", {"sessionId": resume_id, "cwd": str(self.wt.cwd),
                                                     "mcpServers": mcp_servers}, timeout=180)
                self.acp_sid = resume_id
                self.ev.emit("resumed", acp_session_id=resume_id)
            except AcpError as e:
                self.ev.emit("notice", text=f"could not resume the agy conversation ({e}); starting a new one")
            finally:
                self._replaying = False
        if not self.acp_sid:
            new = self.client.request("session/new", {"cwd": str(self.wt.cwd), "mcpServers": mcp_servers},
                                      timeout=180)
            self.acp_sid = new["sessionId"]
            model = self.meta.get("model") or self.ag.get("model")
            avail = {m.get("modelId") for m in ((new.get("models") or {}).get("availableModels") or [])}
            if model and model in avail:
                try:
                    self.client.request("session/set_model", {"sessionId": self.acp_sid, "modelId": model},
                                        timeout=30)
                except AcpError as e:
                    self.ev.emit("notice", text=f"could not select model {model}: {e}")
            elif model:
                self.ev.emit("notice", text=f"model {model} is not offered by agy; using its default")
            effort = self.ag.get("effort")
            if effort:
                try:
                    self.client.request("session/set_config_option", {
                        "sessionId": self.acp_sid, "configId": "thought_level", "value": effort}, timeout=30)
                except AcpError:
                    pass
        self.meta = self.s.update(acp_session_id=self.acp_sid)

    def _start_server(self, env: dict) -> None:
        """Run the `serve` command. Failing to is fatal, except when resuming: a failed session cannot
        be continued, and the follow-up may not need the app."""
        serve, url = self.meta.get("serve"), self.meta.get("url")
        if not serve:
            return
        ok, detail = self._try_serve(serve, url, env)
        self.ev.emit("serve", ok=ok, url=url, detail=detail)
        if not ok and not self._resuming:
            raise StartupError(f"serve command {serve!r}: {detail}")

    def _try_serve(self, serve: str, url: str | None, env: dict) -> tuple[bool, str]:
        if url and DevServer.port_in_use(url):
            return False, f"another program already answers at {url}; stop it or use a different port"
        self.server = DevServer(serve, self.wt.cwd, env, self.s.dir / "serve.log")
        try:
            self.server.start()
        except (OSError, ValueError) as e:
            return False, f"could not start: {e}"
        self.meta = self.s.update(**pid_fields("serve_pid", self.server.p.pid))
        if url:
            return self.server.wait_ready(url, self.ag["serve_ready_timeout_s"])
        code = self.server.exited_early()
        if code is not None:
            return False, f"exited at once with code {code}; see serve.log in the session dir"
        return True, "started (no url to check)"

    def _start_browser(self) -> None:
        """Isolated Chrome for agy's browser agent (only when it may be needed). Failing to start it
        is fatal only for profiles that are all about the browser."""
        needs = bool(self.profile.options.get("browser_first"))
        wants = needs or self.profile.options.get("write_scope") == "artifacts" or bool(self.meta.get("url"))
        if not (self._browser_enabled and wants):
            return
        exe = find_chrome(self.ag.get("browser_executable"))
        if exe:
            self.chrome = BrowserHost(exe, self.s.home, self.ag["allow_hosts"],
                                      headless=bool(self.ag.get("browser_headless", True)),
                                      log=self.s.dir / "chrome.log")
            try:
                ok, detail = self.chrome.start(on_spawn=lambda pid: self.s.update(**pid_fields("chrome_pid", pid)))
            except OSError as e:
                ok, detail = False, f"could not start Chrome: {e}"
        else:
            ok, detail = False, "Chrome not found; set agent.browser_executable"
        self.ev.emit("browser", ok=ok, detail=detail)
        if not ok and needs and not self._resuming:
            raise StartupError(detail)

    def _harvest(self) -> None:
        """Copy screenshots and other artefacts into the session's artifacts/ folder."""
        self.s.artifacts.mkdir(parents=True, exist_ok=True)
        sources = [self.wt.cwd / policy_mod.ARTIFACTS_DIR]
        # every conversation under this throwaway profile belongs to this session (the browser
        # agent runs as a subagent with its own conversation folder)
        sources.append(self.s.home / ".gemini" / "antigravity-cli" / "brain")
        new = []
        for src in sources:
            if not src.is_dir():
                continue
            for p in src.rglob("*"):
                if not p.is_file() or ".system_generated" in p.parts:
                    continue
                if src != sources[0] and p.suffix.lower() not in IMAGE_EXT:
                    continue
                if p.stat().st_mtime < self.created_ts - 5:
                    continue
                # sub/a.png -> sub__a.png: a flat list, without same-named files replacing each other
                name = "__".join(p.relative_to(src).parts)
                dst = self.s.artifacts / (name if src == sources[0] else f"browser-{name}")
                if dst.exists():
                    a, b = dst.stat(), p.stat()           # copy2 keeps the modification time
                    if a.st_size == b.st_size and abs(a.st_mtime - b.st_mtime) < 0.01:
                        continue
                try:
                    shutil.copy2(p, dst)
                    new.append(dst.name)
                except OSError:
                    pass
        if new:
            self.ev.emit("artifacts", files=new)

    def _run_turn(self, text: str, *, retry_report: bool = True) -> None:
        assert self.client is not None and self.acp_sid
        self.set_state("working")
        with self._lock:
            self._turn_text.clear()
        result: dict = {}

        def call():
            try:
                result["res"] = self.client.request("session/prompt", {
                    "sessionId": self.acp_sid, "prompt": [{"type": "text", "text": text}]},
                    timeout=self.ag["turn_timeout_s"] + 60)
            except AcpError as e:
                result["err"] = e

        t = threading.Thread(target=call, name="acp-prompt", daemon=True)
        t.start()
        deadline = time.monotonic() + self.ag["turn_timeout_s"]
        cancelled_by = None
        while t.is_alive():
            t.join(0.5)
            self._drain_hook_log()
            for item in self.s.take_inbox():
                if item.get("kind") in ("cancel", "close"):
                    cancelled_by = item["kind"]
                    self._cancel()
                    if item["kind"] == "close":
                        self.stop.set()
                elif item.get("kind") == "message":
                    self._deferred.append(item)          # handled after this turn ends
            if self._violation and not cancelled_by:
                cancelled_by = "violation"
                self._cancel()
            if time.monotonic() > deadline and not cancelled_by:
                cancelled_by = "turn_timeout"
                self._cancel()
            if self._session_expired() and not cancelled_by:
                cancelled_by = "session_timeout"
                self._cancel()
        self._flush_message()
        self._drain_hook_log()
        self._harvest()
        err = result.get("err")
        stop = (result.get("res") or {}).get("stopReason") if not err else None

        def end(kind: str = "turn_end") -> None:
            """subturn_end when the bridge itself prompts again; turn_end once the turn is really over."""
            self.ev.emit(kind, stop_reason=stop or cancelled_by or "error", error=str(err) if err else None)
            if kind == "turn_end":
                self._turns += 1
                self.meta = self.s.update(turns=self._turns, last_stop_reason=stop)

        def fail(state: str, **extra) -> None:
            end()
            self.set_state(state, **extra)
            self.stop.set()

        if cancelled_by == "violation":
            return fail("failed", error=self._violation)
        if cancelled_by in ("turn_timeout", "session_timeout"):
            return fail("timed_out", reason=cancelled_by)
        if cancelled_by in ("cancel", "close"):
            return fail("cancelled" if cancelled_by == "cancel" else "closing", reason=cancelled_by)
        if err:
            return fail("failed", error=str(err))
        if self._subagent_live and stop == "end_turn":
            # agy's browser agent runs asynchronously: the turn can end while it is still working.
            # Wait until its tool steps go quiet, then ask the main agent to collect the result.
            self._subagent_live = False
            if not self._wait_subagent_quiet():
                return end()                             # cancelled, closed or timed out
            end("subturn_end")
            return self._run_turn(
                "Your browser subagent has finished or gone quiet. Collect its result "
                "(its messages, or manage_subagents), finish the task, and end with the "
                "final report as a single ```json block.", retry_report=retry_report)
        final = "".join(self._turn_text)
        report, rerr = extract_report(final, self.profile.schema)
        if report is not None:
            self.ev.emit("report", report=report)
            self.meta = self.s.update(report=report, report_error=None)
        elif retry_report and stop == "end_turn" and self.profile.schema is not None:
            self.ev.emit("notice", text=f"final report missing or invalid ({rerr}); asking once to fix it")
            end("subturn_end")
            schema = json.dumps(self.profile.schema, indent=2)
            return self._run_turn("Your final report is missing or does not match the schema "
                                  f"({rerr}). Reply with only the report, as a single ```json fenced block "
                                  f"matching this JSON Schema exactly:\n{schema}", retry_report=False)
        else:
            self.ev.emit("report_invalid", error=rerr)
            self.meta = self.s.update(report_error=rerr)
        end()
        self._set_idle()

    def _wait_subagent_quiet(self, quiet_s: float = 20, cap_s: float = 900) -> bool:
        """True once no tool step has passed the hook for `quiet_s`; False if the session was
        cancelled, closed or ran out of time, with the state already set."""
        self.ev.emit("notice", text="waiting for the browser subagent to finish")
        t0 = time.monotonic()
        self._last_hook_ts = max(self._last_hook_ts, t0)
        while time.monotonic() - t0 < cap_s:
            self._drain_hook_log()
            for item in self.s.take_inbox():
                if item.get("kind") in ("cancel", "close"):
                    self.set_state("cancelled" if item["kind"] == "cancel" else "closing", reason=item["kind"])
                    self.stop.set()
                    return False
                self._deferred.append(item)
            if self._session_expired():
                self.set_state("timed_out", reason="session_timeout")
                self.stop.set()
                return False
            if time.monotonic() - self._last_hook_ts > quiet_s:
                return True
            time.sleep(1)
        return True

    def _cancel(self) -> None:
        if self.client and self.acp_sid:
            try:
                self.client.notify("session/cancel", {"sessionId": self.acp_sid})
            except AcpError:
                pass

    def _session_expired(self) -> bool:
        return time.time() - self.created_ts > self.ag["session_timeout_s"]

    def run(self) -> int:
        self._hb = threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True)
        self._hb.start()
        rc = 0
        try:
            env = self._prepare_profile()
            self._start_server(env)
            self._start_browser()
            self._connect(env)
            pending = self.meta.get("pending_prompt")
            if pending:
                self.meta = self.s.update(pending_prompt=None)
                self._run_turn(pending)
            idle_since = time.monotonic()
            while not self.stop.is_set():
                if self._session_expired():
                    self.set_state("timed_out", reason="session_timeout")
                    break
                self._deferred += self.s.take_inbox()
                handled = False
                while self._deferred:
                    item = self._deferred.pop(0)
                    k = item.get("kind")
                    if k in ("cancel", "close"):
                        self.set_state("cancelled" if k == "cancel" else "closing", reason=k)
                        self.stop.set()
                        break
                    if k == "message" and item.get("text"):
                        self.ev.emit("user", text=str(item["text"])[:MSG_LIMIT])
                        self._run_turn(str(item["text"]))
                        handled = True
                        if self.stop.is_set():
                            break
                if handled:
                    idle_since = time.monotonic()
                if self.stop.is_set():
                    break
                if time.monotonic() - idle_since > self.ag["idle_timeout_s"]:
                    # last look at the inbox and shutdown under one lock: agent_send either posts before
                    # it (and is seen here) or waits, finds no worker, and starts a new one
                    with self.s.inbox_lock():
                        self._deferred = self.s.take_inbox()
                        if self._deferred:
                            continue
                        self.ev.emit("notice", text="worker stopped after being idle; "
                                                    "agent_send resumes the session")
                        self._shutdown()
                    break
                self.stop.wait(0.5)
        except Exception as e:  # noqa: BLE001 - always leave a readable state behind
            rc = 1
            self.ev.emit("error", error=f"{e.__class__.__name__}: {e}",
                         trace=traceback.format_exc()[-2000:])
            try:
                self.set_state("failed", error=f"{e.__class__.__name__}: {e}")
            except Exception:
                pass
        finally:
            self._shutdown()
            try:
                Store(self.cfg.state_dir).log({"op": "agent_worker_exit", "session_id": self.s.id,
                                               "state": self.s.read().get("state"), "rc": rc})
            except Exception:
                pass
        return rc

    def _shutdown(self) -> None:
        """Stop everything this worker started, then mark the session as having no worker."""
        if self._down:
            return
        self._down = True
        self.stop.set()
        if self._hb:
            self._hb.join(timeout=35)       # or it could write one more heartbeat after the last update

        def clear() -> None:
            self.s.update_as(self.token, heartbeat_ts=None, worker_pid=None, agent_pid=None,
                             chrome_pid=None, serve_pid=None)

        for step in (self.client and self.client.kill, self.server and self.server.stop,
                     self.chrome and self.chrome.stop, self._harvest, clear):
            try:
                if step:
                    step()
            except Exception:       # one failure must not leave the rest running
                traceback.print_exc()                      # to worker.log


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (2, 3):
        print("usage: python -m gemini_bridge.agent.worker <state_dir> <session_id> [<token>]", file=sys.stderr)
        return 2
    return Worker(Path(argv[0]), *argv[1:]).run()


if __name__ == "__main__":
    raise SystemExit(main())
