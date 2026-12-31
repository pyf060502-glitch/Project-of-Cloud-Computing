"""独立审核的状态、证据、重审和事务边界。"""

import sqlite3
import unittest

from rental.orchestration.review import ReviewLedger


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.ledger = ReviewLedger(self.db, "first")
        self.exclusion = dict(listing_id="sample", distance_km=16,
                              commute_limit_min=45, constraint_version=2)

    def test_mandatory_events_cannot_be_silenced_by_stop_or_delivery(self):
        mandatory = ["permission", "relax", "no_match", "recommendation", "visit",
                     "external", "request_review"]
        for name in mandatory:
            self.ledger.record(name, name, {})
        self.assertEqual(len(self.ledger.drain()), len(mandatory))
        self.assertFalse(self.ledger.drain())
        self.assertEqual([d["kind"] for d in self.ledger.pending()], mandatory)
        for name in mandatory:
            with self.assertRaisesRegex(ValueError, "FORBIDDEN"):
                self.ledger.submit(name, 1, "PASS", "管家决定结束", actor="Coordinator")
            self.ledger.submit(name, 1, "WARNING", "提醒用户检查时段")
        self.assertFalse(self.ledger.pending())
        with self.assertRaises(ValueError):
            self.ledger.record("other", "unknown", {})

    def test_observer_gets_batch_without_private_data_or_low_level_noise(self):
        events = ["plan_changed", "task_complete", "task_failed", "exclusion",
                  "conflict", "fee_changed", "disagreement"]
        for event in events + ["tool", "memory", "context"]:
            self.ledger.record(event, event, {"listing_id": "L", "raw": "private"})
        self.assertFalse(self.ledger.pending())
        self.ledger.record("must", "visit", {})
        batch = self.ledger.drain()
        self.assertEqual([item["kind"] for item in batch], ["visit", *events])
        self.assertNotIn("private", str(batch))
        self.assertNotIn("private", str(self.ledger.inspect("tool")))
        self.assertEqual(self.ledger.inspect("exclusion")["payload"]["raw"], "private")
        self.assertEqual(len(self.ledger.history()), len(events) + 4)
        with self.assertRaisesRegex(ValueError, "FORBIDDEN"):
            self.ledger.submit("context", 1, "BLOCK", "底层日志不接受审核意见")

    def test_distance_is_not_a_commute_and_correction_requires_review(self):
        self.ledger.record("d", "exclusion", self.exclusion, evidence_refs=["distance"])
        self.assertEqual(self.ledger.drain()[0]["level"], "observe")
        self.assertEqual(self.ledger.check_constraints("d")["status"], "UNKNOWN")
        route = dict(listing_id="sample", commute_min=35)
        check = self.ledger.check_constraints("d", route)
        self.assertEqual((check["status"], check["suggested_verdict"]), ("MET", "REVIEW"))
        self.ledger.submit("d", 1, "REVIEW", check["reason"], ["route"], allowed_refs=["route"],
                           suggestion="重新评估")
        self.assertEqual(self.ledger.pending()[0]["review_refs"], ["route"])
        revision = dict(self.exclusion, reconsidered=True)
        with self.assertRaisesRegex(ValueError, "NEEDS_EVIDENCE"):
            self.ledger.record("d", "exclusion", revision, version=2, evidence_refs=["distance"])
        self.ledger.record("d", "exclusion", revision, version=2, evidence_refs=["route"])
        self.assertEqual(self.ledger.pending()[0]["level"], "mandatory")
        with self.assertRaisesRegex(ValueError, "STALE"):
            self.ledger.submit("d", 1, "PASS", "过期意见")
        check = self.ledger.check_constraints("d", route)
        self.assertEqual(check["suggested_verdict"], "PASS")
        self.ledger.submit("d", 2, "PASS", check["reason"], ["route"])
        self.assertFalse(self.ledger.pending())
        self.assertEqual([d["verdict"] for d in self.ledger.history()], ["REVIEW", "PASS"])

    def test_no_self_review_even_after_restart(self):
        self.ledger.record("ask", "permission", {}, actor="Auditor")
        self.db.commit()
        reopened = sqlite3.connect(":memory:")
        self.addCleanup(reopened.close)
        self.db.backup(reopened)
        restart = ReviewLedger(reopened, "first")
        self.assertEqual(restart.pending()[0]["actor"], "Auditor")
        for actor in ("Auditor", "Coordinator", "Host"):
            with self.assertRaisesRegex(ValueError, "FORBIDDEN"):
                restart.submit("ask", 1, "PASS", "授权", actor=actor)
        restart.submit("ask", 1, "BLOCK", "材料范围过大", actor="User")
        self.assertEqual(restart.pending()[0]["verdict"], "BLOCK")

    def test_isolated_immutable_evidence_and_no_tampering(self):
        other = ReviewLedger(self.db, "second")
        created = self.ledger.record("d", "recommendation", self.exclusion,
                                     evidence_refs=["evidence"])
        created["payload"]["listing_id"] = "changed"
        self.assertEqual(self.ledger.inspect("d")["payload"], self.exclusion)
        with self.assertRaisesRegex(ValueError, "UNKNOWN"):
            other.inspect("d")
        self.assertFalse(other.drain())
        for actor in ("Coordinator", "User", "Scout", "Analyst"):
            with self.assertRaisesRegex(ValueError, "FORBIDDEN"):
                self.ledger.submit("d", 1, "PASS", "通过", actor=actor)
        with self.assertRaisesRegex(ValueError, "SCOPE"):
            self.ledger.submit("d", 1, "PASS", "通过", ["another"])
        for args in [(1, "SKIP", "关闭"), (True, "PASS", "关闭"), (1, "PASS", " ")]:
            with self.assertRaises(ValueError):
                self.ledger.submit("d", *args)
        self.assertEqual(len(self.ledger.pending()), 1)

    def test_duplicate_challenges_and_retries_are_bounded(self):
        ledger = ReviewLedger(self.db, "first", max_rounds=2)
        for _ in range(2):
            ledger.record("d", "no_match", {})
        self.assertEqual(len(ledger.drain()), 1)
        with self.assertRaisesRegex(ValueError, "CONFLICT"):
            ledger.record("d", "no_match", {}, version=2, evidence_refs=["new"])
        for _ in range(2):
            ledger.submit("d", 1, "BLOCK", "尚未检查其他候选")
        ledger.record("d", "no_match", {})
        self.assertEqual(len(ledger.history()), 1)
        self.assertFalse(ledger.drain())
        with self.assertRaisesRegex(ValueError, "CLOSED"):
            ledger.submit("d", 1, "PASS", "覆盖旧结论")
        for kind, body in [("tool", {}), ("no_match", {"listing_id": "other"})]:
            with self.assertRaisesRegex(ValueError, "CONFLICT"):
                ledger.record("d", kind, body, version=2, evidence_refs=["new"])
        ledger.record("d", "no_match", {}, version=2, evidence_refs=["new"])
        ledger.submit("d", 2, "REVIEW", "仍有缺口")
        ledger = ReviewLedger(self.db, "first", max_rounds=100)
        with self.assertRaisesRegex(ValueError, "LIMIT"):
            ledger.record("d", "no_match", {}, version=3, evidence_refs=["more"])
        self.assertEqual(ledger.pending()[0]["version"], 2)

    def test_host_rollback_requeues_failed_delivery_and_undoes_reviews(self):
        self.ledger.record("v", "visit", {})
        self.db.commit()
        batch = self.ledger.drain()
        self.db.rollback()
        self.assertEqual(self.ledger.drain(), batch)
        self.db.commit()
        self.ledger.submit("v", 1, "PASS", "本轮核查通过")
        self.db.rollback()
        self.assertEqual(self.ledger.pending()[0]["verdict"], "PENDING")

    def test_check_uses_scoped_facts_not_model_assertions(self):
        self.ledger.record("f", "recommendation", dict(self.exclusion, commute_min=12))
        check = self.ledger.check_constraints
        self.assertEqual(check("f")["status"], "UNKNOWN")
        for facts in ({"commute_min": True}, {"commute_min": -1},
                      {"listing_id": "other"}, {"constraint_version": 1}):
            with self.assertRaises(ValueError):
                check("f", facts)
        self.assertEqual(check("f", {"commute_min": 45})["suggested_verdict"], "PASS")
        violation = check("f", {"commute_min": 46})
        self.assertEqual((violation["status"], violation["suggested_verdict"]), ("VIOLATED", "BLOCK"))
        self.ledger.record("e", "exclusion", self.exclusion)
        self.assertEqual(check("e", {"commute_min": 46})["suggested_verdict"], "PASS")
