"""Append-only, hash-chained audit log.

Every governed tool call writes one JSON line. Each line carries the hash of
the line before it, so editing or deleting any past entry breaks the chain and
`verify()` points at the first entry that no longer adds up.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable

GENESIS = "0" * 64


def canonical(data: Any) -> str:
    """Stable JSON: same data always gives the same bytes, so the same hash."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=str)


def _digest(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(canonical(body).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: str | Path, now: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self._now = now

    def record(self, event: str, **fields: Any) -> dict:
        """Append one entry. The file lock keeps the chain intact when the
        server and the approval CLI write at the same time."""
        with open(self.path, "r+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                lines = fh.read().splitlines()
                prev = json.loads(lines[-1]) if lines else None
                entry = {
                    "seq": (prev["seq"] + 1) if prev else 1,
                    "ts": round(self._now(), 3),
                    "event": event,
                    **{k: v for k, v in fields.items() if v is not None},
                    "prev": prev["hash"] if prev else GENESIS,
                }
                entry["hash"] = _digest(entry)
                fh.write(canonical(entry) + "\n")
                fh.flush()
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return entry

    def entries(self) -> list[dict]:
        text = self.path.read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def verify(self) -> tuple[bool, int | None]:
        """Return (True, None) if the chain is intact, else (False, seq of the
        first entry that was changed, removed or reordered)."""
        prev_hash = GENESIS
        for expected_seq, entry in enumerate(self.entries(), start=1):
            if (
                entry.get("seq") != expected_seq
                or entry.get("prev") != prev_hash
                or entry.get("hash") != _digest(entry)
            ):
                return False, expected_seq
            prev_hash = entry["hash"]
        return True, None
