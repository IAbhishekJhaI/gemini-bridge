"""Git worktrees for delegated sessions: create, share dependency dirs, diff, export, apply, remove.

The user's working tree and index are never modified until `apply()`, and `apply()` only touches
the working tree (`git apply`, no commit, index untouched unless a 3-way merge is requested).
"""
from __future__ import annotations

import os
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ..context import Bundle, ContextError, PathPolicy, collect_diff, git, is_git_repo, resolve_commit
from .policy import ARTIFACTS_DIR

BOT = ["-c", "user.name=gemini-bridge", "-c", "user.email=gemini-bridge@localhost",
       "-c", "commit.gpgsign=false"]


@dataclass
class Worktree:
    repo_top: str          # main repository top level
    prefix: str            # workspace relative to repo_top ("" or "sub/dir/")
    path: str              # worktree root
    branch: str
    base_sha: str
    links: list[str]       # names linked from the main workspace (node_modules, ...)

    @property
    def cwd(self) -> Path:
        return Path(self.path) / self.prefix if self.prefix else Path(self.path)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Worktree":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__})


def _run(args: list[str], cwd: Path, env: dict | None = None, stdin: bytes | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, env=env,
                          input=stdin if stdin is not None else None,
                          stdin=None if stdin is not None else subprocess.DEVNULL)


def _exclude_specs(wt: Worktree) -> list[str]:
    """Pathspecs keeping linked dirs and artefacts out of patches. Names git already ignores are
    left out: naming an ignored path in `git add` is an error even inside :(exclude)."""
    specs = []
    for n in [*wt.links, ARTIFACTS_DIR]:
        rel = f"{wt.prefix}{n}"
        if _run(["check-ignore", "-q", "--", rel], Path(wt.path)).returncode != 0:
            specs.append(f":(exclude){rel}")
    return specs


# --- links -------------------------------------------------------------------------------------

def _is_link(p: Path) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    tag = getattr(st, "st_reparse_tag", 0)
    return bool(tag) and tag == getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _make_link(src: Path, dst: Path) -> None:
    if os.name == "nt":
        try:
            import _winapi
            _winapi.CreateJunction(str(src), str(dst))
            return
        except (ImportError, AttributeError, OSError):
            subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)], check=True,
                           capture_output=True, stdin=subprocess.DEVNULL)
            return
    os.symlink(src, dst, target_is_directory=True)


def _remove_link(p: Path) -> None:
    if not _is_link(p):
        return
    if os.name == "nt":
        os.rmdir(p)           # removes the junction itself, never the target's contents
    else:
        os.unlink(p)


# --- lifecycle ---------------------------------------------------------------------------------

def create(workspace: Path, dest: Path, branch: str, base: str, link_dirs: list[str]) -> Worktree:
    workspace = workspace.resolve()
    if not is_git_repo(workspace):
        raise ContextError("agent sessions need a git repository; the workspace is not one")
    top = Path(git(workspace, "rev-parse", "--show-toplevel").decode().strip())
    prefix = git(workspace, "rev-parse", "--show-prefix").decode().strip()
    base_sha = resolve_commit(workspace, base or "HEAD")
    dest.parent.mkdir(parents=True, exist_ok=True)
    git(top, "worktree", "add", "--quiet", "-b", branch, str(dest), base_sha)
    wt = Worktree(str(top), prefix, str(dest), branch, base_sha, [])
    for name in link_dirs:
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            continue
        src, dst = workspace / name, wt.cwd / name
        if src.is_dir() and not dst.exists():
            try:
                _make_link(src, dst)
                wt.links.append(name)
            except (OSError, subprocess.CalledProcessError):
                pass
    return wt


def commit_all(wt: Worktree, message: str) -> str | None:
    """Commit everything the session changed onto its branch. Returns the new sha, or None."""
    top = Path(wt.path)
    _run(["add", "-A", "--", wt.prefix or ".", *_exclude_specs(wt)], top)
    if _run(["diff", "--cached", "--quiet"], top).returncode == 0:
        return None
    r = _run([*BOT, "commit", "-q", "--no-verify", "-m", message], top)
    if r.returncode != 0:
        raise ContextError(f"commit failed: {r.stderr.decode(errors='replace').strip()}")
    return git(top, "rev-parse", "HEAD").decode().strip()


