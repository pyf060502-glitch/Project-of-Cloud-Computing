"""离线宿主回归：验证派发后保存的原始证据在复算和排序时仍有约束力。"""

import unittest
from copy import deepcopy

from rental.application import create_harness


class DispatchEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.host = create_harness().host
        self.host.scout(5)

    def reprice(self):
        self.host.analyze(["H03"])
        first = self.host.rows["H03"].bill
        self.assertEqual((first["basis"], first["monthly_fen"]), ("PROVISIONAL", 311200))
        self.host.audit(["H03"])
        self.host.analyze(["H03"], cost_only=True)
        bill = self.host.rows["H03"].bill
        self.assertEqual((bill["basis"], bill["monthly_fen"]), ("REVIEWED", 346400))
        self.assertEqual(self.host.bills[first["cost_ref"]]["monthly_fen"], 311200)
        return bill

    def test_rebalanced_bill_cannot_hide_fees(self):
        bill = self.reprice()
        ref = bill["cost_ref"]
        original = self.host.evidence[ref]["result"]["data"]
        # 同时改动排序输入和展示账单，保留收费编号，分项之和仍与篡改后的金额一致。
        del bill["items_fen"]["management"], bill["items_fen"]["internet"]
        bill["monthly_fen"] = sum(bill["items_fen"].values())
        self.host.bills[ref] = deepcopy(bill)
        self.assertEqual(bill["monthly_fen"], 311200)
        self.assertEqual(bill["applied_fee_ids"], original["applied_fee_ids"])
        self.assertEqual(original["monthly_fen"], 346400)
        with self.assertRaisesRegex(ValueError, "账单明细"):
            self.host.rank()

    def test_wrong_destination_stops_reuse_before_dispatch(self):
        self.reprice()
        count = len(self.host.calls)
        fare = self.host.fares["H03"]
        self.host.fares["H03"] = fare.model_copy(update={"destination": "WJ"})
        with self.assertRaisesRegex(ValueError, "通勤证据"):
            self.host.analyze(["H03"], cost_only=True)
        self.assertEqual(len(self.host.calls), count)

    def test_expiry_returns_verified_listing_to_pending(self):
        self.host.audit(["H05"])
        self.host.analyze(["H05"])
        self.assertEqual([r["listing_id"] for r in self.host.rank()["items"]], ["H05"])
        expiry = self.host.reviews["H05"].expires_at
        self.assertLess(expiry, self.host.rows["H05"].expires_at)
        self.host.clock = lambda: expiry
        ranked = self.host.rank()
        self.assertEqual(ranked["items"], [])
        self.assertIn("H05", [r["listing_id"] for r in ranked["pending"]])

    def test_repeat_reviewed_cost_reuses_fare_without_double_charging(self):
        first = self.reprice()
        count = len(self.host.calls)
        self.host.analyze(["H03"], cost_only=True)
        self.assertEqual([c.name for c in self.host.calls[count:]], ["calculate_cost"])
        again = self.host.rows["H03"].bill
        self.assertNotEqual(first["cost_ref"], again["cost_ref"])
        self.assertEqual(len(set(again["applied_fee_ids"])), 2)
        for field in ("items_fen", "upfront_items_fen", "applied_fee_ids", "monthly_fen", "upfront_fen"):
            self.assertEqual(first[field], again[field])

    def test_unassigned_or_duplicate_listings_are_not_dispatched(self):
        count = len(self.host.messages)
        for ids in (["H03", "H03"], ["H08"]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                self.host.audit(ids)
        self.assertEqual(len(self.host.messages), count)
