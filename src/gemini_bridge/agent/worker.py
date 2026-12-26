"""Detached worker that owns one agent session: `python -m gemini_bridge.agent.worker <state_dir> <id>`.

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
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

from jsonschema import Draft202012Validator

from .. import config as config_mod, env as env_mod, proc
from ..profiles import load_profile
from ..store import Store
from . import policy as policy_mod
from .acp import AcpClient, AcpError
from .browser import BrowserHost, find_chrome
from .session import EventWriter, Session
from .worktree import Worktree

HEARTBEAT_S = 5
MSG_LIMIT = 20_000
_JSON_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)
POLICED_KINDS = {"edit", "delete", "move", "execute", "fetch", "read", "search", "other"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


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
        argv = shlex.split(self.cmd, posix=os.name != "nt")
        exe = shutil.which(argv[0], path=self.env.get("PATH")) or argv[0]
        kwargs: dict = {"start_new_session": True} if os.name != "nt" else {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        self._fh = open(self.log, "ab")
        self.p = subprocess.Popen([exe, *argv[1:]], cwd=str(self.cwd), env=self.env,
                                  stdin=subprocess.DEVNULL, stdout=self._fh, stderr=subprocess.STDOUT,
                                  **kwargs)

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
            self._fh.close()
        except Exception:
            pass


# --- the worker ----------------------------------------------------------------------------------

class Worker:
    def __init__(self, state_dir: Path, session_id: str):
        self.store_root = state_dir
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
        self._hook_ids: set[str] = set()
        self._hook_offset = 0
        self._violation: str | None = None
        self._deferred: list[dict] = []
        self._subagent_live = False
        self._last_hook_ts = 0.0
        self._usage: dict = {}
        self._lock = threading.Lock()
        self.created_ts = float(self.meta.get("created_ts") or time.time())

    # --- bookkeeping ---------------------------------------------------------------------------
    def set_state(self, state: str, **extra) -> None:
        self.meta = self.s.update(state=state, **extra)
        self.ev.emit("state", state=state, **{k: v for k, v in extra.items() if k in ("error", "reason")})

    def _heartbeat(self) -> None:
        while not self.stop.is_set():
            try:
                fields = {"heartbeat_ts": time.time(), "worker_pid": os.getpid()}
                if self._usage:
                    fields["usage"] = self._usage
                self.s.update(**fields)
            except Exception:
                pass
            self.stop.wait(HEARTBEAT_S)

    def _flush_message(self) -> None:
        with self._lock:
            text = "".join(self._buf).strip()
            self._buf.clear()
        if text:
            self.ev.emit("message", text=text[:MSG_LIMIT], truncated=len(text) > MSG_LIMIT)

    def _drain_hook_log(self) -> None:
        p = self.s.dir / "hook.jsonl"
        if not p.exists():
            return
        with open(p, encoding="utf-8") as f:
            f.seek(self._hook_offset)
            chunk = f.read()
            self._hook_offset = f.tell()
        for line in chunk.splitlines():
            try:
                h = json.loads(line)
            except json.JSONDecodeError:
                continue
            if h.get("id"):
                self._hook_ids.add(_bare_id(h["id"]))
            self._last_hook_ts = time.monotonic()
            if h.get("name") == "invoke_subagent" and h.get("decision") == "allow":
                self._subagent_live = True
            if h.get("decision") == "deny":
                args = h.get("args") or {}
                self.ev.emit("denied", tool=h.get("name"), reason=h.get("reason"),
                             command=args.get("CommandLine"),
                             paths=policy_mod.Policy.paths_in(args)[:3])
                self.meta = self.s.update(denied_count=int(self.meta.get("denied_count", 0)) + 1)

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
                self._hook_ids.add(_bare_id(tc["toolCallId"]))
            if decision == "deny":
                self.ev.emit("denied", tool=tc.get("title"), reason=reason, via="acp")
            if pick is None:
                return {"outcome": {"outcome": "cancelled"}}
            return {"outcome": {"outcome": "selected", "optionId": pick["optionId"]}}
        if method in ("fs/read_text_file", "fs/write_text_file"):
            pol = policy_mod.Policy.load(self.s.dir / "policy.json")
            path = str(params.get("path") or "")
            if method == "fs/read_text_file":
                if pol.check_read([path])[0] != "allow":
                    raise AcpError(f"read denied by bridge policy: {path}", -32602)
                return {"content": Path(path).read_text(encoding="utf-8", errors="replace")}
            if pol.check_write([path])[0] != "allow":
                raise AcpError(f"write denied by bridge policy: {path}", -32602)
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(str(params.get("content", "")), encoding="utf-8")
            return None
        raise AcpError(f"method not supported by gemini-bridge: {method}", -32601)

    def on_notification(self, method: str, params: dict) -> None:
        if method != "session/update":
            return
        u = params.get("update") or {}
        kind = u.get("sessionUpdate")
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
                     paths=policy_mod.Policy.paths_in(raw)[:3], exit_code=exit_code,
                     error=(err or None) and err[:500])
        # backstop: a completed tool step the policy hook never saw
        time.sleep(0)       # let a racing hook line land
        self._drain_hook_log()
        if rec.get("status") == "completed" and rec.get("kind") in POLICED_KINDS \
                and _bare_id(rec["id"]) not in self._hook_ids and title != "Run update_steps":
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
        self.meta = self.s.update(agent_pid=self.client.pid)
        init = self.client.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "gemini-bridge", "version": "0.2"},
        }, timeout=120)
        caps = (init or {}).get("agentCapabilities") or {}
        mcp_servers = [s for s in self.ag.get("mcp_servers", []) if isinstance(s, dict)]
        resume_id = self.meta.get("acp_session_id")
        if resume_id and caps.get("loadSession"):
            try:
                self.client.request("session/load", {"sessionId": resume_id, "cwd": str(self.wt.cwd),
                                                     "mcpServers": mcp_servers}, timeout=180)
                self.acp_sid = resume_id
                self.ev.emit("resumed", acp_session_id=resume_id)
            except AcpError as e:
                self.ev.emit("notice", text=f"could not resume the agy conversation ({e}); starting a new one")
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
        serve, url = self.meta.get("serve"), self.meta.get("url")
        if not serve:
            return
        self.server = DevServer(serve, self.wt.cwd, env, self.s.dir / "serve.log")
        try:
            self.server.start()
        except (OSError, ValueError) as e:
            self.ev.emit("serve", ok=False, detail=f"could not start {serve!r}: {e}")
            return
        if url:
            ok, detail = self.server.wait_ready(url, self.ag["serve_ready_timeout_s"])
            self.ev.emit("serve", ok=ok, url=url, detail=detail)
        else:
            self.ev.emit("serve", ok=True, detail="started (no url to check)")

    def _start_browser(self) -> None:
        """Isolated, loopback-only Chrome for agy's browser agent (only when it may be needed)."""
        wants = self.profile.options.get("write_scope") == "artifacts" or bool(self.meta.get("url"))
        if not (self._browser_enabled and wants):
            return
        exe = find_chrome(self.ag.get("browser_executable"))
        if not exe:
            self.ev.emit("browser", ok=False, detail="Chrome not found; set agent.browser_executable")
            return
        self.chrome = BrowserHost(exe, self.s.home, self.ag["allow_hosts"],
                                  headless=bool(self.ag.get("browser_headless", True)),
                                  log=self.s.dir / "chrome.log")
        ok, detail = self.chrome.start()
        self.ev.emit("browser", ok=ok, detail=detail)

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
                dst = self.s.artifacts / (p.name if src == sources[0] else f"browser-{p.name}")
                if dst.exists() and dst.stat().st_size == p.stat().st_size:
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
        self.ev.emit("turn_end", stop_reason=stop or cancelled_by or "error",
                     error=str(err) if err else None)
        self.meta = self.s.update(turns=int(self.meta.get("turns", 0)) + 1, last_stop_reason=stop)
        if cancelled_by == "violation":
            self.set_state("failed", error=self._violation)
            self.stop.set()
            return
        if cancelled_by in ("turn_timeout", "session_timeout"):
            self.set_state("timed_out", reason=cancelled_by)
            self.stop.set()
            return
        if cancelled_by in ("cancel", "close"):
            self.set_state("cancelled" if cancelled_by == "cancel" else "closing", reason=cancelled_by)
            self.stop.set()
            return
        if err:
            self.set_state("failed", error=str(err))
            self.stop.set()
            return
        if self._subagent_live and stop == "end_turn":
            # agy's browser agent runs asynchronously: the turn can end while it is still working.
            # Wait until its tool steps go quiet, then ask the main agent to collect the result.
            self._subagent_live = False
            if self._wait_subagent_quiet():
                self._run_turn("Your browser subagent has finished or gone quiet. Collect its result "
                               "(its messages, or manage_subagents), finish the task, and end with the "
                               "final report as a single ```json block.", retry_report=retry_report)
                return
        final = "".join(self._turn_text)
        report, rerr = extract_report(final, self.profile.schema)
        if report is not None:
            self.ev.emit("report", report=report)
            self.meta = self.s.update(report=report, report_error=None)
        elif retry_report and stop == "end_turn" and self.profile.schema is not None:
            self.ev.emit("notice", text=f"final report missing or invalid ({rerr}); asking once to fix it")
            schema = json.dumps(self.profile.schema, indent=2)
            self._run_turn("Your final report is missing or does not match the schema "
                           f"({rerr}). Reply with only the report, as a single ```json fenced block "
                           f"matching this JSON Schema exactly:\n{schema}", retry_report=False)
            return
        else:
            self.ev.emit("report_invalid", error=rerr)
            self.meta = self.s.update(report_error=rerr)
        self.set_state("idle")

    def _wait_subagent_quiet(self, quiet_s: float = 20, cap_s: float = 900) -> bool:
        """True once no tool step has passed the hook for `quiet_s`; False if cancelled/closed."""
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
            if time.monotonic() - self._last_hook_ts > quiet_s or self._session_expired():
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
        hb = threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True)
        hb.start()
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
                items = self._deferred + self.s.take_inbox()
                self._deferred = []
                handled = False
                for item in items:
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
                    self.ev.emit("notice", text="worker stopped after being idle; agent_send resumes the session")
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
            self.stop.set()
            if self.client:
                self.client.kill()
            if self.server:
                self.server.stop()
            if self.chrome:
                self.chrome.stop()
            try:
                self._harvest()
            except Exception:
                pass
            try:
                self.s.update(heartbeat_ts=None, worker_pid=None, agent_pid=None)
            except Exception:
                pass
            try:
                Store(self.cfg.state_dir).log({"op": "agent_worker_exit", "session_id": self.s.id,
                                               "state": self.s.read().get("state"), "rc": rc})
            except Exception:
                pass
        return rc


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python -m gemini_bridge.agent.worker <state_dir> <session_id>", file=sys.stderr)
        return 2
    return Worker(Path(argv[0]), argv[1]).run()


if __name__ == "__main__":
    raise SystemExit(main())