def remove(wt: Worktree, *, keep_branch: bool = False) -> None:
    for name in wt.links:
        try:
            _remove_link(wt.cwd / name)
        except OSError:
            pass
    top = Path(wt.repo_top)
    if Path(wt.path).exists():
        r = _run(["worktree", "remove", "--force", "--force", wt.path], top)
        if r.returncode != 0 and Path(wt.path).exists():
            raise ContextError(f"could not remove worktree: {r.stderr.decode(errors='replace').strip()}")
    _run(["worktree", "prune"], top)
    if not keep_branch:
        _run(["branch", "-D", wt.branch], top)


# --- review and apply --------------------------------------------------------------------------

def diff(wt: Worktree, deny_paths: list[str], max_bytes: int, include_files: bool = False) -> Bundle:
    policy = PathPolicy(wt.cwd, [*deny_paths, *wt.links, ARTIFACTS_DIR])
    return collect_diff(policy, base=wt.base_sha, head=None, include_files=include_files,
                        max_bytes=max_bytes, use_merge_base=False)


def _staged_diffs(wt: Worktree, *formats: list[str]) -> list[bytes]:
    """`git diff` outputs of everything changed in the worktree (tracked and untracked) against
    base_sha, all taken from one temporary index so the worktree's own index is left alone."""
    top = Path(wt.path)
    fd, idx = tempfile.mkstemp(prefix="gb-index-")
    os.close(fd)
    os.unlink(idx)
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    try:
        for args in (["read-tree", wt.base_sha],
                     ["add", "-A", "--", wt.prefix or ".", *_exclude_specs(wt)]):
            r = _run(args, top, env=env)
            if r.returncode != 0:
                raise ContextError(f"git {args[0]}: {r.stderr.decode(errors='replace').strip()}")
        out = []
        for fmt in formats:
            r = _run(["diff", "--cached", *fmt, "--no-color", "--no-ext-diff", wt.base_sha,
                      "--", wt.prefix or "."], top, env=env)
            if r.returncode != 0:
                raise ContextError(f"git diff: {r.stderr.decode(errors='replace').strip()}")
            out.append(r.stdout)
        return out
    finally:
        if os.path.exists(idx):
            os.unlink(idx)


def make_patch(wt: Worktree) -> bytes:
    """Binary-safe patch of the session's changes."""
    return _staged_diffs(wt, ["--binary"])[0]


def make_checked_patch(wt: Worktree) -> tuple[bytes, list[str]]:
    """The patch, plus the paths it would leave as a symlink or submodule."""
    patch, raw = _staged_diffs(wt, ["--binary"], ["--raw", "-z", "--no-renames"])
    return patch, link_paths(raw)


def link_paths(raw: bytes) -> list[str]:
    """Paths whose new mode is a symlink (120000) or submodule (160000) in `git diff --raw -z`. The
    modes are read here because a patch that only retargets a symlink has no "new file mode" line."""
    fields = raw.decode("utf-8", errors="replace").split("\0")
    return [path for meta, path in zip(fields[::2], fields[1::2])
            if meta.startswith(":") and meta.split()[1] in ("120000", "160000")]


def patch_files(repo_top: Path, patch: bytes) -> list[str]:
    if not patch.strip():
        return []
    r = _run(["apply", "--numstat", "-"], repo_top, stdin=patch)
    out = []
    for line in r.stdout.decode("utf-8", errors="replace").splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            out.append(parts[2])
    return out


def patch_stat(repo_top: Path, patch: bytes) -> str:
    if not patch.strip():
        return ""
    return _run(["apply", "--stat", "-"], repo_top, stdin=patch).stdout.decode("utf-8", errors="replace")


def apply(repo_top: Path, patch: bytes, *, three_way: bool = False) -> tuple[bool, str]:
    """Apply onto the user's working tree. Checks first; never commits."""
    if not patch.strip():
        return False, "nothing to apply"
    check = _run(["apply", "--check", "--whitespace=nowarn", "-"], repo_top, stdin=patch)
    if check.returncode == 0:
        r = _run(["apply", "--whitespace=nowarn", "-"], repo_top, stdin=patch)
        ok = r.returncode == 0
        return ok, "applied to the working tree" if ok else r.stderr.decode(errors="replace").strip()
    if not three_way:
        return False, ("does not apply cleanly to the current working tree: "
                       + check.stderr.decode(errors="replace").strip()[-1500:]
                       + " (retry with three_way=true to merge, which stages the result in the index)")
    r = _run(["apply", "--3way", "--whitespace=nowarn", "-"], repo_top, stdin=patch)
    msg = (r.stdout + r.stderr).decode(errors="replace").strip()
    return r.returncode == 0, ("applied with a 3-way merge (result staged in the index). " + msg).strip() \
        if r.returncode == 0 else f"3-way apply left conflicts or failed: {msg[-1500:]}"
