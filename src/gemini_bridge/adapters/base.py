"""Provider-neutral advisor interface. An adapter runs ONE stateless, tool-less turn."""
from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass
class AdvisorRun:
    status: str                      # SUCCESS | ERROR | TIMEOUT
    response_text: str = ""
    tools_called: list[dict] = field(default_factory=list)   # {"name", "state"}
    flagged_tools: list[str] = field(default_factory=list)   # allowed but worth surfacing
    containment_violations: list[str] = field(default_factory=list)
    mcp_tools_loaded: list[str] = field(default_factory=list)
    safety_blocked: bool = False
    conversation_id: str | None = None
    usage: dict = field(default_factory=dict)
    exec_ms: int = 0
    error: str | None = None


_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.S)


def parse_json_response(text: str) -> tuple[dict | None, str | None]:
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


class Adapter(ABC):
    def __init__(self, cfg: dict, lockdown_deny: list[str], flag_tools: list[str]):
        self.cfg = cfg
        self.lockdown_deny = list(lockdown_deny)
        self.flag_tools = list(flag_tools)

    @property
    def model(self) -> str:
        return str(self.cfg.get("model") or "")

    @property
    def effort(self) -> str:
        return str(self.cfg.get("effort") or "")

    @abstractmethod
    def run(self, prompt: str, schema: dict | None) -> AdvisorRun:
        """One stateless, read-only turn. `schema` (JSON Schema) forces structured output."""
