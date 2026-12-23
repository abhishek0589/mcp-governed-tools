"""MCP server for a fictional parts warehouse, with every tool behind the
governance gate. Run it over stdio for Claude Desktop or any MCP client:

    python server.py
"""
from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from governance import Governor, Mutation, PolicyViolation, Risk, Undo
from warehouse import Warehouse

AUTO_ADJUST_LIMIT = 10      # stock moves of 10 units or fewer run without a human
AUTO_PO_LIMIT = 500.00      # purchase orders up to $500 run without a human

INSTRUCTIONS = """\
Tools that change state may return status "approval_required" with a proposal_id.
When that happens, stop, show the summary to the user and ask them to approve it
(they run: python approve.py <proposal_id>). Do not retry until the user confirms.
Then call the same tool with the same arguments plus proposal_id.
A status of "denied" or "rejected" is final for that call: explain it, don't work around it."""


def build(state_dir: str = ".governance") -> tuple[MCPServer, Governor, Warehouse]:
    wh = Warehouse()
    gov = Governor(state_dir)
    gov.compensations.register("restore_stock", wh.restore_stock)
    gov.compensations.register("set_order_status", wh.set_order_status)

    mcp = MCPServer("governed-warehouse", instructions=INSTRUCTIONS)
    read_only = ToolAnnotations(read_only_hint=True)

    # ---------------------------------------------------------------- reads
    @mcp.tool(annotations=read_only)
    @gov.governed(risk=Risk.READ)
    def get_stock(sku: str) -> dict:
        """How many units of a SKU are on hand."""
        if sku not in wh.stock:
            raise ValueError(f"unknown SKU {sku}")
        return {"sku": sku, "on_hand": wh.stock[sku]}

    @mcp.tool(annotations=read_only)
    @gov.governed(risk=Risk.READ)
    def list_purchase_orders() -> dict:
        """All purchase orders with status and totals."""
        return {"orders": [wh.order_view(po_id) for po_id in wh.orders]}

    # ---------------------------------------------------------------- writes
    def check_adjust(a: dict) -> None:
        if a["sku"] not in wh.stock:
            raise PolicyViolation(f"unknown SKU {a['sku']}")
        if wh.stock[a["sku"]] + a["delta"] < 0:
            raise PolicyViolation("stock cannot go below zero")
        if not a["reason"].strip():
            raise PolicyViolation("a reason is required")

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    @gov.governed(
        risk=lambda a: Risk.LOW if abs(a["delta"]) <= AUTO_ADJUST_LIMIT else Risk.HIGH,
        summary=lambda a: f"Adjust {a['sku']} by {a['delta']:+d} units ({a['reason']})",
        validate=check_adjust,
    )
    def adjust_stock(sku: str, delta: int, reason: str) -> Mutation:
        """Add or remove units of a SKU. Moves over 10 units need human approval."""
        before = wh.stock[sku]
        wh.stock[sku] = before + delta
        return Mutation(
            result={"sku": sku, "before": before, "after": wh.stock[sku]},
            undo=Undo("restore_stock", {"sku": sku, "on_hand": before},
                      expect={"on_hand": wh.stock[sku]}),
        )

    def check_po(a: dict) -> None:
        if a["sku"] not in wh.stock:
            raise PolicyViolation(f"unknown SKU {a['sku']}")
        if a["qty"] <= 0 or a["unit_price"] <= 0:
            raise PolicyViolation("quantity and unit price must be positive")

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=False, idempotent_hint=False))
    @gov.governed(
        risk=lambda a: Risk.LOW if a["qty"] * a["unit_price"] <= AUTO_PO_LIMIT else Risk.HIGH,
        summary=lambda a: (f"Order {a['qty']} x {a['sku']} from {a['supplier']} at "
                           f"${a['unit_price']:,.2f} = ${a['qty'] * a['unit_price']:,.2f}"),
        validate=check_po,
    )
    def create_purchase_order(supplier: str, sku: str, qty: int, unit_price: float) -> Mutation:
        """Raise a purchase order. Orders over $500 need human approval."""
        po = wh.add_order(supplier, sku, qty, unit_price)
        return Mutation(
            result=wh.order_view(po.po_id),
            # Compensate, don't erase: undo cancels the order and keeps the record.
            undo=Undo("set_order_status", {"po_id": po.po_id, "status": "cancelled"},
                      expect={"status": "open"}),
        )

    def check_cancel(a: dict) -> None:
        po = wh.orders.get(a["po_id"])
        if po is None:
            raise PolicyViolation(f"unknown order {a['po_id']}")
        if po.status != "open":
            raise PolicyViolation(f"{a['po_id']} is already {po.status}")

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=True))
    @gov.governed(
        risk=Risk.HIGH,
        summary=lambda a: f"Cancel {a['po_id']} ({a['reason']})",
        validate=check_cancel,
    )
    def cancel_purchase_order(po_id: str, reason: str) -> Mutation:
        """Cancel an open purchase order. Always needs human approval."""
        wh.orders[po_id].status = "cancelled"
        return Mutation(
            result=wh.order_view(po_id),
            undo=Undo("set_order_status", {"po_id": po_id, "status": "open"},
                      expect={"status": "cancelled"}),
        )

    @mcp.tool(annotations=ToolAnnotations(destructive_hint=True, idempotent_hint=False))
    @gov.governed(
        risk=gov.rollback_risk,
        summary=lambda a: f"Roll back change {a['change_id']}",
    )
    def rollback_change(change_id: str) -> Mutation:
        """Undo an earlier change by its change_id. Needs the same approval
        level as the original change, and refuses if the record changed since."""
        return gov.rollback(change_id)

    return mcp, gov, wh


if __name__ == "__main__":
    server, _, _ = build(os.environ.get("GOVERNANCE_DIR", ".governance"))
    server.run()  # stdio by default
