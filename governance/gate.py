"""The governance gate: one decorator between the model and your state.

    READ  -> run, audit
    LOW   -> run, audit, keep an undo record
    HIGH  -> first call returns a proposal; runs only after a human approves
    deny  -> any tier can be refused outright by a PolicyViolation
"""
from __future__ import annotations

import functools
import inspect
import secrets
import time
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable

from .approvals import ApprovalError, ProposalStore
from .audit import AuditLog
from .rollback import CompensationRegistry, PolicyViolation, Undo


class Risk(str, Enum):
    READ = "read"
    LOW = "low"
    HIGH = "high"


@dataclass
class Mutation:
    """What a state-changing tool returns: the result and how to undo it."""
    result: dict[str, Any]
    undo: Undo | None


@dataclass
class ChangeRecord:
    change_id: str
    tool: str
    risk: Risk
    undo: Undo | None
    status: str = "applied"   # applied | rolled_back


RiskRule = Risk | Callable[[dict[str, Any]], Risk]


class Governor:
    def __init__(self, state_dir: str | Path, *, proposal_ttl: int = 900,
                 now: Callable[[], float] = time.time):
        state = Path(state_dir)
        self.audit = AuditLog(state / "audit.jsonl", now=now)
        self.proposals = ProposalStore(state / "proposals.json", proposal_ttl, now)
        self.compensations = CompensationRegistry()
        self.changes: dict[str, ChangeRecord] = {}   # persist this in production

    # ------------------------------------------------------------------ decorator
    def governed(self, *, risk: RiskRule,
                 summary: Callable[[dict[str, Any]], str] | None = None,
                 validate: Callable[[dict[str, Any]], None] | None = None):
        """Wrap a tool. State-changing tools gain an optional `proposal_id`
        argument, which is how an approved call comes back in."""

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            sig = inspect.signature(fn)
            mutating = risk is not Risk.READ

            @functools.wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                proposal_id = kwargs.pop("proposal_id", None) if mutating else None
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                return self._run(fn, dict(bound.arguments), risk, summary,
                                 validate, proposal_id)

            # What MCP sees: the tool's own parameters, plus proposal_id for
            # state-changing tools, and a plain dict as the result.
            params = list(sig.parameters.values())
            annotations = {**fn.__annotations__, "return": dict}
            if mutating:
                params.append(inspect.Parameter("proposal_id", inspect.Parameter.KEYWORD_ONLY,
                                                default=None, annotation=str | None))
                annotations["proposal_id"] = str | None
            wrapper.__signature__ = sig.replace(parameters=params, return_annotation=dict)
            wrapper.__annotations__ = annotations
            return wrapper

        return decorator

    # ------------------------------------------------------------------ core path
    def _run(self, fn, args, risk_rule, summary, validate, proposal_id):
        tool = fn.__name__
        try:
            tier = risk_rule(args) if callable(risk_rule) else risk_rule
            if validate:
                validate(args)          # hard rules first: never ask a human to approve a no

            if tier is Risk.READ:
                result = fn(**args)
                self.audit.record("read", tool=tool, args=args)
                return result

            approver = "auto:policy"
            if tier is Risk.HIGH:
                if proposal_id is None:
                    return self._propose(tool, args, tier, summary)
                approved = self.proposals.consume(proposal_id, tool, args)
                approver = approved.decided_by
                self.audit.record("approval_used", tool=tool, proposal_id=proposal_id,
                                  approver=approver)

            mutation: Mutation = fn(**args)
        except PolicyViolation as exc:
            self.audit.record("denied", tool=tool, args=args, reason=str(exc))
            return {"status": "denied", "reason": str(exc)}
        except ApprovalError as exc:
            self.audit.record("approval_rejected", tool=tool, args=args,
                              proposal_id=proposal_id, reason=str(exc))
            return {"status": "rejected", "reason": str(exc)}
        except Exception as exc:
            self.audit.record("failed", tool=tool, args=args, error=repr(exc))
            raise

        change_id = "chg_" + secrets.token_hex(4)
        self.changes[change_id] = ChangeRecord(change_id, tool, tier, mutation.undo)
        self.audit.record("executed", tool=tool, risk=tier.value, args=args,
                          change_id=change_id, approver=approver,
                          proposal_id=proposal_id,
                          undo=asdict(mutation.undo) if mutation.undo else None)
        return {"status": "executed", "change_id": change_id,
                "approved_by": approver, "result": mutation.result}

    def _propose(self, tool, args, tier, summary):
        text = summary(args) if summary else f"{tool}({args})"
        p = self.proposals.create(tool, args, text, tier.value)
        self.audit.record("proposed", tool=tool, risk=tier.value, args=args,
                          proposal_id=p.id, summary=text)
        return {
            "status": "approval_required",
            "proposal_id": p.id,
            "summary": text,
            "expires_in_seconds": int(p.expires_at - p.created_at),
            "next_step": ("Stop and ask the user to approve this proposal. After they "
                          "confirm, call the same tool again with the same arguments "
                          f"plus proposal_id='{p.id}'."),
        }

    # ------------------------------------------------------------------ rollback
    def rollback(self, change_id: str) -> Mutation:
        """Compensate one earlier change. Wrap it with `governed` (see server.py)
        so a rollback is gated at the same tier as the change it reverses."""
        rec = self.changes.get(change_id)
        if rec is None:
            raise PolicyViolation(f"unknown change {change_id}")
        if rec.status == "rolled_back":
            raise PolicyViolation(f"{change_id} was already rolled back")
        if rec.undo is None:
            raise PolicyViolation(f"{change_id} has no compensation")
        self.compensations.apply(rec.undo)       # may raise DriftError
        rec.status = "rolled_back"
        return Mutation(result={"rolled_back": change_id, "tool": rec.tool}, undo=None)

    def rollback_risk(self, args: dict[str, Any]) -> Risk:
        rec = self.changes.get(args["change_id"])
        return rec.risk if rec else Risk.LOW     # unknown ids get denied by rollback()
