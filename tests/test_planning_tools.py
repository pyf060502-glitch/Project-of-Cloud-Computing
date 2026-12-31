"""用脚本模拟模型自主编排。测试数据只含模型真实收到的事实与自拟目标。"""

import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from rental.agents.coordinator import Coordinator
from rental.agents.model import ModelResponse
from rental.application import create_harness


def step(action, role, *ids, goal="核对这批候选"):
    return dict(action=action, role=role, ids=list(ids), goal=goal)


def write(revision, *steps):
    return dict(tool="submit_plan" if revision == 0 else "update_plan", revision=revision, steps=list(steps))


SEARCH = step("search", "Scout", goal="先找一批可立即调查的候选")


class Planner:
    def __init__(self, *commands):
        self.commands = iter(commands)
        self.requests = []

    def complete(self, system, data, timeout):
        self.requests.append(deepcopy(data))
        value = next(self.commands)
        if callable(value):
            value = value(data)
        return ModelResponse(content=json.dumps(value, ensure_ascii=False), model="test",
                             input_tokens=11, output_tokens=7)


class PlanningToolTests(unittest.TestCase):
    def test_model_changes_the_pending_step_and_controls_scope_and_goal(self):
        h = create_harness()
        planner = Planner(
            write(0, SEARCH),
            write(1, step("estimate", "Analyst", "H03", goal="仅评估这套房的通勤和暂算月总"),
                  step("audit", "Auditor", "H01")),
            write(2, step("audit", "Auditor", "H03", goal="优先核实管理费")),
            write(3, step("revise", "Analyst", "H03", goal="使用上次票价复核费用")),
        )
        h.coordinator.client = planner
        for _ in range(4):
            h.step()
        self.assertEqual(len(planner.requests), 4)
        for request in planner.requests:
            self.assertNotIn("options", request)
            self.assertNotIn("assignments", request)
            self.assertNotIn("jobs", request["facts"])
        third = planner.requests[2]
        self.assertEqual(third["plan"]["pending"][0]["ids"], ["H01"])
        self.assertEqual(third["facts"]["last_result"]["action"], "estimate")
        self.assertEqual(third["facts"]["progress"]["H03"]["provisional_monthly_fen"], 311200)
        self.assertEqual(h.host.messages[6].payload["goal"], "仅评估这套房的通勤和暂算月总")
        self.assertEqual(h.host.messages[10].payload["goal"], "优先核实管理费")
        self.assertEqual([t["listing_ids"] for t in h.trace], [[], ["H03"], ["H03"], ["H03"]])
        self.assertNotIn("H01", h.host.reviews)
        self.assertEqual(h.trace[-1]["tools"], ["calculate_cost"])
        self.assertEqual(h.host.rows["H03"].bill["monthly_fen"], 346400)
        self.assertNotIn("优先核实管理费", str(h.report()))

    def test_repair_scope_with_feedback_no_invalid_dispatch(self):
        h = create_harness()
        planner = Planner(write(0, SEARCH), write(1, step("audit", "Auditor", "H08")),
                          write(1, step("audit", "Auditor", "H01")))
        h.coordinator.client = planner
        h.step()
        h.step()
        self.assertEqual(planner.requests[-1]["validation_error"], "LISTING_SCOPE")
        self.assertEqual([t["plan_revision"] for t in h.trace], [1, 2])
        self.assertEqual(h.trace[-1]["listing_ids"], ["H01"])
        self.assertEqual(h.report()["metrics"]["input_tokens"], 33)
        rejected = [r for r in h.host.usage.snapshot() if r["event"] == "rejected"]
        self.assertEqual([r["status"] for r in rejected], ["LISTING_SCOPE"])
        self.assertFalse(any(c.args.get("listing_id") == "H08" for c in h.host.calls))

    def test_invalid_whole_plan_cannot_execute_even_a_valid_first_step(self):
        cases = [
            write(0, SEARCH, step("audit", "Auditor", "H01")),
            write(0, SEARCH, SEARCH),
            write(0, dict(SEARCH, role="Auditor")),
            write(0, dict(SEARCH, extra_grant=True)),
            write(0, dict(SEARCH, goal=" ")),
            write(0, dict(SEARCH, ids=["H03"])),
            dict(write(0, SEARCH), revision=True),
            dict(tool="continue_plan", revision=0),
            dict(tool="update_plan", revision=0, steps=[SEARCH]),
            dict(tool="grant_permission", revision=0),
            write(3, SEARCH),
        ]
        for invalid in cases:
            with self.subTest(invalid=invalid):
                h = create_harness()
                h.coordinator.client = Planner(invalid, invalid)
                report = h.run()
                self.assertEqual(report["status"], "BLOCKED")
                self.assertFalse(h.host.calls)
                self.assertEqual(h.next_plan().revision, 0)
                self.assertEqual(sum(r["event"] == "rejected" for r in report["usage_log"]), 2)

    def test_cannot_skip_audit_or_increase_remaining_budget(self):
        for bad, expected in [
            (write(1, step("price", "Analyst", "H03")), "REVIEW_REQUIRED"),
            (write(1, step("audit", "Auditor", "H03"), step("price", "Analyst", "H03")), "STEP_BUDGET"),
        ]:
            h = create_harness(max_steps=2)
            h.coordinator.client = Planner(write(0, SEARCH), bad, bad)
            h.step()
            count = len(h.host.calls)
            h.step()
            self.assertEqual(h.status, "BLOCKED")
            self.assertEqual(len(h.host.calls), count)
            self.assertIn(expected, str(h.host.usage.snapshot()))

    def test_continuation_rechecks_actual_contract_and_can_be_replaced(self):
        h = create_harness()
        planner = Planner(write(0, SEARCH),
                          write(1, step("estimate", "Analyst", "H03"), step("audit", "Auditor", "H03"),
                                step("confirm_cost", "Analyst", "H03")),
                          dict(tool="continue_plan", revision=2),
                          dict(tool="continue_plan", revision=3),
                          write(3, step("revise", "Analyst", "H03")))
        h.coordinator.client = planner
        for _ in range(4):
            h.step()
        self.assertEqual(planner.requests[-1]["validation_error"], "FEE_DEPENDENCY")
        self.assertEqual(planner.requests[-1]["plan"]["pending"][0]["action"], "confirm_cost")
        self.assertEqual([t["action"] for t in h.trace], ["search", "estimate", "audit", "revise"])

    def test_model_cannot_change_revision_or_session_in_flight(self):
        for mutation in ("session", "memory", "version", "budget"):
            with self.subTest(mutation=mutation):
                h = create_harness()

                def change(_):
                    if mutation == "session":
                        h.host.session_id = "different"
                    elif mutation == "memory":
                        h.host.memory.revision += 1
                    elif mutation == "version":
                        h.host.version += 1
                    else:
                        h.host.max_tools = 0
                    return write(0, SEARCH)

                h.coordinator.client = Planner(change, change)
                self.assertEqual(h.run()["status"], "BLOCKED")
                self.assertFalse(h.host.calls)
                self.assertEqual(h.next_plan().revision, 0)

    def test_changed_assignment_is_not_committed(self):
        h = create_harness()
        original = Coordinator.run

        def altered(*args):
            result = original(*args)
            result.output["assignments"][0]["input"]["limit"] = 1
            return result

        with patch.object(Coordinator, "run", altered):
            report = h.run()
        self.assertEqual(report["status"], "BLOCKED")
        self.assertFalse(h.host.calls)
        self.assertEqual(h.next_plan().revision, 0)
