"""The two operations, shared by the CLI and the MCP server.

    ask     a question (+ optional files), optionally continuing a thread
    review  a git diff (working tree or commit range) under a review profile

Every advisor call is stateless. Threads are kept by the bridge and replayed into the prompt.
"""
from __future__ import annotations

import hashlib
import json

from jsonschema import Draft202012Validator

from . import BridgeError
from .adapters import AdvisorRun, make_adapter, parse_json_response
from .config import Config
from .context import Bundle, PathPolicy, collect_diff, collect_files
from .lock import LockTimeout, file_lock
from .profiles import Profile, load_profile, render
from .store import Store, new_id, now_iso

ADVISORY_NOTE = "Advisory only: an independent opinion, not an approval. Verify before acting."


def _validate(profile: Profile, run: AdvisorRun) -> tuple[dict | None, str | None]:
    if run.status != "SUCCESS":
        return None, run.error or run.status
    if profile.schema is None:
        text = run.response_text.strip()
        return ({"text": text}, None) if text else (None, "empty response")
    obj, err = parse_json_response(run.response_text)
    if obj is None:
        return None, err
    errors = sorted(Draft202012Validator(profile.schema).iter_errors(obj), key=lambda e: list(e.path))
    if errors:
        return None, "schema: " + "; ".join(
            f"{'/'.join(map(str, e.path)) or '(root)'}: {e.message[:200]}" for e in errors[:3])
    return obj, None


def _invoke(cfg: Config, store: Store, advisor: str | None, profile: Profile, prompt: str) -> dict:
    """One gated call: global mutex, one fresh retry on invalid output, never coerced.
    No retry after a containment violation, MCP tools loading, a safety block, or a timeout."""
    name, acfg = cfg.advisor(advisor)
    adapter = make_adapter(acfg, cfg.lockdown_deny, cfg["flag_tools"])
    runs: list[AdvisorRun] = []
    attempts: list[dict] = []
    output = err = None
    with file_lock(store.advisor_lock_path, timeout_s=cfg["lock_timeout_s"]) as queue_wait_ms:
        for _ in range(1 + max(0, cfg["retries"])):
            run = adapter.run(prompt, profile.schema)
            output, err = _validate(profile, run)
            runs.append(run)
            attempts.append({"status": run.status, "error": err, "exec_ms": run.exec_ms,
                             "conversation_id": run.conversation_id, "usage": run.usage,
                             "tools_called": run.tools_called})
            if run.containment_violations or run.mcp_tools_loaded or run.safety_blocked:
                output = None
                break
            if output is not None or run.status == "TIMEOUT":
                break
    violations = sorted({v for r in runs for v in r.containment_violations})
    mcp_loaded = sorted({t for r in runs for t in r.mcp_tools_loaded})
    last = runs[-1]
    if violations or mcp_loaded:
        status = "CONTAINMENT_VIOLATION"
        err = "advisor used or loaded tools it must not have: " + ", ".join(violations + mcp_loaded)
    elif last.safety_blocked:
        status, err = "SAFETY_FILTER", "the provider's safety filter blocked this request"
    elif output is not None:
        status = "OK"
    elif last.status == "TIMEOUT":
        status = "TIMEOUT"
    elif last.status == "SUCCESS":
        status = "SCHEMA_INVALID"
    else:
        status = "ADVISOR_ERROR"
    return {
        "status": status,
        "output": output if status == "OK" else None,
        "error": None if status == "OK" else (err or status),
        "advisor": name,
        "model": adapter.model,
        "effort": adapter.effort,
        "queue_wait_ms": queue_wait_ms,
        "exec_ms": last.exec_ms,
        "total_exec_ms": sum(r.exec_ms for r in runs),
        "first_try_valid": attempts[0]["error"] is None and status == "OK" and len(runs) == 1,
        "attempts": attempts,
        "flagged_tools": sorted({t for r in runs for t in r.flagged_tools}),
        "containment_violations": violations,
        "mcp_tools_loaded": mcp_loaded,
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "prompt_bytes": len(prompt.encode("utf-8")),
    }


def _check_prompt(cfg: Config, prompt: str, hint: str) -> None:
    n = len(prompt.encode("utf-8"))
    if n > cfg["max_prompt_bytes"]:
        raise BridgeError(f"prompt is {n} bytes, over the {cfg['max_prompt_bytes']}-byte limit; {hint}")


def _omitted_note(b: Bundle) -> str:
    return ("Not included (by policy or because binary): " + "; ".join(b.omitted)) if b.omitted else ""


def _log_and_reply(cfg: Config, store: Store, op: str, profile: Profile, bundle: Bundle,
                   result: dict, extra: dict) -> dict:
    run_id = extra.pop("run_id", None) or new_id("r")
    record = {"run_id": run_id, "timestamp": now_iso(), "op": op, "profile": profile.name,
              "workspace": str(cfg.workspace), "files": bundle.files, "omitted": bundle.omitted,
              "evidence_sha256": bundle.sha256, "evidence_bytes": bundle.size, **extra,
              **{k: v for k, v in result.items() if k != "output"}}
    if cfg["log_outputs"]:
        record["output"] = result["output"]
    store.log(record)
    reply = {"status": result["status"], "output": result["output"], "error": result["error"],
             "run_id": run_id, "profile": profile.name, "advisor": result["advisor"],
             "model": result["model"], **extra, "files_sent": bundle.files,
             "files_omitted": bundle.omitted, "exec_ms": result["exec_ms"],
             "queue_wait_ms": result["queue_wait_ms"], "flagged_tools": result["flagged_tools"],
             "note": ADVISORY_NOTE}
    if result["containment_violations"] or result["mcp_tools_loaded"]:
        reply["containment_violations"] = result["containment_violations"] + result["mcp_tools_loaded"]
    return reply


