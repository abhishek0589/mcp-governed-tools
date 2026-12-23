"""The human side of the gate. Runs on the server host, outside the model's reach.

    python approve.py                      # list pending proposals
    python approve.py prop_1a2b3c4d        # show one, then approve or deny
    python approve.py prop_1a2b3c4d --deny --note "wrong supplier"
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
import time

from governance import ApprovalError, AuditLog, ProposalStore


def main() -> int:
    state = os.environ.get("GOVERNANCE_DIR", ".governance")
    store = ProposalStore(f"{state}/proposals.json")
    audit = AuditLog(f"{state}/audit.jsonl")

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("proposal_id", nargs="?")
    ap.add_argument("--deny", action="store_true")
    ap.add_argument("--note")
    ap.add_argument("--as", dest="approver", default=getpass.getuser())
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    opts = ap.parse_args()

    if not opts.proposal_id:
        pending = store.pending()
        if not pending:
            print("No pending proposals.")
        for p in pending:
            left = int(p.expires_at - time.time())
            print(f"{p.id}  [{p.risk}]  {p.summary}  (expires in {left}s)")
        return 0

    p = store.get(opts.proposal_id)
    if p is None:
        print(f"Unknown proposal {opts.proposal_id}")
        return 1
    print(f"Proposal {p.id} ({p.risk} risk)\n  {p.summary}\n  tool: {p.tool}\n  args: {p.args}")
    verb = "DENY" if opts.deny else "APPROVE"
    if not opts.yes and input(f"{verb} as {opts.approver}? [y/N] ").strip().lower() != "y":
        print("No decision recorded.")
        return 1
    try:
        decided = store.decide(p.id, opts.approver, approve=not opts.deny, note=opts.note)
    except ApprovalError as exc:
        print(f"Cannot decide: {exc}")
        return 1
    audit.record("approved" if not opts.deny else "denied_by_human", tool=p.tool,
                 proposal_id=p.id, approver=opts.approver, note=opts.note)
    print(f"{decided.status.upper()} by {decided.decided_by}. Tell the agent to go ahead.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
