"""Gemini via the Antigravity CLI (`agy`) in headless print mode, on a throwaway profile.

Every run:
  * gets a fresh temporary HOME / USERPROFILE, so no MCP servers, memory or settings from the
    user's real profile load, and runs never see each other;
  * gets a minimal environment (no tokens or keys from the parent process);
  * has every file, shell, URL, MCP and unsandboxed tool denied via --settings permissions;
  * receives the whole prompt (including any file contents) on stdin.
See docs/agy-notes.md for how this was verified.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path, PurePosixPath

from .. import BridgeError, proc
from .base import Adapter, AdvisorRun

WINDOWS_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATH", "PATHEXT",
               "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "OS", "TEMP", "TMP")
POSIX_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "USER", "LOGNAME", "SHELL", "TERM")
SAFETY_MARKER = "blocked by Gemini's filters"


class AgyAdapter(Adapter):

    def build_cmd(self, schema_path: Path | None) -> list[str]:
        settings = json.dumps({"permissions": {"deny": self.lockdown_deny}})
        timeout = int(self.cfg.get("timeout_s", 600))
        cmd = [*self.cfg["command"], "-p", "",
               "--input-format", "stream-json", "--output-format", "stream-json",
               "--print-timeout", f"{timeout}s", "--settings", settings]
        if self.model:
            cmd += ["--model", self.model]
        if self.effort:
            cmd += ["--effort", self.effort]
        if schema_path is not None:
            cmd += ["--json-schema", str(schema_path)]
        if self.cfg.get("sandbox_flag", True):
            cmd.append("--sandbox")
        return cmd

    def _seed_home(self, home: Path) -> None:
        """Copy files that auth needs on some platforms (opt-in, e.g. an OAuth token file)."""
        real = Path.home()
        for rel in self.cfg.get("copy_from_home", []):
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

    def build_env(self, home: Path) -> dict:
        env = self._minimal() if self.cfg.get("minimal_env", True) else dict(os.environ)
        if not self.cfg.get("fresh_profile", True):
            if "USERPROFILE" in os.environ:          # agy needs a home to find its own login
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

    def _minimal(self) -> dict:
        keep = WINDOWS_ENV if os.name == "nt" else POSIX_ENV
        env = {k: os.environ[k] for k in keep if k in os.environ}
        for k in self.cfg.get("env_passthrough", []):     # only what auth is proven to need
            if k in os.environ:
                env[k] = os.environ[k]
        return env

    def run(self, prompt: str, schema: dict | None) -> AdvisorRun:
        base = Path(tempfile.mkdtemp(prefix="gemini-bridge-"))
        home, ws = base / "home", base / "ws"
        home.mkdir()
        ws.mkdir()
        schema_path = None
        if schema is not None:
            schema_path = base / "schema.json"
            schema_path.write_text(json.dumps(schema), encoding="utf-8")
        line = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}},
                          ensure_ascii=False)
        try:
            self._seed_home(home)
            pr = proc.run(self.build_cmd(schema_path), stdin=line + "\n", cwd=str(ws),
                          env=self.build_env(home),
                          timeout_s=int(self.cfg.get("timeout_s", 600)) + float(self.cfg.get("kill_grace_s", 30)))
        except FileNotFoundError as e:
            return AdvisorRun(status="ERROR", error=f"advisor command not found: {self.cfg['command'][0]!r} ({e})")
        finally:
            shutil.rmtree(base, ignore_errors=True)
        return self.parse(pr)

    def parse(self, pr: proc.ProcResult) -> AdvisorRun:
        run = AdvisorRun(status="ERROR", exec_ms=pr.exec_ms)
        if pr.timed_out:
            run.status, run.error = "TIMEOUT", "process tree killed after timeout"
        result, steps = None, {}
        for raw in pr.stdout.splitlines():
            try:
                ev = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("event")
            body = ev.get(kind) if isinstance(ev.get(kind), dict) else {}
            if kind == "init":
                run.conversation_id = ev.get("conversation_id") or body.get("conversation_id")
                run.mcp_tools_loaded = [t for t in body.get("tools", [])
                                        if isinstance(t, str) and t.startswith(("mcp__", "mcp_"))]
            elif kind == "step_update" and body.get("step_type") == "tool":
                # track each tool step from its first event to its last
                key = body.get("step_index", len(steps))
                s = steps.setdefault(key, {"name": body.get("tool_name", "?"), "state": None})
                s["state"] = body.get("state")
            elif kind == "result":
                result = body
        for s in steps.values():
            run.tools_called.append({"name": s["name"], "state": s["state"]})
            if s["name"] in self.flag_tools:
                run.flagged_tools.append(s["name"])
            elif s["state"] != "ERROR":          # ran, or started and was never blocked
                run.containment_violations.append(s["name"])
        if result is not None and not pr.timed_out:
            run.status = "SUCCESS" if result.get("status") == "SUCCESS" else "ERROR"
            run.response_text = result.get("response") or ""
            run.usage = result.get("usage") or {}
            run.conversation_id = result.get("conversation_id") or run.conversation_id
            if run.status != "SUCCESS":
                run.error = result.get("error") or "advisor returned a non-success result"
        elif result is None and not pr.timed_out:
            run.error = (pr.stderr or pr.stdout)[-800:].strip() or f"no result event (exit {pr.returncode})"
        if SAFETY_MARKER in run.response_text:
            run.safety_blocked = True
        return run