def _busy(e: LockTimeout) -> dict:
    return {"status": "BUSY", "output": None, "error": f"another advisor call is still running ({e})"}


def ask(cfg: Config, *, question: str, files: list[str] | None = None, ref: str | None = None,
        thread_id: str | None = None, profile: str | None = None,
        advisor: str | None = None) -> dict:
    question = (question or "").strip()
    if not question:
        raise BridgeError("question is empty")
    prof = load_profile(cfg, profile or cfg["default_profile"])
    if prof.kind != "ask":
        raise BridgeError(f"profile {prof.name!r} is a {prof.kind} profile; use review instead")
    store = Store(cfg.state_dir)
    policy = PathPolicy(cfg.workspace, cfg["deny_paths"])
    bundle = (collect_files(policy, list(files), ref=ref, max_bytes=cfg["max_context_bytes"])
              if files else Bundle(sections={"files": "(none)"}))
    max_rounds = cfg["max_rounds"]
    try:
        with store.threads_lock(cfg["lock_timeout_s"]):
            if thread_id:
                thread = store.load_thread(thread_id)
                if thread is None:
                    raise BridgeError(f"unknown thread_id {thread_id!r}")
                if thread.get("workspace") != str(cfg.workspace):
                    raise BridgeError(f"thread {thread_id!r} belongs to another workspace")
            else:
                thread = {"thread_id": new_id("t"), "workspace": str(cfg.workspace),
                          "created": now_iso(), "rounds": []}
            done = len(thread["rounds"])
            if done >= max_rounds:
                return {"status": "ROUND_LIMIT_EXCEEDED", "output": None, "thread_id": thread["thread_id"],
                        "error": f"thread already has {done} of {max_rounds} rounds; start a new thread",
                        "rounds_used": done, "max_rounds": max_rounds}
            prior = [{"round": r["round"], "question": r["question"], "answer": r["output"]}
                     for r in thread["rounds"]]
            prompt = render(prof.template, {
                "question": question, "files": bundle.sections["files"], "omitted": _omitted_note(bundle),
                "thread": json.dumps(prior, indent=2, ensure_ascii=False) if prior else "(none)",
                "round": done + 1, "max_rounds": max_rounds,
            })
            _check_prompt(cfg, prompt, "pass fewer files or start a new thread")
            result = _invoke(cfg, store, advisor, prof, prompt)
            run_id = new_id("r")
            ok = result["status"] == "OK"
            if ok:
                thread["rounds"].append({"round": done + 1, "run_id": run_id, "timestamp": now_iso(),
                                         "profile": prof.name, "question": question,
                                         "files": bundle.files, "output": result["output"]})
                store.save_thread(thread)
            used = len(thread["rounds"])
            extra = {"run_id": run_id,
                     "thread_id": thread["thread_id"] if (ok or thread_id) else None,
                     "round": done + 1 if ok else None,
                     "rounds_left": max_rounds - used, "question": question}
            reply = _log_and_reply(cfg, store, "ask", prof, bundle, result, extra)
            reply.pop("question", None)
            return reply
    except LockTimeout as e:
        return _busy(e)


def review(cfg: Config, *, base: str = "HEAD", head: str | None = None, focus: str | None = None,
           profile: str | None = None, advisor: str | None = None) -> dict:
    prof = load_profile(cfg, profile or cfg["default_review_profile"])
    if prof.kind != "review":
        raise BridgeError(f"profile {prof.name!r} is an {prof.kind} profile; use ask instead")
    store = Store(cfg.state_dir)
    policy = PathPolicy(cfg.workspace, cfg["deny_paths"])
    b = collect_diff(policy, base=base or "HEAD", head=head,
                     include_files=cfg["review_include_files"], max_bytes=cfg["max_context_bytes"])
    span = {"base": b.meta["base"], "head": b.meta["head"]}
    if not b.files:
        return {"status": "NO_CHANGES", "output": None, "error": "nothing to review in this range",
                **span, "files_omitted": b.omitted}
    prompt = render(prof.template, {
        "diff": b.sections["diff"], "files": b.sections["files"], "focus": (focus or "").strip() or "(none)",
        "base": b.meta["base"][:12],
        "head": b.meta["head"][:12] if head else "working tree (uncommitted changes)",
        "omitted": _omitted_note(b),
    })
    _check_prompt(cfg, prompt, "review a smaller range")
    try:
        result = _invoke(cfg, store, advisor, prof, prompt)
    except LockTimeout as e:
        return _busy(e)
    return _log_and_reply(cfg, store, "review", prof, b, result, {**span, "focus": focus or ""})
