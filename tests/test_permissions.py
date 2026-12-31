"""离线验证权限的委派、独立审核、用户确认和恢复边界。"""

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from rental.orchestration.permissions import PermissionManager

TRIP, COST, REVIEW = "lookup_commute", "calculate_cost", "review_permission"
IDS = ["H03", "H05"]
FIELDS = ["fare", "rent"]


class PermissionsTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.pm = self.connect(self.db)
        self.pm.register("Coordinator", "manager", 1, ["list_tasks"], initial=["list_tasks"],
                         objects=IDS, fields=FIELDS, delegable=[TRIP, COST], uses=10)
        self.pm.register("Auditor", "audit", 1, [REVIEW, "get_evidence"], initial=[REVIEW],
                         objects=IDS, fields=FIELDS)
        self.delegate()
        self.db.commit()

    def connect(self, db, session="rental", user="local"):
        return PermissionManager(db, session, clock=lambda: self.now, user_id=user)

    def delegate(self, name="analysis", initial=(TRIP,), **options):
        args = dict(objects=IDS, fields=FIELDS, initial=initial, purpose="核对费用")
        args.update(options)
        return self.pm.delegate("manager", "Analyst", name, 1, [TRIP, COST], **args)

    def request(self, **options):
        args = dict(objects=["H03"], fields=["fare"])
        args.update(options)
        return self.pm.request("analysis", COST, "查通勤总费用", **args)

    def review(self, request, verdict="APPROVE", **options):
        return self.pm.review(request["request_id"], "audit", verdict, "核算必需", **options)

    def decide(self, request, agreed=True, **options):
        kwargs = dict(version=1, scope_id=request["scope_id"])
        kwargs.update(options)
        return self.pm.decide(request["request_id"], agreed, **kwargs)

    def test_separate_discovery_request_use_delegation(self):
        self.assertEqual(set(self.pm.list_capabilities("analysis")), {COST, TRIP})
        self.assertFalse(self.pm.allowed("manager", TRIP))
        self.assertTrue(self.pm.allowed("analysis", TRIP, objects=["H03"], fields=["fare"]))
        self.assertFalse(self.pm.allowed("analysis", COST))
        self.assertEqual(self.pm.policy("analysis")["delegable"], [])
        self.assertFalse(self.pm.allowed("analysis", TRIP, objects=["H07"]))
        self.assertFalse(self.pm.allowed("analysis", TRIP, fields=["address"]))
        self.assertFalse(self.pm.allowed("analysis", TRIP, version=2))
        with self.assertRaises(PermissionError):
            self.pm.consume("analysis", COST, "charge", objects=["H03"])
        with self.assertRaises(PermissionError):
            self.pm.delegate("analysis", "Scout", "new", 1, [TRIP], initial=[TRIP])
        self.delegate("full", initial=[COST])
        row = self.pm.request("full", COST, "核费", objects=["H03"])
        self.assertEqual(row["status"], "ALREADY_GRANTED")
        self.assertEqual(self.pm.pending(), [])

    def test_parent_cannot_expand_scope_identity_or_budget(self):
        for options in (dict(objects=["H07"]), dict(fields=["address"]), dict(uses=11),
                        dict(initial=["another"]), dict(expires_at=self.now + timedelta(days=1))):
            with self.subTest(options=options), self.assertRaises(PermissionError):
                self.delegate("another", **options)
        with self.assertRaises(PermissionError):
            self.pm.delegate("manager", "Analyst", "child", 1, ["another"], initial=["another"])
        with self.assertRaises(PermissionError):
            self.pm.delegate("manager", "Auditor", "review", 1, [REVIEW])
        with self.assertRaises(PermissionError):
            self.pm.close_task("audit", actor_task_id="manager")
        self.assertTrue(self.pm.allowed("audit", REVIEW))
        with self.assertRaises(PermissionError):
            self.pm.review(self.request()["request_id"], "manager", "APPROVE", "自行同意")
        self.pm.close_task("analysis", actor_task_id="manager")
        self.assertFalse(self.pm.allowed("analysis", TRIP))

    def test_host_policy_can_allow_discovery_without_request(self):
        self.delegate("limited", requestable=[TRIP])
        self.assertIn(COST, self.pm.list_capabilities("limited"))
        with self.assertRaises(PermissionError):
            self.pm.request("limited", COST, "查费用")
        for options in (dict(uses=0), dict(uses=True), dict(uses=11), dict(objects=["H07"]),
                        dict(fields=["address"]), dict(objects="H03")):
            with self.subTest(options=options), self.assertRaises(PermissionError):
                self.request(**options)
        self.assertEqual(self.pm.pending(), [])

    def test_review_can_only_narrow_consent_bound_to_owner_version_and_shown_scope(self):
        request = self.request(objects=IDS, fields=FIELDS, uses=3)
        self.assertEqual(request["status"], "PENDING_REVIEW")
        with self.assertRaises(PermissionError):
            self.decide(request)
        for options in (dict(uses=4), dict(objects=["H04"]), dict(fields=["address"])):
            with self.subTest(options=options), self.assertRaises(PermissionError):
                self.review(request, **options)
        reviewed = self.review(request, objects=["H03"], fields=["fare"], uses=1)
        self.assertEqual(reviewed["status"], "PENDING_USER")
        self.assertNotEqual(reviewed["scope_id"], request["scope_id"])
        self.assertFalse(self.pm.allowed("analysis", COST))
        for options in (dict(version=2), dict(scope_id=request["scope_id"]), dict(user_id="other")):
            with self.subTest(options=options), self.assertRaises(PermissionError):
                self.decide(reviewed, **options)
        with self.assertRaises(PermissionError):
            self.decide(reviewed, "yes")
        self.assertFalse(self.pm.allowed("analysis", COST))
        result = self.decide(reviewed)
        self.assertEqual(result["status"], "APPROVED")
        self.assertEqual(result, self.decide(reviewed))
        self.assertTrue(self.pm.allowed("analysis", COST, objects=["H03"], fields=["fare"]))
        self.assertFalse(self.pm.allowed("analysis", COST, objects=["H05"]))
        self.assertFalse(self.pm.allowed("analysis", COST, fields=["rent"]))
        self.assertEqual(sum(e["event"] == "APPROVED" for e in self.pm.history()), 1)

    def test_redelegation_cannot_skip_review_or_multiply_narrow_grants(self):
        row = self.request(objects=IDS)
        with self.assertRaises(PermissionError):
            self.delegate("bypass", initial={COST}, objects={"H05"})
        self.decide(self.review(row, objects=["H03"]))
        for key in IDS:
            with self.assertRaises(PermissionError):
                self.delegate("duplicate", initial={COST}, objects={key})
        self.pm.revoke(next(g["grant_id"] for g in self.pm.list_permissions("analysis")
                            if g["capability"] == TRIP))
        with self.assertRaises(PermissionError):
            self.delegate("replacement", initial={TRIP})
        with self.assertRaises(PermissionError):
            self.pm.request("analysis", TRIP, "重新请求", objects=["H03"])

    def test_version_change_closes_old_work_and_rejects_recreated_old_task(self):
        row = self.review(self.request())
        self.pm.consume("analysis", TRIP, "trip")
        self.pm.advance_version(2)
        self.assertFalse(self.pm.allowed("analysis", TRIP))
        self.assertEqual(self.pm.pending(), [])
        with self.assertRaises(PermissionError):
            self.pm.check_result("analysis", "trip", version=1)
        with self.assertRaises(PermissionError):
            self.decide(row)
        with self.assertRaises(PermissionError):
            self.pm.register("Coordinator", "stale", 1, [])
        with self.assertRaises(PermissionError):
            self.pm.advance_version(1)
        self.pm.register("Auditor", "current", 2, {REVIEW}, initial={REVIEW})
        self.assertTrue(self.pm.allowed("current", REVIEW))

    def test_reopen_duplicate_and_last_use_result_verification(self):
        with self.db:
            request = self.request(request_id="first")
            self.assertEqual(request, self.request(request_id="second"))
            self.assertEqual(request, self.request(request_id="first"))
            with self.assertRaises(PermissionError):
                self.request(request_id="first", objects=["H05"])
            reviewed = self.review(request)
            self.decide(reviewed)
            self.assertTrue(self.pm.consume("analysis", COST, "call", objects=["H03"]))
        # 模拟从持久化快照启动新的进程，完全重新建立管理器。
        restored = sqlite3.connect(":memory:")
        self.addCleanup(restored.close)
        self.db.backup(restored)
        self.pm = self.connect(restored)
        self.assertEqual(self.decide(reviewed)["status"], "APPROVED")
        self.assertFalse(self.pm.consume("analysis", COST, "call", objects=["H03"]))
        with self.assertRaises(PermissionError):
            self.pm.consume("analysis", TRIP, "call", objects=["H03"])
        with self.assertRaises(PermissionError):
            self.pm.consume("analysis", COST, "next", objects=["H03"])
        self.pm.check_result("analysis", "call", version=1)
        with self.assertRaises(PermissionError):
            self.pm.check_result("analysis", "call", version=2)
        self.assertFalse(self.pm.allowed("analysis", COST))
        self.assertEqual(sum(e["event"] == "CONSUMED" and e["capability"] == COST
                             for e in self.pm.history()), 1)

    def test_denied_cannot_be_repackaged_or_silently_granted(self):
        declined = self.review(self.request(), "DENY")
        self.assertEqual(declined["status"], "DENIED")
        self.assertEqual(declined, self.request())
        self.assertEqual(self.pm.pending(), [])
        with self.assertRaises(PermissionError):
            self.delegate("another", initial=[COST])
        with self.assertRaises(PermissionError):
            self.request(objects=IDS)
        self.assertFalse(self.pm.allowed("analysis", COST))
        reviewed = self.review(self.request(objects=["H05"]))
        declined = self.decide(reviewed, False)
        self.assertEqual(declined["status"], "DENIED")
        self.assertEqual(declined, self.decide(reviewed, False))
        with self.assertRaises(PermissionError):
            self.decide(reviewed)
        self.assertEqual(self.pm.pending(), [])

    def test_more_information_and_independent_human_review(self):
        row = self.review(self.request(), "MORE")
        self.assertEqual(row["status"], "NEEDS_INFO")
        with self.assertRaises(PermissionError):
            self.decide(row)
        with self.assertRaises(PermissionError):
            self.pm.supplement(row["request_id"], "manager", "替它说明")
        revised = self.pm.supplement(row["request_id"], "analysis", "原通勤证据没有月总")
        self.assertEqual(self.review(revised)["status"], "PENDING_USER")
        own = self.pm.request("audit", "get_evidence", "查反例", objects=["H05"])
        self.assertTrue(own["manual_review"])
        with self.assertRaises(PermissionError):
            self.review(own)
        self.assertFalse(self.pm.allowed("audit", "get_evidence"))
        self.decide(own)
        self.assertTrue(self.pm.allowed("audit", "get_evidence"))

    def test_expiry_revoke_task_cancel_and_late_result(self):
        row = self.review(self.request())
        self.now += timedelta(minutes=5)
        self.assertEqual([r["status"] for r in self.pm.sweep()], ["EXPIRED"])
        self.assertEqual(self.pm.sweep(), [])
        with self.assertRaises(PermissionError):
            self.decide(row)
        result = self.decide(self.review(self.request()))
        self.pm.consume("analysis", COST, "cost", objects=["H03"])
        self.pm.revoke(result["grant_id"])
        with self.assertRaises(PermissionError):
            self.pm.check_result("analysis", "cost", version=1)
        with self.assertRaises(PermissionError):
            self.decide(result)
        other = self.review(self.request(objects=["H05"]))
        self.pm.close_task("analysis")
        self.assertEqual(self.pm.get(other["request_id"])["status"], "REVOKED")
        with self.assertRaises(PermissionError):
            self.decide(other)
        self.now += timedelta(hours=1)
        self.assertFalse(self.pm.allowed("audit", REVIEW))

    def test_approval_and_wakeup_share_callers_transaction_and_session(self):
        with self.db:
            row = self.review(self.request())
        with self.assertRaises(RuntimeError), self.db:
            self.decide(row)
            raise RuntimeError("模拟收件箱写入中断")
        self.assertEqual(self.pm.get(row["request_id"])["status"], "PENDING_USER")
        self.assertFalse(self.pm.allowed("analysis", COST))
        with self.assertRaises(PermissionError):
            self.connect(self.db, user="someone-else")
        other = self.connect(self.db, session="different")
        self.assertFalse(other.allowed("analysis", TRIP))
        with self.assertRaises(PermissionError):
            other.get(row["request_id"])
        self.assertEqual(other.history(), [])
