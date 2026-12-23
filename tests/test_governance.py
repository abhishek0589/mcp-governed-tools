"""Run with:  python -m unittest -v   (or: pytest)"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from mcp import Client  # noqa: E402

from governance import ApprovalError, AuditLog, ProposalStore  # noqa: E402
from server import build  # noqa: E402

PO = dict(supplier="Northwind Metals", sku="BRK-220", qty=400, unit_price=18.50)


class Harness(unittest.TestCase):
    def setUp(self) -> None:
        self.state = tempfile.mkdtemp()
        self.server, self.gov, self.wh = build(self.state)

    def call(self, tool: str, **args) -> dict:
        async def go() -> dict:
            async with Client(self.server) as client:
                result = await client.call_tool(tool, args)
                return json.loads(result.content[0].text)
        return asyncio.run(go())

    def approve(self, proposal_id: str) -> None:
        self.gov.proposals.decide(proposal_id, "tester", approve=True)


class ApprovalGateTests(Harness):
    def test_high_risk_call_returns_proposal_and_changes_nothing(self):
        out = self.call("create_purchase_order", **PO)
        self.assertEqual(out["status"], "approval_required")
        self.assertEqual(self.wh.orders, {})

    def test_approved_call_runs_once(self):
        pid = self.call("create_purchase_order", **PO)["proposal_id"]
        self.approve(pid)
        first = self.call("create_purchase_order", **PO, proposal_id=pid)
        replay = self.call("create_purchase_order", **PO, proposal_id=pid)
        self.assertEqual(first["status"], "executed")
        self.assertEqual(first["approved_by"], "tester")
        self.assertEqual(replay["reason"], "this approval was already used")
        self.assertEqual(len(self.wh.orders), 1)

    def test_approval_is_bound_to_exact_arguments(self):
        pid = self.call("create_purchase_order", **PO)["proposal_id"]
        self.approve(pid)
        out = self.call("create_purchase_order", **{**PO, "qty": 4000}, proposal_id=pid)
        self.assertEqual(out["status"], "rejected")
        self.assertEqual(self.wh.orders, {})

    def test_denied_proposal_cannot_run(self):
        pid = self.call("create_purchase_order", **PO)["proposal_id"]
        self.gov.proposals.decide(pid, "tester", approve=False, note="wrong supplier")
        out = self.call("create_purchase_order", **PO, proposal_id=pid)
        self.assertIn("wrong supplier", out["reason"])

    def test_low_risk_write_runs_without_a_human(self):
        out = self.call("adjust_stock", sku="BRK-220", delta=-4, reason="damaged")
        self.assertEqual(out["approved_by"], "auto:policy")
        self.assertEqual(self.wh.stock["BRK-220"], 136)

    def test_hard_rule_denies_before_asking_anyone(self):
        out = self.call("adjust_stock", sku="BRK-220", delta=-9999, reason="clear out")
        self.assertEqual(out["status"], "denied")
        self.assertEqual(self.gov.proposals.pending(), [])

    def test_tools_advertise_annotations_and_proposal_id(self):
        async def go():
            async with Client(self.server) as client:
                return {t.name: t for t in (await client.list_tools()).tools}
        tools = asyncio.run(go())
        self.assertTrue(tools["get_stock"].annotations.read_only_hint)
        self.assertTrue(tools["cancel_purchase_order"].annotations.destructive_hint)
        self.assertIn("proposal_id", tools["create_purchase_order"].input_schema["properties"])
        self.assertNotIn("proposal_id", tools["get_stock"].input_schema["properties"])


class ExpiryTests(unittest.TestCase):
    def test_approval_expires(self):
        clock = [1000.0]
        store = ProposalStore(Path(tempfile.mkdtemp()) / "p.json", ttl_seconds=60,
                              now=lambda: clock[0])
        p = store.create("create_purchase_order", PO, "order", "high")
        store.decide(p.id, "tester", approve=True)
        clock[0] += 61
        with self.assertRaisesRegex(ApprovalError, "expired"):
            store.consume(p.id, "create_purchase_order", PO)


class RollbackTests(Harness):
    def test_rollback_compensates_and_keeps_the_record(self):
        pid = self.call("create_purchase_order", **PO)["proposal_id"]
        self.approve(pid)
        change = self.call("create_purchase_order", **PO, proposal_id=pid)["change_id"]
        rb = self.call("rollback_change", change_id=change)
        self.assertEqual(rb["status"], "approval_required")   # same tier as the change
        self.approve(rb["proposal_id"])
        self.call("rollback_change", change_id=change, proposal_id=rb["proposal_id"])
        self.assertEqual(self.wh.orders["PO-1001"].status, "cancelled")

    def test_low_risk_rollback_restores_state(self):
        change = self.call("adjust_stock", sku="BRK-220", delta=-4, reason="x")["change_id"]
        out = self.call("rollback_change", change_id=change)
        self.assertEqual(out["status"], "executed")
        self.assertEqual(self.wh.stock["BRK-220"], 140)

    def test_rollback_refuses_after_drift(self):
        change = self.call("adjust_stock", sku="BRK-220", delta=-4, reason="x")["change_id"]
        self.call("adjust_stock", sku="BRK-220", delta=3, reason="y")
        out = self.call("rollback_change", change_id=change)
        self.assertEqual(out["status"], "denied")
        self.assertEqual(self.wh.stock["BRK-220"], 139)

    def test_rollback_only_once(self):
        change = self.call("adjust_stock", sku="BRK-220", delta=-4, reason="x")["change_id"]
        self.call("rollback_change", change_id=change)
        again = self.call("rollback_change", change_id=change)
        self.assertIn("already rolled back", again["reason"])


class AuditTests(Harness):
    def test_every_call_is_logged_and_chain_verifies(self):
        self.call("get_stock", sku="BRK-220")
        self.call("adjust_stock", sku="BRK-220", delta=-4, reason="x")
        self.call("create_purchase_order", **PO)
        events = [e["event"] for e in self.gov.audit.entries()]
        self.assertEqual(events, ["read", "executed", "proposed"])
        self.assertEqual(self.gov.audit.verify(), (True, None))

    def test_tampering_is_detected(self):
        self.call("adjust_stock", sku="BRK-220", delta=-4, reason="x")
        self.call("adjust_stock", sku="BRK-220", delta=-2, reason="y")
        path = self.gov.audit.path
        lines = path.read_text().splitlines()
        lines[0] = lines[0].replace('"delta":-4', '"delta":-1')
        path.write_text("\n".join(lines) + "\n")
        self.assertEqual(AuditLog(path).verify(), (False, 1))

    def test_deleting_an_entry_is_detected(self):
        for d in (-1, -2, -3):
            self.call("adjust_stock", sku="BRK-220", delta=d, reason="x")
        path = self.gov.audit.path
        lines = path.read_text().splitlines()
        del lines[1]
        path.write_text("\n".join(lines) + "\n")
        self.assertEqual(AuditLog(path).verify(), (False, 2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
