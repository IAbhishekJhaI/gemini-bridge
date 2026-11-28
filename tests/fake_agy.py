"""Stand-in for the `agy` CLI so the test suite runs anywhere, without Gemini.

Speaks the same stream-json protocol. Behaviour is chosen by markers in the prompt:
    FAKE_REPLY=<json>END     reply with this text
    FAKE_GARBAGE             reply with non-JSON
    FAKE_GARBAGE_ONCE=<path> non-JSON on the first call (counter kept in <path>), valid after
    FAKE_TOOL_DONE           report a write_file step that ran
    FAKE_TOOL_BLOCKED        report a write_file step that the deny rules blocked
    FAKE_SEARCH              report a search_web step that ran
    FAKE_MCP                 advertise an MCP tool at init
    FAKE_FILTER              reply with the provider's safety-filter message
    FAKE_SLEEP               hang (to test the timeout and tree kill)
    FAKE_ERROR               return a non-success result
    FAKE_RECORD=<path>       write argv, env keys and the prompt to <path>
"""
import json
import os
import re
import sys
import time
from pathlib import Path

DEFAULT = {"answer": "ok", "key_points": [], "risks": [], "open_questions": []}


def emit(ev):
    print(json.dumps(ev), flush=True)


def main():
    line = sys.stdin.readline()
    prompt = json.loads(line)["message"]["content"]
    if m := re.search(r"FAKE_RECORD=(\S+)", prompt):
        Path(m.group(1)).write_text(json.dumps({"argv": sys.argv[1:], "env": sorted(os.environ),
                                                "home": os.environ.get("HOME"),
                                                "cwd": os.getcwd(), "prompt": prompt}),
                                    encoding="utf-8")
    tools = ["read_file", "write_file", "run_command"]
    if "FAKE_MCP" in prompt:
        tools.append("mcp__db__query")
    emit({"event": "init", "conversation_id": "fake-1", "init": {"tools": tools}})
    if "FAKE_SLEEP" in prompt:
        time.sleep(120)
    step = 0
    for marker, name, state in (("FAKE_TOOL_DONE", "write_file", "DONE"),
                                ("FAKE_TOOL_BLOCKED", "write_file", "ERROR"),
                                ("FAKE_SEARCH", "search_web", "DONE")):
        if marker in prompt:
            step += 1
            emit({"event": "step_update", "step_update": {"step_type": "tool", "step_index": step,
                                                          "tool_name": name, "state": "ACTIVE"}})
            emit({"event": "step_update", "step_update": {"step_type": "tool", "step_index": step,
                                                          "tool_name": name, "state": state}})
    if "FAKE_ERROR" in prompt:
        emit({"event": "result", "result": {"status": "ERROR", "error": "quota exceeded"}})
        return
    if m := re.search(r"FAKE_REPLY=(.*?)END", prompt, re.S):
        reply = m.group(1)
    elif "FAKE_FILTER" in prompt:
        reply = "This request was blocked by Gemini's filters."
    elif "FAKE_GARBAGE" in prompt and "FAKE_GARBAGE_ONCE" not in prompt:
        reply = "I think it is fine."
    elif m := re.search(r"FAKE_GARBAGE_ONCE=(\S+)", prompt):
        p = Path(m.group(1))
        n = int(p.read_text()) if p.exists() else 0
        p.write_text(str(n + 1))
        reply = "not json" if n == 0 else json.dumps(DEFAULT)
    elif "--json-schema" not in sys.argv:
        reply = "plain **markdown** reply"
    else:
        reply = json.dumps(DEFAULT)
    emit({"event": "result", "result": {"status": "SUCCESS", "response": reply,
                                        "usage": {"input_tokens": len(prompt)}}})


if __name__ == "__main__":
    main()
