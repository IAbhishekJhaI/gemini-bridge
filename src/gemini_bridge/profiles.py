"""Profiles: a prompt template plus an optional JSON Schema for the advisor's reply.

A profile is a directory holding:
    profile.json   {"kind": "ask" | "review", "description": "...", "schema": "schema.json" | null}
    prompt.md      template with {placeholders}
    schema.json    optional; when present the reply is forced to and validated against it

Lookup order: user profiles (<config dir>/profiles), built-in profiles, then project profiles
(<workspace>/.gemini-bridge/profiles). Project profiles come from the repository and so may
only ADD names; they can never replace a built-in or user profile.
"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from . import BridgeError
from .config import Config, config_dir

NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
# kind -> placeholder it must contain. "agent" profiles drive a delegated, tool-using session
# (see agent/); they carry a prompt and a final-report schema, never permission policy.
KINDS = {"ask": "{question}", "review": "{diff}", "agent": "{task}"}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


class ProfileError(BridgeError):
    pass


@dataclass
class Profile:
    name: str
    kind: str
    description: str
    template: str
    schema: dict | None
    source: str
    options: dict = field(default_factory=dict)   # agent profiles: write_scope, browser (tighten only)

    def summary(self) -> dict:
        return {"name": self.name, "kind": self.kind, "description": self.description,
                "structured": self.schema is not None, "source": self.source}


def _dirs(cfg: Config):
    yield "user", config_dir() / "profiles"
    yield "builtin", resources.files("gemini_bridge") / "profiles"
    yield "project", cfg.workspace / ".gemini-bridge" / "profiles"


def _load_dir(name: str, d, source: str) -> Profile:
    try:
        meta = json.loads(d.joinpath("profile.json").read_text(encoding="utf-8"))
        template = d.joinpath("prompt.md").read_text(encoding="utf-8")
    except FileNotFoundError as e:
        raise ProfileError(f"profile {name!r} ({source}) is missing {e.filename}") from e
    except json.JSONDecodeError as e:
        raise ProfileError(f"profile {name!r}: profile.json is not valid JSON ({e})") from e
    kind = meta.get("kind", "ask")
    if kind not in KINDS:
        raise ProfileError(f"profile {name!r}: kind must be one of {sorted(KINDS)}")
    if KINDS[kind] not in template:
        raise ProfileError(f"profile {name!r}: a {kind} prompt must contain {KINDS[kind]}")
    if "{nonce}" not in template:
        raise ProfileError(f"profile {name!r}: prompt must tag untrusted sections with {{nonce}}")
    schema = None
    if meta.get("schema"):
        sname = str(meta["schema"])
        if "/" in sname or "\\" in sname or sname.startswith("."):
            raise ProfileError(f"profile {name!r}: schema must be a file name in the profile dir")
        try:
            schema = json.loads(d.joinpath(sname).read_text(encoding="utf-8"))
            Draft202012Validator.check_schema(schema)
        except (FileNotFoundError, json.JSONDecodeError, SchemaError) as e:
            raise ProfileError(f"profile {name!r}: bad schema {sname}: {e}") from e
        if schema.get("type") != "object":
            raise ProfileError(f"profile {name!r}: schema top level must be an object")
    options = {}
    if kind == "agent":
        scope = meta.get("write_scope", "worktree")
        if scope not in ("worktree", "artifacts"):
            raise ProfileError(f"profile {name!r}: write_scope must be 'worktree' or 'artifacts'")
        options = {"write_scope": scope, "browser": bool(meta.get("browser", True)),
                   "browser_first": bool(meta.get("browser_first", False))}
    return Profile(name, kind, str(meta.get("description", "")), template, schema, source, options)


def load_profile(cfg: Config, name: str) -> Profile:
    if not NAME.match(name or ""):
        raise ProfileError(f"invalid profile name {name!r}")
    for source, base in _dirs(cfg):
        d = base.joinpath(name)
        if d.is_dir():
            return _load_dir(name, d, source)
    raise ProfileError(f"unknown profile {name!r}; run list_profiles to see what exists")


def list_profiles(cfg: Config) -> list[dict]:
    seen, out = set(), []
    for source, base in _dirs(cfg):
        if not base.is_dir():
            continue
        for d in sorted(base.iterdir(), key=lambda x: x.name):
            if not d.is_dir() or d.name in seen or not NAME.match(d.name):
                continue
            seen.add(d.name)
            try:
                out.append(_load_dir(d.name, d, source).summary())
            except ProfileError as e:
                out.append({"name": d.name, "source": source, "error": str(e)})
    return out


def render(template: str, values: dict[str, str]) -> str:
    """Single-pass substitution. Inserted values are never re-scanned, so content containing
    '{diff}' or a closing tag cannot pull in other sections. Untrusted sections are tagged
    with a random per-call nonce so content cannot fake the end of its own section."""
    vals = {k: str(v) for k, v in values.items()}
    vals.setdefault("nonce", secrets.token_hex(4))
    return _PLACEHOLDER.sub(lambda m: vals.get(m.group(1), m.group(0)), template)
