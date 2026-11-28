"""Adapter registry. To add a provider, subclass `Adapter` and register it here."""
from __future__ import annotations

from .. import BridgeError
from .agy import AgyAdapter
from .base import Adapter, AdvisorRun, parse_json_response

ADAPTERS: dict[str, type[Adapter]] = {"agy": AgyAdapter}


def make_adapter(advisor_cfg: dict, lockdown_deny: list[str], flag_tools: list[str]) -> Adapter:
    kind = advisor_cfg.get("adapter", "agy")
    if kind not in ADAPTERS:
        raise BridgeError(f"unknown adapter {kind!r} (available: {', '.join(ADAPTERS)})")
    return ADAPTERS[kind](advisor_cfg, lockdown_deny, flag_tools)


__all__ = ["ADAPTERS", "Adapter", "AdvisorRun", "make_adapter", "parse_json_response"]
