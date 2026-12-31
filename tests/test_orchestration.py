"""针对计划、上下文和会话记忆的离线集成测试。"""

import unittest
from unittest.mock import patch

from rental.adapters.offline import OfflineClient
from rental.agents.model import Finish, ModelResponse
from rental.application import create_harness
from rental.orchestration.context import business_context
from rental.schemas import Result, Role
from rental.tools.listings import ScoutTools


class CommuteOnlyClient(OfflineClient):
    """第一批通勤查完后提前交付，模拟尚未取得费用结果。"""

    def generate(self, request):
        if (request.role == Role.ANALYST and request.observations
                and request.observations[0]["name"] == "lookup_commute"):
            result = Result(status="PARTIAL", summary="先交付通勤", evidence_refs=[],
                            output={"assessments": []}, request=None)
            return ModelResponse(content=Finish(action="finish", result=result).model_dump_json(),
                                 model="test", input_tokens=0, output_tokens=0)
        return super().generate(request)


class PlanningTests(unittest.TestCase):
    def test_preview_only_shows_the_coordinators_unexecuted_steps(self):
        h = create_harness()
        self.assertFalse(h.next_plan().jobs)
        self.assertFalse(h.report()["plan"]["pending"])
        self.assertFalse(h.host.calls or h.host.messages or h.host.usage.snapshot())
        h.step()
        self.assertEqual(h.next_plan().revision, 1)
        self.assertFalse(h.next_plan().jobs)
        h.step()
        preview = h.report()["plan"]
        preview["pending"].clear()
        self.assertEqual([j.action for j in h.next_plan().jobs], ["audit"])
        h.step()
        self.assertEqual(h.trace[-1]["plan_tool"], "continue_plan")
        h.step()
        self.assertEqual(h.trace[-1]["listing_ids"], ["H03"])
        self.assertEqual([j.action for j in h.next_plan().jobs], ["confirm_cost"])
        self.assertNotIn("H03", h.next_plan().jobs[0].ids)
        report = h.run()
        self.assertEqual(report["plan"]["remaining"], 0)
        self.assertEqual(report["plan"]["pending"], [])
        self.assertEqual(set(report["trace"][3]["depends_on"]),
                         {t["task_id"] for t in report["trace"][:3]})

    def test_new_constraints_invalidate_the_unexecuted_suffix(self):
        h = create_harness()
        h.step()
        h.step()
        self.assertIn("H03", h.next_plan().jobs[0].ids)
        h.tighten_commute(30)
        self.assertFalse(h.next_plan().jobs)
        h.step()
        self.assertEqual(h.trace[-1]["plan_tool"], "update_plan")
        self.assertNotIn("H03", h.trace[-1]["listing_ids"])

    def test_context_is_assembled_before_any_planning_tool(self):
        h = create_harness()
        report = h.run()
        log = report["usage_log"]
        for row in report["trace"]:
            events = [e["event"] for e in log if e.get("task_id") == row["coordinator_task_id"]]
            self.assertEqual(events, ["built", "read_plan", row["plan_tool"], "committed"])
        self.assertEqual((log[0]["module"], log[0]["role"]), ("context", "Coordinator"))


