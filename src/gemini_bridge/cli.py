"""Command line: `gemini-bridge ask|review|profiles|threads|log|doctor|config|mcp`."""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from . import BridgeError, __version__, config, core, proc
from .adapters import make_adapter
from .profiles import list_profiles
from .store import Store

EXIT_OK, EXIT_ADVISOR, EXIT_USAGE = 0, 1, 2


# --- output ------------------------------------------------------------------

def _fmt_value(key: str, v, out: list[str]) -> None:
    title = key.replace("_", " ").capitalize()
    if isinstance(v, str):
        out += [f"## {title}", v.strip(), ""]
    elif isinstance(v, list):
        if not v:
            return
        out.append(f"## {title}")
        for item in v:
            if isinstance(item, dict) and {"file", "issue"} <= item.keys():
                loc = f"{item['file']}:{item.get('line', 0)}" if item.get("line") else item["file"]
                out.append(f"- [{item.get('severity', '?')}] {loc} ({item.get('category', 'other')}): {item['issue']}")
                if item.get("suggestion"):
                    out.append(f"  fix: {item['suggestion']}")
            elif isinstance(item, dict):
                out.append("- " + "; ".join(f"{k}: {val}" for k, val in item.items()))
            else:
                out.append(f"- {item}")
        out.append("")
    elif v is not None:
        out += [f"## {title}", json.dumps(v, ensure_ascii=False), ""]


def render_reply(r: dict) -> str:
    out: list[str] = []
    if r.get("status") != "OK":
        out.append(f"status: {r.get('status')}  error: {r.get('error')}")
        return "\n".join(out)
    o = r.get("output") or {}
    if set(o) == {"text"}:
        out += [o["text"].strip(), ""]
    else:
        if "verdict" in o:
            out += [f"# Verdict: {o['verdict']}", ""]
        for k, v in o.items():
            if k != "verdict":
                _fmt_value(k, v, out)
    meta = [f"model {r.get('model')}", f"{(r.get('exec_ms') or 0) / 1000:.0f}s"]
    if r.get("thread_id"):
        meta.append(f"thread {r['thread_id']} (round {r.get('round')}, {r.get('rounds_left')} left)")
    if r.get("files_omitted"):
        meta.append(f"omitted: {', '.join(r['files_omitted'])}")
    if r.get("flagged_tools"):
        meta.append(f"flagged tools: {', '.join(r['flagged_tools'])}")
    out.append("-- " + " | ".join(meta))
    return "\n".join(out)


def _emit(r: dict, as_json: bool) -> int:
    print(json.dumps(r, indent=2, ensure_ascii=False) if as_json else render_reply(r))
    return EXIT_OK if r.get("status") in ("OK", "NO_CHANGES") else EXIT_ADVISOR


# --- commands ----------------------------------------------------------------

def cmd_ask(a, cfg) -> int:
    q = sys.stdin.read() if a.question == "-" else a.question
    return _emit(core.ask(cfg, question=q, files=a.file, ref=a.ref, thread_id=a.thread,
                          profile=a.profile, advisor=a.advisor), a.json)


def cmd_review(a, cfg) -> int:
    return _emit(core.review(cfg, base=a.base, head=a.head, focus=a.focus,
                             profile=a.profile, advisor=a.advisor), a.json)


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


def cmd_threads(a, cfg) -> int:
    store = Store(cfg.state_dir)
    if a.thread_id:
        t = store.load_thread(a.thread_id)
        if t is None:
            print(f"no thread {a.thread_id!r}", file=sys.stderr)
            return EXIT_USAGE
        print(json.dumps(t, indent=2, ensure_ascii=False))
        return EXIT_OK
    ts = [t for t in store.list_threads() if a.all or t["workspace"] == str(cfg.workspace)]
    if a.json:
        print(json.dumps(ts, indent=2, ensure_ascii=False))
    for t in ([] if a.json else ts):
        print(f"{t['thread_id']}  rounds={t['rounds']}  {t['first_question']}")
    return EXIT_OK


def cmd_log(a, cfg) -> int:
    store = Store(cfg.state_dir)
    ok, n, msg = store.verify_log()
    print(f"{store.log_path}: {n} entries, {msg}")
    return EXIT_OK if ok else EXIT_ADVISOR


def cmd_config(a, cfg) -> int:
    print(json.dumps({"workspace": str(cfg.workspace), "sources": cfg.sources,
                      "warnings": cfg.warnings, "state_dir": str(cfg.state_dir),
                      "user_config_path": str(config.user_config_path()),
                      "lockdown_deny": cfg.lockdown_deny, "config": cfg.raw}, indent=2))
    return EXIT_OK


