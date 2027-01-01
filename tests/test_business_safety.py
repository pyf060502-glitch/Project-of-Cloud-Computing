"""A 提供的需求与收费验收向量。通过公开入口运行，不连接远程服务。"""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace

from rental.application import WORK_EXAMPLE, create_harness, create_workflow
from test_intake import Script, update


HARD_REQUIREMENTS = ("只接受合租", "必须允许养猫", "必须有末班车能在加班后回家")
BASE_FIELDS = dict(destination="中关村", commute=45, monthly=3200, upfront=10000,
                   count=2, move_in="2027-02-01", days_per_month=22)


def run_query(query, *, subset=False):
    # 只提交原文确实包含的基础字段，模拟模型漏读额外要求，后续交回离线策略。
    client = Script(update(BASE_FIELDS.copy())) if subset else None
    with closing(sqlite3.connect(":memory:")) as db:
        return create_workflow(db, query, client=client).run()


class BusinessSafetyTests(unittest.TestCase):
    def test_equivalent_queries_and_commute_days(self):
        for query, days, monthly in (
            (WORK_EXAMPLE, 22, 289200),
            ("找两套，签约最多１万元，月总支出３，２００元，通勤最多４５分钟，"
             "工作地中关村，每月通勤22天，2027-02-01入住", 22, 289200),
            (WORK_EXAMPLE.replace("22天", "10天"), 10, 282000),
        ):
            with self.subTest(query=query):
                report = run_query(query)
                self.assertEqual(report["status"], "COMPLETE")
                self.assertEqual(report["constraints"]["work"]["days_per_month"], days)
                self.assertEqual(report["constraints"]["budget"],
                                 dict(monthly_fen=320000, upfront_fen=1000000))
                best = report["recommendations"][0]
                self.assertEqual((best["listing_id"], best["monthly_fen"]), ("H07", monthly))

    def test_unresolved_conditions_require_clarification(self):
        for extra in (*HARD_REQUIREMENTS, "工作地望京", "每月通勤10天", "月总预算2800元",
                      "签约最多5000元", "月租不超2500元", "2027-03-01入住"):
            with self.subTest(extra=extra):
                report = run_query(WORK_EXAMPLE + "，" + extra)
                self.assertEqual(report["status"], "WAITING")
                self.assertTrue(report["questions"])
                self.assertFalse(report["recommendations"])

    def test_model_fields_cover_complete_baseline(self):
        report = run_query(WORK_EXAMPLE, subset=True)
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual([r["listing_id"] for r in report["recommendations"]], ["H07", "H05"])

    def test_fee_change_drives_search_and_verified_ranking(self):
        for charge, total, searches, expected in (
            (None, 311200, 1, {"H03", "H05"}),
            ("签约时每月支付宽带费88元。", 320000, 1, {"H03", "H05"}),
            ("签约时每月支付宽带费88.01元。", 320001, 2, {"H07", "H05"}),
        ):
            with self.subTest(charge=charge):
                harness = create_harness(contract="late", page_size=5)
                snapshot = harness.host.snapshot
                lease = snapshot.leases["H03"]
                clauses = tuple(c for c in lease.clauses if c[0] != "7")
                if charge:
                    clauses += (("7", charge),)
                changed = lease.model_copy(update={"clauses": clauses})
                harness.host.snapshot = replace(snapshot, leases={**snapshot.leases, "H03": changed})
                harness.run()
                self.assertEqual(harness.status, "COMPLETE")
                self.assertEqual(harness.host.rows["H03"].bill["monthly_fen"], total)
                self.assertEqual(sum(t["action"] == "search" for t in harness.trace), searches)
                revisions = [t["tools"] for t in harness.trace if t["action"] == "revise"]
                self.assertEqual(revisions, [["calculate_cost"]] if charge else [])
                self.assertEqual({r["listing_id"] for r in harness.ranking["items"][:2]}, expected)
