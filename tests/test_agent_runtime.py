"""用 v1.0 样例验证公开入口，模型仅能看到当前任务和已返回的工具结果。"""

import json
import unittest
from datetime import datetime, timedelta

from mock_model_client import MockModelClient
from rental.agents import run_checked
from rental.agents.model import ModelUnavailable
from rental.agents.runtime import BusinessAgent
from rental.schemas import Message, PROTOCOL_DIR, Role, ToolResponse


def batch(*calls):
    return json.dumps(dict(action="tools", calls=list(calls)))


def finish(result):
    return json.dumps(dict(action="finish", result=result))


GET = dict(name="get_listing", args={"listing_id": "H03"})
SEARCH = dict(name="search_listings", args=dict(area_ids=["Z1"], source_ids=["DEMO"],
                                               filters={}, limit=1))


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        path = PROTOCOL_DIR.parent / "06-联调样例" / "h03.json"
        self.rows = json.loads(path.read_text(encoding="utf8"))["messages"]
        self.now = datetime.fromisoformat("2027-01-08T18:01:00+08:00")
        self.calls, self.events = [], []

    def execute(self, index, *steps):
        task = Message.model_validate(self.rows[index])
        self.client = MockModelClient(*steps)
        agent = BusinessAgent(Role(task.recipient), self.client, clock=lambda: self.now,
                              record=self.events.append)

        def handle(call):
            self.calls.append(call)
            return ToolResponse(call_id=call.call_id, status="OK", error=None,
                                data={"items": [{"listing_id": "H03", "phone": "secret"}]},
                                evidence_refs=self.rows[index + 1]["payload"]["evidence_refs"])

        return run_checked(agent, task, {"contact": "secret", "nested": [{"Authorization": "secret",
                                                                         "手机号": "secret"}]},
                           {k: handle for k in ("search_listings", "get_listing", "read_booking")})

    def test_three_roles(self):
        for index in (2, 7, 12):
            with self.subTest(index=index):
                result = self.rows[index + 1]["payload"]
                first = SEARCH if index == 2 else GET
                actual = self.execute(index, batch(first), finish(result))
                self.assertEqual(actual.model_dump(), result)
                start, end = self.client.requests
                self.assertNotIn("read_booking", start.tools)
                self.assertNotIn("secret", end.model_dump_json())
                self.assertNotIn("session_id", end.task)
                self.assertEqual(end.observations[0]["evidence_refs"], result["evidence_refs"])
                self.assertEqual(end.calls_left, start.calls_left - 1)
                self.assertEqual(end.task["budget_left"]["tool_calls"], end.calls_left)
                self.assertEqual(start.task["budget_left"]["tool_calls"], start.calls_left)
                self.assertEqual(self.rows[index]["payload"]["budget_left"]["tool_calls"], start.calls_left)
                self.assertEqual(self.events[-1]["input_tokens"], 10)
                self.assertEqual(self.calls[-1].task_id, self.rows[index]["task_id"])

    def test_repair_preserves_history_and_does_not_repeat_tools(self):
        def follow(request):
            key = request.observations[0]["data"]["items"][0]["listing_id"]
            return batch(dict(name="get_listing", args=dict(listing_id=key)))

        result = self.execute(2, batch(SEARCH), follow, "oops", finish(self.rows[3]["payload"]))
        self.assertEqual(result.status, "COMPLETE")
        last = self.client.requests[-1]
        self.assertTrue(last.repair_hint)
        self.assertEqual(last.tools, {})
        self.assertEqual(len(last.observations), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.events[-1]["retries"], 1)

    def test_format_repair_is_shared_across_rounds(self):
        bad = dict(name="get_listing", args={"listing_id": "H03", "sql": "secret"})
        result = self.execute(7, batch(GET, bad), batch(GET), finish(self.rows[3]["payload"]))
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(len(self.calls), 1)
        self.assertNotIn("secret", str(self.events))

    def test_entire_batch_checked_before_execution(self):
        for other in (dict(name="read_booking", args={}),
                      dict(name="get_listing", args={"listing_id": "H04"}), GET):
            self.assertEqual(self.execute(7, batch(GET, other)).status, "BLOCKED")
        self.rows[7]["payload"]["budget_left"]["tool_calls"] = 1
        self.assertEqual(self.execute(7, batch(GET, GET)).status, "BLOCKED")
        self.assertEqual(self.calls, [])

    def test_round_limit(self):
        self.assertEqual(self.execute(2, batch(SEARCH), batch(GET), batch(GET)).status, "BLOCKED")
        self.assertEqual(len(self.calls), 2)

    def test_invented_nested_evidence(self):
        answer = self.rows[8]["payload"]
        answer["output"]["assessments"][0]["cost_ref"] = "invented"
        self.assertEqual(self.execute(7, batch(GET), finish(answer)).status, "BLOCKED")

    def test_client_failures_do_not_leak(self):
        for error in (TimeoutError("secret"), ModelUnavailable("secret")):
            result = self.execute(7, error)
            self.assertEqual(result.status, "BLOCKED")
            self.assertNotIn("secret", str(result) + str(self.events))

    def test_expired_deadline_before_and_after_model(self):
        def late(request):
            self.now += timedelta(minutes=10)
            return batch(GET)

        self.assertEqual(self.execute(7, late).status, "BLOCKED")
        self.assertEqual(self.execute(7).status, "BLOCKED")
        self.assertEqual(self.client.requests, [])
        self.assertEqual(self.calls, [])

    def test_coordinator_has_separate_execution_policy(self):
        with self.assertRaises(ValueError):
            BusinessAgent(Role.COORDINATOR, MockModelClient())

    def test_search_outside_area_and_unseen_listing(self):
        other = dict(SEARCH, args=dict(SEARCH["args"], area_ids=["Z2"]))
        for call in (other, GET):
            self.assertEqual(self.execute(2, batch(call)).status, "BLOCKED")
        self.assertEqual(self.calls, [])

    def test_bad_tool_response_is_blocked(self):
        agent = BusinessAgent(Role.ANALYST, MockModelClient(batch(GET)), clock=lambda: self.now)
        task = Message.model_validate(self.rows[7])
        result = run_checked(agent, task, {}, {"get_listing": lambda call: None})
        self.assertEqual(result.status, "BLOCKED")

    def test_batch_and_remaining_budget(self):
        self.rows[7]["payload"]["budget_left"]["tool_calls"] = 2
        second = dict(name="get_listing", args=dict(listing_id="H03", fields=["rent_fen"]))
        result = self.execute(7, batch(GET, second), finish(self.rows[8]["payload"]))
        self.assertEqual(result.status, "COMPLETE")
        last = self.client.requests[-1]
        self.assertEqual((last.calls_left, last.rounds_left, last.tools), (0, 1, {}))
        self.assertEqual(len(last.observations), 2)
