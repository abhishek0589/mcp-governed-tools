"""End-to-end walkthrough: an agent talks to the governed MCP server in-process.

    python demo.py

Agent steps go through a real MCP client. Human steps call the same function
approve.py uses, so you can see both sides of the gate in one run.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from pathlib import Path

from mcp import Client

from governance import AuditLog
from server import build


def show(label: str, payload: dict) -> None:
    print(f"\n{label}")
    print("  " + json.dumps(payload, indent=2).replace("\n", "\n  "))


async def main() -> None:
    state = Path(tempfile.mkdtemp(prefix="governed-demo-"))
    server, gov, wh = build(str(state))

    async def agent(tool: str, **args) -> dict:
        result = await client.call_tool(tool, args)
        return json.loads(result.content[0].text)

    def human(proposal_id: str, approve: bool = True, note: str | None = None) -> None:
        p = gov.proposals.decide(proposal_id, "warehouse-lead", approve=approve, note=note)
        gov.audit.record("approved" if approve else "denied_by_human",
                         tool=p.tool, proposal_id=p.id, approver=p.decided_by, note=note)
        print(f"\nHUMAN   {'approves' if approve else 'denies'} {proposal_id}: {p.summary}")

    async with Client(server) as client:
        print("== 1. Reads run freely ==")
        show("AGENT   get_stock(BRK-220)", await agent("get_stock", sku="BRK-220"))

        print("\n== 2. Small, reversible writes run automatically and stay undoable ==")
        small = await agent("adjust_stock", sku="BRK-220", delta=-4, reason="damaged in receiving")
        show("AGENT   adjust_stock(-4)", small)

        print("\n== 3. Big writes become proposals ==")
        po_args = dict(supplier="Northwind Metals", sku="BRK-220", qty=400, unit_price=18.50)
        proposal = await agent("create_purchase_order", **po_args)
        show("AGENT   create_purchase_order(400 units)", proposal)
        pid = proposal["proposal_id"]

        show("AGENT   retries before anyone approved",
             await agent("create_purchase_order", **po_args, proposal_id=pid))

        human(pid)

        sneaky = {**po_args, "qty": 4000}
        show("AGENT   tries the approval with qty=4000",
             await agent("create_purchase_order", **sneaky, proposal_id=pid))

        executed = await agent("create_purchase_order", **po_args, proposal_id=pid)
        show("AGENT   retries with the approved arguments", executed)

        show("AGENT   replays the same approval",
             await agent("create_purchase_order", **po_args, proposal_id=pid))

        print("\n== 4. Hard rules can't be approved away ==")
        show("AGENT   adjust_stock(-9999)",
             await agent("adjust_stock", sku="BRK-220", delta=-9999, reason="clear out"))

        print("\n== 5. Rollback is gated like the change it reverses ==")
        po_change = executed["change_id"]
        rb = await agent("rollback_change", change_id=po_change)
        show(f"AGENT   rollback_change({po_change})", rb)
        human(rb["proposal_id"])
        show("AGENT   retries the rollback",
             await agent("rollback_change", change_id=po_change, proposal_id=rb["proposal_id"]))
        show("AGENT   list_purchase_orders()", await agent("list_purchase_orders"))

        print("\n== 6. Rollback refuses when the world moved on ==")
        await agent("adjust_stock", sku="BRK-220", delta=+3, reason="cycle count correction")
        show(f"AGENT   rollback_change({small['change_id']}) after a newer edit",
             await agent("rollback_change", change_id=small["change_id"]))

    print("\n== 7. The audit log is tamper-evident ==")
    for e in gov.audit.entries():
        extra = e.get("proposal_id") or e.get("change_id") or ""
        print(f"  #{e['seq']:>2} {e['event']:<18} {e.get('tool', ''):<22} {extra}")
    print(f"\n  verify(): {gov.audit.verify()}")

    forged = state / "forged.jsonl"
    shutil.copy(gov.audit.path, forged)
    lines = forged.read_text().splitlines()
    lines[3] = lines[3].replace('"qty":400', '"qty":40')   # quietly rewrite history
    forged.write_text("\n".join(lines) + "\n")
    print(f"  verify() after editing entry #4 in a copy: {AuditLog(forged).verify()}")


if __name__ == "__main__":
    asyncio.run(main())
