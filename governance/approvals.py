"""Human approval for high-risk tool calls.

The model can *propose* a change. Only a person, through a channel the model
cannot reach (here: approve.py on the server host), can approve it. An approval
is bound to the exact tool and arguments, expires, and works once.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import secrets
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from .audit import canonical


class ApprovalError(Exception):
    """The proposal cannot be executed (not approved, changed, expired, used)."""


def args_fingerprint(tool: str, args: dict[str, Any]) -> str:
    return hashlib.sha256(canonical({"tool": tool, "args": args}).encode()).hexdigest()


@dataclass
class Proposal:
    id: str
    tool: str
    args: dict[str, Any]
    fingerprint: str
    summary: str
    risk: str
    created_at: float
    expires_at: float
    status: str = "pending"          # pending | approved | denied | consumed
    decided_by: str | None = None
    decided_at: float | None = None
    note: str | None = None


class ProposalStore:
    """Proposals live in a JSON file on the server host. The model never gets
    write access to it; that file boundary is the whole trust model of this demo.
    In production, swap it for your approvals service, ticketing or chat-ops."""

    def __init__(self, path: str | Path, ttl_seconds: int = 900,
                 now: Callable[[], float] = time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.write_text("{}", encoding="utf-8")
        self.ttl = ttl_seconds
        self._now = now

    @contextmanager
    def _locked(self) -> Iterator[dict[str, dict]]:
        with open(self.path, "r+", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                data = json.loads(fh.read() or "{}")
                yield data
                fh.seek(0)
                fh.truncate()
                fh.write(json.dumps(data, indent=2, sort_keys=True))
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def create(self, tool: str, args: dict[str, Any], summary: str, risk: str) -> Proposal:
        now = self._now()
        p = Proposal(
            id="prop_" + secrets.token_hex(4), tool=tool, args=args,
            fingerprint=args_fingerprint(tool, args), summary=summary, risk=risk,
            created_at=now, expires_at=now + self.ttl,
        )
        with self._locked() as data:
            data[p.id] = asdict(p)
        return p

    def get(self, proposal_id: str) -> Proposal | None:
        with self._locked() as data:
            raw = data.get(proposal_id)
        return Proposal(**raw) if raw else None

    def pending(self) -> list[Proposal]:
        now = self._now()
        with self._locked() as data:
            items = [Proposal(**v) for v in data.values()]
        return [p for p in items if p.status == "pending" and p.expires_at > now]

    def decide(self, proposal_id: str, approver: str, approve: bool,
               note: str | None = None) -> Proposal:
        if not approver.strip():
            raise ApprovalError("an approval needs a named approver")
        with self._locked() as data:
            raw = data.get(proposal_id)
            if raw is None:
                raise ApprovalError(f"unknown proposal {proposal_id}")
            if raw["status"] != "pending":
                raise ApprovalError(f"proposal is already {raw['status']}")
            if self._now() > raw["expires_at"]:
                raise ApprovalError("proposal expired; ask the agent to propose again")
            raw.update(status="approved" if approve else "denied",
                       decided_by=approver, decided_at=self._now(), note=note)
        return Proposal(**raw)

    def consume(self, proposal_id: str, tool: str, args: dict[str, Any]) -> Proposal:
        """Check every condition and mark the approval used, in one locked step."""
        with self._locked() as data:
            raw = data.get(proposal_id)
            if raw is None:
                raise ApprovalError(f"unknown proposal {proposal_id}")
            if raw["tool"] != tool:
                raise ApprovalError(f"proposal was for {raw['tool']}, not {tool}")
            if raw["fingerprint"] != args_fingerprint(tool, args):
                raise ApprovalError("arguments differ from what the human approved")
            if raw["status"] == "pending":
                raise ApprovalError("not approved yet; wait for the human")
            if raw["status"] == "denied":
                raise ApprovalError(f"denied by {raw['decided_by']}: {raw.get('note') or 'no reason given'}")
            if raw["status"] == "consumed":
                raise ApprovalError("this approval was already used")
            if self._now() > raw["expires_at"]:
                raise ApprovalError("approval expired; propose again")
            raw["status"] = "consumed"
        return Proposal(**raw)
