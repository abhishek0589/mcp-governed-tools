"""A fictional parts warehouse. Synthetic data only; it stands in for any
system of record an agent might change (ERP, CRM, billing, ticketing)."""
from __future__ import annotations

from dataclasses import asdict, dataclass

from governance import DriftError


@dataclass
class PurchaseOrder:
    po_id: str
    supplier: str
    sku: str
    qty: int
    unit_price: float
    status: str = "open"      # open | cancelled

    @property
    def total(self) -> float:
        return round(self.qty * self.unit_price, 2)


class Warehouse:
    def __init__(self) -> None:
        self.stock: dict[str, int] = {"BRK-220": 140, "HNG-310": 35, "SEAL-77": 900}
        self.orders: dict[str, PurchaseOrder] = {}
        self._next_po = 1001

    # --- forward operations ---------------------------------------------------
    def add_order(self, supplier: str, sku: str, qty: int, unit_price: float) -> PurchaseOrder:
        po = PurchaseOrder(f"PO-{self._next_po}", supplier, sku, qty, unit_price)
        self._next_po += 1
        self.orders[po.po_id] = po
        return po

    def order_view(self, po_id: str) -> dict:
        po = self.orders[po_id]
        return {**asdict(po), "total": po.total}

    # --- compensations (each checks the state it expects first) ----------------
    def restore_stock(self, sku: str, on_hand: int, expect: dict) -> None:
        if self.stock.get(sku) != expect["on_hand"]:
            raise DriftError(
                f"{sku} is now {self.stock.get(sku)}, not {expect['on_hand']}; "
                "someone changed it after this adjustment, so a human must reconcile")
        self.stock[sku] = on_hand

    def set_order_status(self, po_id: str, status: str, expect: dict) -> None:
        po = self.orders.get(po_id)
        if po is None or po.status != expect["status"]:
            raise DriftError(f"{po_id} is no longer {expect['status']}")
        po.status = status
