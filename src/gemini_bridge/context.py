"""Collect the material the advisor sees: files from the workspace, or a git diff.

The advisor has no file access of its own. Everything it gets is gathered here, under a
path policy: inside the workspace only (after resolving symlinks), regular text files only,
and never anything matching `deny_paths` (.git, .env*, keys, credentials...).
"""
from __future__ import annotations

import fnmatch
import hashlib
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import BridgeError

SYMLINK, GITLINK = "120000", "160000"
REGULAR = ("100644", "100755")


class ContextError(BridgeError):
    pass


@dataclass
class Bundle:
    sections: dict[str, str]
    files: list[str] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)
    meta: dict[str, str] = field(default_factory=dict)

    @property
    def size(self) -> int:
        return sum(len(v.encode("utf-8")) for v in self.sections.values())

    @property
    def sha256(self) -> str:
        h = hashlib.sha256()
        for k in sorted(self.sections):
            h.update(k.encode() + b"\0" + self.sections[k].encode("utf-8") + b"\0")
        return h.hexdigest()


# --- git helpers ---------------------------------------------------------------

def git(root: Path, *args: str) -> bytes:
    # stdin=DEVNULL: never inherit an MCP server's stdio pipe (hangs git on Windows)
    try:
        p = subprocess.run(["git", "-C", str(root), "--literal-pathspecs", *args],
                           capture_output=True, stdin=subprocess.DEVNULL)
    except FileNotFoundError as e:
        raise ContextError("git is not installed or not on PATH") from e
    if p.returncode != 0:
        raise ContextError(f"git {' '.join(args)}: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def is_git_repo(root: Path) -> bool:
    try:
        return git(root, "rev-parse", "--is-inside-work-tree").strip() == b"true"
    except ContextError:
        return False


def resolve_commit(root: Path, rev: str) -> str:
    if not rev or rev.startswith("-"):
        raise ContextError(f"invalid revision {rev!r}")
    return git(root, "rev-parse", "--verify", "--end-of-options", f"{rev}^{{commit}}").decode().strip()


def _text(blob: bytes) -> str | None:
    if b"\x00" in blob[:8000]:
        return None
    return blob.decode("utf-8", errors="replace")


def _read_inside(root: Path, rel: str) -> str | None:
    """Text of a working-tree file, or None if binary, missing, or it resolves outside root."""
    full = root / rel
    try:
        full.resolve().relative_to(root)
    except ValueError:
        return None
    return _text(full.read_bytes()) if full.is_file() else None


# --- path policy ---------------------------------------------------------------

class PathPolicy:
    def __init__(self, root: Path, deny: list[str]):
        self.root = root.resolve()
        self.deny = [d.lower() for d in deny]

    def denied(self, rel: str) -> bool:
        parts = PurePosixPath(rel).parts
        return any(fnmatch.fnmatchcase(part.lower(), pat) for part in parts for pat in self.deny)

    def check_rel(self, rel: str) -> str:
        pp = PurePosixPath(rel.replace("\\", "/"))
        if pp.is_absolute() or ".." in pp.parts or not pp.parts or str(pp) == ".":
            raise ContextError(f"unsafe path {rel!r}")
        if self.denied(pp.as_posix()):
            raise ContextError(f"denied path {rel!r} (matches deny_paths)")
        return pp.as_posix()

    def resolve(self, p: str) -> tuple[Path, str]:
        """Resolve a user-supplied path (relative to the workspace, or absolute inside it)."""
        cand = Path(p)
        full = (cand if cand.is_absolute() else self.root / cand).resolve()
        try:
            rel = full.relative_to(self.root).as_posix()
        except ValueError:
            raise ContextError(f"path outside the workspace: {p!r}") from None
        if rel == ".":
            return full, "."
        # check both the path as given and where it really points
        given = Path(p)
        if not given.is_absolute() and self.denied(given.as_posix().replace("\\", "/")):
            raise ContextError(f"denied path {p!r} (matches deny_paths)")
        return full, self.check_rel(rel)


# --- files ---------------------------------------------------------------------

def _list_dir(policy: PathPolicy, rel: str, in_git: bool) -> list[str]:
    if in_git:
        out = git(policy.root, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                  "--", rel if rel != "." else ".")
        return sorted({x.decode("utf-8", errors="replace") for x in out.split(b"\0") if x})
    found = []
    base = policy.root if rel == "." else policy.root / rel
    for dirpath, dirnames, filenames in os.walk(base):
        rel_dir = Path(dirpath).relative_to(policy.root).as_posix()
        dirnames[:] = sorted(d for d in dirnames
                             if not policy.denied(f"{rel_dir}/{d}" if rel_dir != "." else d))
        for f in sorted(filenames):
            found.append(f"{rel_dir}/{f}" if rel_dir != "." else f)
    return found


def collect_files(policy: PathPolicy, paths: list[str], *, ref: str | None,
                  max_bytes: int) -> Bundle:
    """Read files (or whole directories) from disk, or from git at `ref` if given."""
    in_git = is_git_repo(policy.root)
    sha = None
    if ref:
        if not in_git:
            raise ContextError("ref was given but the workspace is not a git repository")
        sha = resolve_commit(policy.root, ref)
    parts: list[str] = []
    files: list[str] = []
    omitted: list[str] = []
    total = 0

    def add(rel: str, text: str | None, explicit: bool) -> None:
        nonlocal total
        if rel in files:
            return
        if text is None:
            if explicit:
                raise ContextError(f"{rel} is binary or not a regular file")
            omitted.append(f"{rel} (binary)")
            return
        label = f"{rel} @ {sha[:12]}" if sha else rel
        block = f"===== {label} =====\n{text}"
        total += len(block.encode("utf-8"))
        if total > max_bytes:
            raise ContextError(f"context is over the {max_bytes}-byte limit at {rel}; "
                               "pass fewer or smaller files")
        parts.append(block)
        files.append(rel)

    for p in paths:
        if sha:
            given = Path(p)
            if given.is_absolute():
                _, rel = policy.resolve(p)
            else:
                rel = "." if p in (".", "./", "") else policy.check_rel(p)
            out = git(policy.root, "ls-tree", "-r", "-z", sha, "--", rel)
            entries = [e.decode("utf-8", errors="replace") for e in out.split(b"\0") if e]
            if not entries:
                raise ContextError(f"{p!r} does not exist at {ref}")
            explicit = len(entries) == 1 and entries[0].split("\t", 1)[1] == rel
            for e in entries:
                meta, path = e.split("\t", 1)
                mode = meta.split()[0]
                if policy.denied(path):
                    if explicit:
                        raise ContextError(f"denied path {path!r} (matches deny_paths)")
                    omitted.append(f"{path} (denied path)")
                    continue
                if mode not in REGULAR:
                    if explicit:
                        raise ContextError(f"{path} is a symlink or submodule")
                    omitted.append(f"{path} (symlink or submodule)")
                    continue
                add(path, _text(git(policy.root, "show", f"{sha}:./{path}")), explicit)
            continue

        full, rel = policy.resolve(p)
        if full.is_dir():
            for child in _list_dir(policy, rel, in_git):
                if policy.denied(child):
                    omitted.append(f"{child} (denied path)")
                    continue
                try:
                    cfull, crel = policy.resolve(child)
                except ContextError as e:
                    omitted.append(f"{child} ({e})")
                    continue
                if not cfull.is_file():
                    continue
                add(crel, _text(cfull.read_bytes()), explicit=False)
        elif full.is_file():
            add(rel, _text(full.read_bytes()), explicit=True)
        else:
            raise ContextError(f"no such file or directory: {p!r}")

    b = Bundle(sections={"files": "\n\n".join(parts) or "(none)"}, files=files,
               omitted=list(dict.fromkeys(omitted)))
    if sha:
        b.meta["ref"] = sha
    return b


# --- diffs ---------------------------------------------------------------------

def _diff_entries(root: Path, base_sha: str, head_sha: str | None) -> list[tuple[str, str, str, str]]:
    args = ["diff", "--raw", "-z", "--no-renames", "--relative", base_sha]
    if head_sha:
        args.append(head_sha)
    raw = git(root, *args).split(b"\0")
    entries, i = [], 0
    while i < len(raw) - 1:
        meta = raw[i].decode()
        if not meta.startswith(":"):
            i += 1
            continue
        old_mode, new_mode, _o, _n, status = meta[1:].split()
        entries.append((old_mode, new_mode, status[0], raw[i + 1].decode("utf-8", errors="replace")))
        i += 2
    return entries


def _added_file_diff(rel: str, text: str) -> str:
    lines = text.splitlines()
    body = "\n".join("+" + ln for ln in lines)
    return (f"diff --git a/{rel} b/{rel}\nnew file (untracked)\n--- /dev/null\n+++ b/{rel}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n{body}\n")


def collect_diff(policy: PathPolicy, *, base: str = "HEAD", head: str | None = None,
                 include_files: bool = True, max_bytes: int, use_merge_base: bool = True) -> Bundle:
    """Diff `base..head`, or `base..working tree` (staged, unstaged and untracked) if head is None.

    With a head commit the diff starts at merge-base(base, head): what a pull request changes.
    Paths are relative to the workspace, and only changes inside it are included.
    """
    root = policy.root
    if not is_git_repo(root):
        raise ContextError("review needs a git repository; the workspace is not one")
    base_sha = resolve_commit(root, base)
    head_sha = resolve_commit(root, head) if head else None
    if head_sha and use_merge_base:
        base_sha = git(root, "merge-base", "--end-of-options", base_sha, head_sha).decode().strip()

    entries = _diff_entries(root, base_sha, head_sha)
    if head_sha is None:
        untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard")
        for u in sorted(x.decode("utf-8", errors="replace") for x in untracked.split(b"\0") if x):
            entries.append(("000000", "100644", "U", u))

    diffs, heads, files, omitted = [], [], [], []
    for old_mode, new_mode, status, rel in entries:
        if policy.denied(rel):
            omitted.append(f"{rel} (denied path, not sent)")
            continue
        if SYMLINK in (old_mode, new_mode) or GITLINK in (old_mode, new_mode):
            omitted.append(f"{rel} (symlink or submodule)")
            continue
        files.append(rel)
        if status == "U":
            t = _read_inside(root, rel)
            if t is None:
                files.pop()
                omitted.append(f"{rel} (untracked; binary or outside the workspace)")
                continue
            diffs.append(_added_file_diff(rel, t))
            if include_files:
                heads.append(f"===== {rel} (working tree) =====\n{t}")
            continue
        args = ["diff", "--no-color", "--no-ext-diff", "--relative", base_sha]
        if head_sha:
            args.append(head_sha)
        d = git(root, *args, "--", rel).decode("utf-8", errors="replace")
        diffs.append(d)
        if include_files and status != "D":
            if head_sha:
                t = _text(git(root, "show", f"{head_sha}:./{rel}"))
                label = f"{rel} @ {head_sha[:12]}"
            else:
                t = _read_inside(root, rel)
                label = f"{rel} (working tree)"
            if t is None:
                omitted.append(f"{rel} (binary, contents not included)")
            else:
                heads.append(f"===== {label} =====\n{t}")

    b = Bundle(sections={"diff": "".join(diffs) or "(no changes)",
                         "files": "\n\n".join(heads) or "(not included)"},
               files=files, omitted=omitted,
               meta={"base": base_sha, "head": head_sha or "WORKTREE"})
    if b.size > max_bytes:
        raise ContextError(f"the change is {b.size} bytes, over the {max_bytes}-byte limit; "
                           "review a smaller range, or set review_include_files to false")
    return b
