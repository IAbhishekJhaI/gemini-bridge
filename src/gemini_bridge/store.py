"""Local state: atomic JSON writes, safe IDs, and a tamper-evident (hash-chained) audit log."""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from . import BridgeError
from .lock import file_lock

GENESIS = "0" * 64


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{secrets.token_hex(3)}"


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def retry_busy(fn, attempts: int = 50, delay_s: float = 0.02):
    """Call fn(), retrying briefly while the file is busy: Windows refuses to open, replace or delete
    a file in the instant another process reads or replaces it (PermissionError), or while a virus
    scanner or indexer has it mapped (EINVAL)."""
    for i in range(attempts):
        try:
            return fn()
        except OSError as e:
            busy = isinstance(e, PermissionError) or (os.name == "nt" and e.errno == errno.EINVAL)
            if not busy or i == attempts - 1:
                raise
            time.sleep(delay_s)


def atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # not *.json: readers that glob a directory (the inbox) must never see a half-written file
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        retry_busy(lambda: os.replace(tmp, path))
    finally:
        if os.path.exists(tmp):
            retry_busy(lambda: os.unlink(tmp))


def _last_line(path: Path) -> bytes | None:
    """The complete last non-empty line, scanning backward in growing chunks."""
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        if pos == 0:
            return None
        chunk, buf = 65536, b""
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            buf = f.read(step) + buf
            stripped = buf.rstrip(b"\r\n")
            nl = stripped.rfind(b"\n")
            if nl != -1:
                return stripped[nl + 1:]
            chunk *= 2
        return buf.rstrip(b"\r\n") or None


def append_chained(path: Path, record: dict) -> dict:
    """Append {seq, prev, hash, record}; hash = sha256(prev + canonical(record))."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".lock")):
        seq, prev = 0, GENESIS
        if path.exists() and (last := _last_line(path)):
            e = json.loads(last)
            seq, prev = e["seq"], e["hash"]
        h = hashlib.sha256((prev + canonical(record)).encode("utf-8")).hexdigest()
        entry = {"seq": seq + 1, "prev": prev, "hash": h, "record": record}
        with open(path, "a", encoding="utf-8") as f:
            f.write(canonical(entry) + "\n")
            f.flush()
            os.fsync(f.fileno())
        return entry


def verify_chain(path: Path) -> tuple[bool, int, str]:
    """Returns (ok, entries checked, message). Never raises on malformed content."""
    if not path.exists():
        return True, 0, "no log yet"
    prev, n = GENESIS, 0
    with open(path, encoding="utf-8") as f:
        for n, line in enumerate(f, 1):
            try:
                e = json.loads(line)
                if e["prev"] != prev or e["seq"] != n:
                    return False, n, f"broken link at entry {n}"
                h = hashlib.sha256((prev + canonical(e["record"])).encode("utf-8")).hexdigest()
                if h != e["hash"]:
                    return False, n, f"hash mismatch at entry {n}"
            except (json.JSONDecodeError, KeyError, TypeError) as ex:
                return False, n, f"malformed entry {n}: {ex.__class__.__name__}"
            prev = h
    return True, n, "ok"


_SAFE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def safe_id(s: str, what: str = "id") -> str:
    if not isinstance(s, str) or not _SAFE.match(s) or s in (".", "..") or s.startswith(".") \
            or s.split(".")[0].lower() in _RESERVED:
        raise BridgeError(f"invalid {what}: {s!r} (use letters, digits, '.', '_' or '-')")
    return s


class Store:
    def __init__(self, root: Path):
        self.root = root
        self.log_path = root / "log.jsonl"

    def log(self, record: dict) -> None:
        append_chained(self.log_path, record)

    def verify_log(self) -> tuple[bool, int, str]:
        return verify_chain(self.log_path)
