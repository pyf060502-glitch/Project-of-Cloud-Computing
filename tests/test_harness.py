"""真实业务工具 + 离线模型，绝不访问外部服务。"""

import json
import unittest
from dataclasses import replace
from unittest.mock import patch

from evaluation.harness import CASES, evaluate
from rental.adapters.offline import OfflineClient
from rental.agents.model import ModelResponse
from rental.application import create_harness
from rental.agents.coordinator import Coordinator, Job


class ScriptedPlanner(OfflineClient):
    def __init__(self, policy):
        self.policy = policy

    def complete(self, system, data, timeout):
        return ModelResponse(content=json.dumps(self.policy(data)), model="test-only",
                             input_tokens=17, output_tokens=3)


class HarnessTests(unittest.TestCase):
    def test_coordinator_independent_decision(self):
        jobs = [Job("estimate", ("candidate",), "暂算"), Job("audit", ("candidate",), "核条款")]
        agent = Coordinator()
        self.assertEqual(agent.choose(jobs, {"fees_discovered": False}, 1).action, "estimate")
        self.assertEqual(agent.choose(jobs, {"fees_discovered": True}, 1).action, "audit")

    def test_midrun_tightening_keeps_evidence_and_versions(self):
        h = create_harness()
        h.step()
        h.step()
        old = h.host.fares["H03"].record_id
        h.tighten_commute(30)
        report = h.run()
        self.assertEqual(h.host.fares["H03"].record_id, old)
        self.assertIn(old, report["events"][0]["reused_fares"])
        self.assertEqual(h.host.messages[0].constraint_version, 1)
        self.assertEqual(h.host.messages[-1].constraint_version, 2)
        self.assertNotIn("H03", report["trace"][2]["listing_ids"])
        self.assertEqual([r["listing_id"] for r in report["recommendations"]], ["H07"])
        self.assertEqual(report["status"], "PARTIAL")

    def test_no_unverified_claim_overwrites_a_bill(self):
        h = create_harness()
        h.step()
        h.step()
        h.dispute_monthly("H03", 290000)
        self.assertEqual(h.disputes["H03"]["status"], "PENDING")
        self.assertEqual(h.host.rows["H03"].bill["monthly_fen"], 311200)
        dispute = h.run()["disputes"]["H03"]
        self.assertEqual((dispute["status"], dispute["actual_fen"]), ("REJECTED", 346400))
        self.assertEqual(h.host.bills[dispute["cost_ref"]]["monthly_fen"], 346400)

    def test_fixed_schedule_preserves_role_slots_and_counts_idle_budget(self):
        h = create_harness(strategy="round_robin", max_steps=4)
        report = h.run()
        self.assertEqual(report["status"], "BLOCKED")
        self.assertEqual(report["metrics"]["idle_turns"], 1)
        self.assertEqual([t["role"] for t in report["trace"]], ["Scout", "Analyst", "Auditor"])
        self.assertEqual(report["events"][-1]["role"], "Scout")

    def test_offline_evaluation(self):
        for case in CASES:
            with self.subTest(case=case.name):
                self.assertEqual(evaluate(case)["failures"], [])

    def test_single_step_and_continue(self):
        h = create_harness("帮我找两套中关村附近的房子，每月总支出不能超过 3200 元。")
        h.step()
        self.assertEqual(len(h.trace), 1)
        self.assertEqual(h.status, "RUNNING")
        self.assertFalse(h.report()["recommendations"])
        report = h.run()
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual([r["listing_id"] for r in report["recommendations"]], ["H07", "H05"])
        self.assertEqual(len(h.host.messages), len(h.trace)*4)
        for idx, t in enumerate(h.trace):
            request, plan, task, reply = h.host.messages[4*idx:4*idx+4]
            assignment = plan.check_reply(request).output["assignments"][0]
            self.assertEqual(assignment["role"], task.recipient)
            self.assertEqual(assignment["input"], task.payload["input"])
            self.assertEqual(reply.check_reply(task).status, t["status"])
        self.assertTrue(any(t["decision"] == "REPLAN" for t in h.trace))
        self.assertEqual(report["metrics"]["model_calls"], 0)
        before = len(h.host.calls)
        h.step()
        self.assertEqual(len(h.host.calls), before)

    def test_no_fixed_order_for_model(self):
        def choose(data):
            self.assertNotIn("options", data)
            rows = data["facts"]["progress"]
            revision = data["plan"]["revision"]
            if not rows:
                step = dict(action="search", role="Scout", ids=[], goal="补充调查样本")
            elif missing := [key for key, row in rows.items() if not row["reviewed"]]:
                step = dict(action="audit", role="Auditor", ids=missing, goal="优先核对强制收费")
            else:
                step = dict(action="price", role="Analyst", ids=list(rows), goal="核对真实开支")
            return dict(tool="submit_plan" if revision == 0 else "update_plan",
                        revision=revision, steps=[step])

        with patch("rental.application.ChatClient.from_env", return_value=ScriptedPlanner(choose)):
            report = create_harness(live=True).run()
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(report["trace"][1]["role"], "Auditor")
        self.assertEqual(report["metrics"]["revisions"], 0)
        self.assertEqual(report["metrics"]["tokens"], 20*len(report["trace"]))

    def test_invalid_planner_proposals_never_execute(self):
        for value in [{"index": -1}, {"index": True}, {"index": 0, "budget": 0}, {"index": 1}, {"index": 0}]:
            with self.subTest(value=value):
                h = create_harness()
                h.coordinator.client = ScriptedPlanner(lambda data: value)
                self.assertEqual(h.run()["status"], "BLOCKED")
                self.assertFalse(h.host.calls)

    def test_time_steps_tools(self):
        for args in [dict(seconds=0), dict(max_steps=0), dict(max_tools=0), dict(max_steps=1)]:
            with self.subTest(args=args):
                h = create_harness(**args)
                report = h.run()
                self.assertEqual(report["status"], "BLOCKED")
                self.assertEqual(len(h.trace), int(args.get("max_steps") == 1))
                self.assertFalse(report["recommendations"])

    def test_optional_and_required_fees_together_need_review(self):
        h = create_harness(contract="first")
        snapshot = h.host.snapshot
        lease = snapshot.leases["H03"].model_copy(update={
            "clauses": (("7", "托管服务费每月232元签约时支付且网费自愿。"),)})
        h.host.snapshot = replace(snapshot, leases={**snapshot.leases, "H03": lease})
        report = h.run()
        self.assertNotIn("H03", h.host.reviews)
        self.assertIn("H03", [row["listing_id"] for row in report["ranking"]["pending"]])

    def test_missing_or_unavailable_service_never_falls_back(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaises(ValueError):
                create_harness(live=True)
        with patch.object(ScriptedPlanner, "complete", side_effect=TimeoutError("do not expose")):
            h = create_harness()
            h.coordinator.client = ScriptedPlanner(None)
            report = h.run()
            self.assertEqual(report["status"], "BLOCKED")
            self.assertNotIn("do not expose", str(report))

    def test_query_requires_destination_and_budget(self):
        for query in ["中关村", "月总3000", "望京 月租3000"]:
            with self.assertRaises(ValueError):
                create_harness(query)
