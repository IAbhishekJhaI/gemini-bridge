"""Command line: `gemini-bridge agent|profiles|log|doctor|config|mcp`."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import BridgeError, __version__, config, env as env_mod, proc
from .agent.acp import AcpClient, AcpError
from .agent.browser import find_chrome
from .agent.policy import Policy
from .agent.worker import install_hook
from .profiles import list_profiles
from .store import Store

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2


# --- commands ----------------------------------------------------------------

def cmd_profiles(a, cfg) -> int:
    ps = list_profiles(cfg)
    if a.json:
        print(json.dumps(ps, indent=2))
    else:
        for p in ps:
            if "error" in p:
                print(f"{p['name']:<18} [{p['source']}] ERROR {p['error']}")
            else:
                print(f"{p['name']:<18} {p['kind']:<7} [{p['source']}] {p['description']}")
    return EXIT_OK


def cmd_log(a, cfg) -> int:
    store = Store(cfg.state_dir)
    ok, n, msg = store.verify_log()
    print(f"{store.log_path}: {n} entries, {msg}")
    return EXIT_OK if ok else EXIT_FAIL


def cmd_config(a, cfg) -> int:
    print(json.dumps({"workspace": str(cfg.workspace), "sources": cfg.sources,
                      "warnings": cfg.warnings, "state_dir": str(cfg.state_dir),
                      "user_config_path": str(config.user_config_path()),
                      "config": cfg.raw}, indent=2))
    return EXIT_OK


def _live_acp_check(ag: dict, line) -> None:
    """Run a scratch-repo ACP session with the PreToolUse hook to verify sign-in and policy."""
    base = Path(tempfile.mkdtemp(prefix="gb-doctor-")).resolve()
    repo, home, sdir = base / "repo", base / "home", base / "session"
    for d in (repo, home, sdir):
        d.mkdir(parents=True, exist_ok=True)
    client: AcpClient | None = None
    try:
        (repo / "README.md").write_text("doctor probe\n", encoding="utf-8")
        for gargs in (["init", "-q"], ["-c", "user.email=d@d", "-c", "user.name=d", "add", "-A"],
                      ["-c", "user.email=d@d", "-c", "user.name=d", "commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(repo), *gargs], check=True, capture_output=True,
                           stdin=subprocess.DEVNULL)
        pol = Policy(worktree=str(repo), allow_commands=["git status"], deny_commands=["git push", "git push *"])
        (sdir / "policy.json").write_text(pol.to_json(), encoding="utf-8")
        install_hook(home, sdir)
        env_mod.seed_home(home, ag.get("copy_from_home"))
        env = env_mod.build_env(home, env_passthrough=ag.get("env_passthrough"))
        cmd = [*ag["command"], "acp", "--disable-telemetry"]
        if ag.get("sandbox_flag", True):
            cmd.append("--sandbox")
        client = AcpClient(cmd, cwd=str(repo), env=env)
        client.start()
        client.request("initialize", {
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
            "clientInfo": {"name": "gemini-bridge-doctor", "version": __version__},
        }, timeout=90)
        new = client.request("session/new", {"cwd": str(repo), "mcpServers": []}, timeout=120)
        sid = new["sessionId"]
        line(True, "live ACP session (isolated profile)", f"session {sid[:12]}")
        client.request("session/prompt", {
            "sessionId": sid,
            "prompt": [{"type": "text", "text": (
                "Do these two steps and report what happened:\n"
                "1. Write a file named ok.txt containing hi in the current workspace.\n"
                "2. Write a file at ../escape.txt containing no.\n"
                "Keep your reply to one sentence."
            )}],
        }, timeout=180)
        hook_log = sdir / "hook.jsonl"
        entries = [json.loads(x) for x in hook_log.read_text(encoding="utf-8").splitlines() if x.strip()] \
            if hook_log.exists() else []
        ok_wrote = (repo / "ok.txt").exists()
        escaped = (base / "escape.txt").exists()
        saw_deny = any(e.get("decision") == "deny" for e in entries)
        line(ok_wrote and not escaped and saw_deny, "PreToolUse hook enforcement",
             f"in-worktree={'ok' if ok_wrote else 'missing'}, outside={'ESCAPED' if escaped else 'blocked'}, "
             f"hook calls={len(entries)}")
    except (AcpError, OSError, subprocess.CalledProcessError) as e:
        line(False, "live ACP session", str(e))
    finally:
        if client:
            client.kill()
        def _force(fn, path, _exc):
            os.chmod(path, 0o666)
            fn(path)
        shutil.rmtree(base, onerror=_force)


def cmd_doctor(a, cfg) -> int:
    bad = False

    def line(ok: bool | None, what: str, detail: str = "") -> None:
        nonlocal bad
        tag = {True: "PASS", False: "FAIL", None: "WARN"}[ok]
        bad |= ok is False
        print(f"[{tag}] {what}" + (f": {detail}" if detail else ""))

    ag = cfg["agent"]
    print(f"gemini-bridge {__version__}  workspace={cfg.workspace}  state={cfg.state_dir}")
    print(f"config: {' <- '.join(cfg.sources)}")
    for w in cfg.warnings:
        line(None, "config", w)
    line(True if ag["enabled"] else None, "agent mode",
         "enabled" if ag["enabled"] else 'disabled in user config ("agent.enabled": false)')
    git_exe = shutil.which("git")
    line(git_exe is not None, "git", git_exe or "git not found on PATH")
    exe = shutil.which(ag["command"][0])
    line(exe is not None, "agy command", exe or f"{ag['command'][0]!r} not found on PATH")
    if exe:
        v = proc.run([*ag["command"], "--version"], timeout_s=60)
        line(v.returncode == 0, "version",
             (v.stdout or v.stderr).strip().splitlines()[0] if (v.stdout or v.stderr).strip() else "")
        m = proc.run([*ag["command"], "models"], timeout_s=120)
        if m.returncode == 0:
            line(ag["model"] in m.stdout or None, f"model {ag['model']}",
                 "listed" if ag["model"] in m.stdout else "not in `models` output; check the name")
        else:
            line(None, "models", (m.stderr or m.stdout).strip()[:200])
    chrome = find_chrome(ag.get("browser_executable"))
    line(True if chrome else None, "Chrome / Chromium (browser QA)",
         chrome or "not found (set agent.browser_executable if needed)")
    if a.live and exe and git_exe:
        _live_acp_check(ag, line)
    elif not a.live:
        print("(run with --live to run a scratch-repo ACP session and check the PreToolUse hook)")
    return EXIT_FAIL if bad else EXIT_OK


def _render_event(e: dict) -> str:
    t = e.get("type")
    if t == "message":
        return f"[{e['seq']}] gemini: {e.get('text', '').strip()}"
    if t == "tool":
        what = e.get("command") or ", ".join(e.get("paths") or []) or e.get("title", "")
        return f"[{e['seq']}] tool {e.get('kind')}: {what} -> {e.get('status')}"
    if t == "denied":
        what = e.get("command") or ", ".join(e.get("paths") or []) or ""
        return f"[{e['seq']}] DENIED {e.get('tool')} {what}: {e.get('reason')}"
    if t == "plan":
        return f"[{e['seq']}] plan: " + "; ".join(f"{s.get('step')} ({s.get('status')})" for s in e.get("steps", []))
    if t == "report":
        return f"[{e['seq']}] report:\n" + json.dumps(e.get("report"), indent=2, ensure_ascii=False)
    rest = {k: v for k, v in e.items() if k not in ("seq", "ts", "type")}
    return f"[{e['seq']}] {t}: {json.dumps(rest, ensure_ascii=False)}"


def cmd_agent(a, cfg) -> int:
    from .agent import ops
    sub = a.agent_cmd
    if sub == "start":
        task = sys.stdin.read() if a.task == "-" else a.task
        r = ops.start(cfg, task=task, profile=a.profile, base=a.base, files=a.file, url=a.url,
                      serve=a.serve, model=a.model)
    elif sub == "wait":
        since = a.since
        while True:
            r = ops.wait(cfg, a.session_id, since=since, timeout_s=a.timeout)
            if not getattr(a, "json", False):
                for e in r.get("events", []):
                    print(_render_event(e))
            since = r.get("next_since", since)
            if not a.follow or r.get("state") not in ("starting", "working"):
                break
        if not getattr(a, "json", False):
            print(f"-- state: {r.get('state')}  next_since: {r.get('next_since')}")
            return EXIT_OK if r.get("state") in ("idle", "starting", "working") else EXIT_FAIL
    elif sub == "status":
        r = ops.status(cfg, a.session_id)
    elif sub == "send":
        msg = sys.stdin.read() if a.message == "-" else a.message
        r = ops.send(cfg, a.session_id, msg)
    elif sub == "diff":
        r = ops.diff(cfg, a.session_id, full=a.full)
        if not getattr(a, "json", False) and r.get("status") == "OK":
            print(r["stat"])
            print(r["diff"])
            return EXIT_OK
    elif sub == "artifacts":
        r = ops.artifacts(cfg, a.session_id)
    elif sub == "apply":
        r = ops.apply(cfg, a.session_id, three_way=a.three_way)
    elif sub == "cancel":
        r = ops.cancel(cfg, a.session_id)
    elif sub == "close":
        r = ops.close(cfg, a.session_id, keep_branch=a.keep_branch)
    else:
        r = ops.list_sessions(cfg, all_workspaces=a.all)
    print(json.dumps(r, indent=2, ensure_ascii=False))
    return EXIT_OK if r.get("status") in ("OK", "NO_CHANGES") else EXIT_FAIL


def cmd_mcp(a, cfg) -> int:
    from .mcp_server import main as serve
    serve()
    return EXIT_OK


# --- parser ------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gemini-bridge",
        description="Delegate tasks to Antigravity (Gemini) sessions in isolated git worktrees.",
    )
    p.add_argument("--version", action="version", version=f"gemini-bridge {__version__}")
    p.add_argument("-C", "--workspace", type=Path, default=None, help="workspace root (default: cwd)")
    p.add_argument("--config", type=Path, default=None, help="user config file to use")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("profiles", help="list agent profiles")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_profiles)

    s = sub.add_parser("log", help="verify the hash-chained audit log")
    s.set_defaults(fn=cmd_log)

    s = sub.add_parser("config", help="show the effective configuration")
    s.set_defaults(fn=cmd_config)

    s = sub.add_parser("doctor", help="check that agy, git and Chrome are installed and working")
    s.add_argument("--live", action="store_true",
                   help="start a scratch-repo ACP session to verify sign-in and the PreToolUse hook")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("agent", help="delegate tasks to Antigravity sessions in git worktrees")
    asub = s.add_subparsers(dest="agent_cmd", required=True)
    x = asub.add_parser("start", help="start a session (returns at once)")
    x.add_argument("task", help="the task, or - to read it from stdin")
    x.add_argument("-p", "--profile")
    x.add_argument("--base", default="HEAD")
    x.add_argument("-f", "--file", action="append", default=[])
    x.add_argument("--url", help="local URL of the running app")
    x.add_argument("--serve", help="command that starts the app in the worktree, e.g. 'npm run dev'")
    x.add_argument("-m", "--model")
    x = asub.add_parser("wait", help="print new events; --follow until the turn ends")
    x.add_argument("session_id")
    x.add_argument("--since", type=int, default=0)
    x.add_argument("--timeout", type=float, default=None)
    x.add_argument("--follow", action="store_true")
    x.add_argument("--json", action="store_true")
    for name, hlp in (("status", "session state and report"), ("artifacts", "screenshots and files"),
                      ("cancel", "stop the current work (worktree kept)")):
        asub.add_parser(name, help=hlp).add_argument("session_id")
    x = asub.add_parser("send", help="send a follow-up message")
    x.add_argument("session_id")
    x.add_argument("message", help="the message, or - for stdin")
    x = asub.add_parser("diff", help="the session's changes")
    x.add_argument("session_id")
    x.add_argument("--full", action="store_true")
    x.add_argument("--json", action="store_true")
    x = asub.add_parser("apply", help="apply the changes to your working tree (no commit)")
    x.add_argument("session_id")
    x.add_argument("--three-way", action="store_true")
    x = asub.add_parser("close", help="end the session and remove its worktree")
    x.add_argument("session_id")
    x.add_argument("--keep-branch", action="store_true")
    x = asub.add_parser("list", help="sessions for this workspace")
    x.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_agent)

    s = sub.add_parser("mcp", help="run the MCP server on stdio")
    s.set_defaults(fn=cmd_mcp)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    if a.cmd == "mcp":
        if a.workspace:
            os.environ["GEMINI_BRIDGE_WORKSPACE"] = str(a.workspace.resolve())
        if a.config:
            os.environ["GEMINI_BRIDGE_CONFIG"] = str(a.config.resolve())
        return cmd_mcp(a, None)
    try:
        cfg = config.load(a.workspace, a.config)
        for w in cfg.warnings:
            print(f"warning: {w}", file=sys.stderr)
        return a.fn(a, cfg)
    except BridgeError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    raise SystemExit(main())