class ContextTests(unittest.TestCase):
    def test_planner_sees_only_projected_conditions_and_current_progress(self):
        h = create_harness()
        h.host.constraints = h.host.constraints.model_copy(update={"places": ["PRIVATE-PLACE"]})
        with patch.object(h.coordinator, "choose", wraps=h.coordinator.choose) as choose:
            h.step()
            self.assertNotIn("PRIVATE-PLACE", str(choose.call_args.args[1]))
            h.step()
            h.step()
            facts = choose.call_args.args[1]
        self.assertEqual(facts["constraints"], h.host.messages[-4].payload["constraints"])
        self.assertTrue(facts["progress"]["H03"]["commute_known"])
        self.assertEqual(facts["progress"]["H03"]["cost"], "PENDING")
        self.assertNotIn("H08", facts["progress"])
        self.assertNotIn("budget", h.host.messages[-2].payload["constraints"])

    def test_business_context_filters_references_and_copies_nested_values(self):
        host = create_harness().host
        host.scout(5)
        self.assertEqual(business_context(host.messages[0], {"listing_ids": ["H08"]}), {})
        host.analyze(["H03"])
        host.audit(["H03"])
        audit = host.messages[-2]
        source = dict(leases={"H03": {"lease_id": "one", "version": "v", "text": "private"},
                              "H04": {"lease_id": "two", "version": "v"}},
                      threads={"H03": ["thread"], "H04": ["other"]}, reject_partition=True,
                      scope_refs={}, rule_version="v", claim_listings={"unassigned": "H03"})
        view = business_context(audit, source)
        self.assertNotIn("H04", str(view))
        self.assertNotIn("private", str(view))
        self.assertFalse(view["claim_listings"])
        view["threads"]["H03"].clear()
        self.assertEqual(source["threads"]["H03"], ["thread"])
        host.analyze(["H03"], cost_only=True)
        msg = host.messages[-2]
        fare = host.fares["H03"]
        data = dict(fares={fare.record_id: fare.model_dump(), "unknown": fare.model_dump()},
                    days_per_month=22, fee_refs_by_listing={"H03": ["bad"], "H04": ["other"]},
                    entrances={"other": "H04"}, raw="private")
        view = business_context(msg, data)
        self.assertEqual(set(view["fares"]), {fare.record_id})
        self.assertEqual(view["fee_refs_by_listing"], {"H03": []})
        self.assertNotIn("entrances", view)
        self.assertNotIn("raw", view)
        self.assertNotIn("fare_fen", view["fares"][fare.record_id])

    def test_new_search_does_not_inherit_previous_result(self):
        h = create_harness()
        h.run()
        decisions = [m for m in h.host.messages if m.type == "TASK" and m.recipient == "Coordinator"]
        later = next(t for t in h.trace[1:] if t["action"] == "search")
        later_search = next(m for m in decisions if m.task_id == later["coordinator_task_id"])
        self.assertEqual(later_search.payload["evidence_refs"], [])


class SessionMemoryTests(unittest.TestCase):
    def test_commute_survives_partial_result_then_only_cost_is_called(self):
        h = create_harness(contract="late")
        h.host.client = CommuteOnlyClient()
        h.step()
        h.step()
        self.assertEqual(h.trace[-1]["status"], "PARTIAL")
        fare = h.host.fares["H03"]
        self.assertIsNone(h.host.rows["H03"].bill)
        self.assertIsNone(h.host.rows["H03"].cost_eval)
        self.assertFalse(h.report()["recommendations"])
        self.assertEqual([j.action for j in h.next_plan().jobs], ["audit"])
        report = h.run()
        self.assertEqual(report["status"], "COMPLETE")
        self.assertEqual(h.host.fares["H03"], fare)
        self.assertEqual(h.host.rows["H03"].bill["monthly_fen"], 346400)
        self.assertEqual(report["trace"][3]["tools"], ["calculate_cost"])
        self.assertEqual(sum(c.name == "lookup_commute" and c.args["listing_id"] == "H03"
                             for c in h.host.calls), 1)

    def test_no_cross_session_or_cross_listing_recall(self):
        h = create_harness().host
        other = create_harness().host
        h.scout(5)
        h.analyze(["H03"])
        ref = h.fares["H03"].record_id
        self.assertNotIn(ref, other.memory.evidence)
        with self.assertRaises(ValueError):
            h.memory.sources([ref], h.version, ["H05"])
        with self.assertRaises(ValueError):
            other.memory.sources([ref], other.version)
        other.evidence[ref] = h.evidence[ref]
        other.rows["H03"] = h.rows["H03"]
        with self.assertRaises(ValueError):
            other.memory.sources([ref], other.version)
        with self.assertRaises(ValueError):
            other.audit(["H03"])
        self.assertFalse(other.calls)

    def test_decision_checks_refs_per_home_even_when_both_are_in_scope(self):
        host = create_harness().host
        host.scout(5)
        host.analyze(["H03", "H05"])
        host.fares["H03"] = host.fares["H05"]
        with self.assertRaises(ValueError):
            host.memory.decision_inputs(["H03", "H05"], host.version)

    def test_stale_tool_return_cannot_become_memory(self):
        h = create_harness()
        original = ScoutTools.handle

        def change_version(tools, call):
            response = original(tools, call)
            h.host.version += 1
            return response

        with patch.object(ScoutTools, "handle", change_version):
            h.step()
        self.assertEqual(h.status, "BLOCKED")
        self.assertEqual(len(h.host.calls), 1)
        self.assertFalse(h.host.memory.evidence)
        self.assertFalse(h.host.memory.rows)

    def test_report_changes_do_not_affect_authoritative_records(self):
        h = create_harness()
        report = h.run()
        ref = h.host.rows["H03"].bill["cost_ref"]
        report["evidence_index"][ref]["items_fen"].clear()
        report["usage_log"][0]["counts"].clear()
        self.assertTrue(h.host.bills[ref]["items_fen"])
        self.assertTrue(h.host.usage.snapshot()[0]["counts"])
        self.assertEqual(h.host.rank(), report["ranking"])