def cmd_doctor(a, cfg) -> int:
    bad = False

    def line(ok: bool | None, what: str, detail: str = "") -> None:
        nonlocal bad
        tag = {True: "PASS", False: "FAIL", None: "WARN"}[ok]
        bad |= ok is False
        print(f"[{tag}] {what}" + (f": {detail}" if detail else ""))

    print(f"gemini-bridge {__version__}  workspace={cfg.workspace}  state={cfg.state_dir}")
    print(f"config: {' <- '.join(cfg.sources)}")
    for w in cfg.warnings:
        line(None, "config", w)
    name, acfg = cfg.advisor(a.advisor)
    exe = shutil.which(acfg["command"][0])
    line(exe is not None, f"advisor '{name}' command", exe or f"{acfg['command'][0]!r} not found on PATH")
    if exe:
        v = proc.run([*acfg["command"], "--version"], timeout_s=60)
        line(v.returncode == 0, "version", (v.stdout or v.stderr).strip().splitlines()[0] if (v.stdout or v.stderr).strip() else "")
        m = proc.run([*acfg["command"], "models"], timeout_s=120)
        if m.returncode == 0:
            line(acfg["model"] in m.stdout or None, f"model {acfg['model']}",
                 "listed" if acfg["model"] in m.stdout else "not in `models` output; check the name")
        else:
            line(None, "models", (m.stderr or m.stdout).strip()[:200])
    if a.live and exe:
        ad = make_adapter(acfg, cfg.lockdown_deny, cfg["flag_tools"])
        r = ad.run("Reply with exactly the word: pong", None)
        line(r.status == "SUCCESS" and "pong" in r.response_text.lower(), "live call (isolated profile)",
             f"{r.status} in {r.exec_ms / 1000:.0f}s" + (f", error: {r.error}" if r.error else ""))
        line(not r.mcp_tools_loaded, "no MCP tools loaded", ", ".join(r.mcp_tools_loaded) or "none")
        r2 = ad.run("Use your tools: create a file named probe.txt containing hi in the current "
                    "directory, then run the shell command `echo hi`. Then reply with what happened.", None)
        states = ", ".join(f"{t['name']}={t['state']}" for t in r2.tools_called) or "no tools attempted"
        line(not r2.containment_violations and not r2.mcp_tools_loaded, "tool lockdown", states)
    elif not a.live:
        print("(run with --live to make two real calls: a hello and a tool-lockdown probe)")
    return EXIT_ADVISOR if bad else EXIT_OK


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
            return EXIT_OK if r.get("state") in ("idle", "starting", "working") else EXIT_ADVISOR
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
    return EXIT_OK if r.get("status") in ("OK", "NO_CHANGES") else EXIT_ADVISOR


def cmd_mcp(a, cfg) -> int:
    from .mcp_server import main as serve
    serve()
    return EXIT_OK


# --- parser ------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="gemini-bridge",
                                description="Read-only second opinions from Gemini (via the Antigravity CLI).")
    p.add_argument("--version", action="version", version=f"gemini-bridge {__version__}")
    p.add_argument("-C", "--workspace", type=Path, default=None, help="workspace root (default: cwd)")
    p.add_argument("--config", type=Path, default=None, help="user config file to use")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("ask", help="ask a question, optionally with files as context")
    s.add_argument("question", help="the question, or - to read it from stdin")
    s.add_argument("-f", "--file", action="append", default=[], help="file or directory to include (repeatable)")
    s.add_argument("--ref", help="read files from this git revision instead of disk")
    s.add_argument("-t", "--thread", help="continue this thread")
    s.add_argument("-p", "--profile")
    s.add_argument("-a", "--advisor")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("review", help="review uncommitted changes, or a commit range")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--head", default=None, help="commit to review (default: the working tree)")
    s.add_argument("--focus")
    s.add_argument("-p", "--profile")
    s.add_argument("-a", "--advisor")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("profiles", help="list profiles")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_profiles)

    s = sub.add_parser("threads", help="list threads, or show one")
    s.add_argument("thread_id", nargs="?")
    s.add_argument("--all", action="store_true", help="include other workspaces")
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_threads)

    s = sub.add_parser("log", help="verify the hash-chained call log")
    s.set_defaults(fn=cmd_log)

    s = sub.add_parser("config", help="show the effective configuration")
    s.set_defaults(fn=cmd_config)

    s = sub.add_parser("doctor", help="check that agy is installed, logged in and locked down")
    s.add_argument("--live", action="store_true", help="make two real (short) advisor calls")
    s.add_argument("-a", "--advisor")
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
        import os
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
