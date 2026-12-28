"""从调用方和实现方两端验证同一批 v1.0 样例。"""

import json
import unittest
from unittest.mock import Mock

from pydantic import ValidationError

from rental.adapters.demo import load_demo
from rental.agents import Role, run_checked
from rental.schemas import (
    PROTOCOL_DIR, Constraints, Message, Result, Task, ToolCall, ToolResponse,
)


def sample(name):
    path = PROTOCOL_DIR.parent / "06-联调样例" / name
    return json.loads(path.read_text(encoding="utf-8"))


class ContractTests(unittest.TestCase):
    def test_all_messages_round_trip_and_roles(self):
        tasks = {}
        seen = set()
        for raw in sample("h03.json")["messages"] + sample("booking.json"):
            msg = Message.model_validate_json(json.dumps(raw))
            self.assertEqual(msg.model_dump(mode="json"), raw)
            if msg.type == "TASK":
                tasks[msg.message_id] = msg
            elif msg.type == "RESULT":
                task = tasks[msg.reply_to]
                role = Role(msg.sender)
                seen.add(role)
                agent = Mock(role=role)
                agent.run.return_value = msg.check_reply(task)
                result = run_checked(agent, task, {}, {})
                self.assertEqual(result.model_dump(mode="json"), raw["payload"])
                agent.run.assert_called_once_with(Task.model_validate(task.payload), {}, {})
        self.assertEqual(seen, set(Role))

    def test_reject_wrong_role_payload_and_reply(self):
        rows = sample("h03.json")["messages"]
        task = Message.model_validate(rows[0])
        reply = Message.model_validate(rows[1])
        agent = Mock(role=Role.SCOUT)
        with self.assertRaises(ValueError):
            run_checked(agent, task, {}, {})
        agent.run.assert_not_called()
        agent.role = Role(task.recipient)
        agent.run.return_value = Result.model_validate(dict(reply.payload, output={"wrong": 1}))
        with self.assertRaises(ValueError):
            run_checked(agent, task, {}, {})
        for change in (dict(session_id="foreign"), dict(task_id="T99"),
                       dict(constraint_version=99), dict(reply_to="M99"), dict(seq=1)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                Message.model_validate({**rows[1], **change}).check_reply(task)

    def test_constraints(self):
        raw = {"budget": {"monthly_fen": 0, "upfront_fen": None}, "home": {}}
        self.assertEqual(Constraints.model_validate(raw).model_dump(exclude_unset=True), raw)
        for bad in ({"monthly_cost": 3200}, {"monthly_fen": -1},
                    {"monthly_fen": "320000"}, {"upfront_fen": 3.5}):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                Constraints(budget=bad)
        visit = load_demo()[2]["visit"]
        Constraints(visit=visit)
        with self.assertRaises(ValidationError):
            Constraints(visit=dict(visit, return_by=visit["start"]))

    def test_tool_permissions(self):
        for case in sample("tool-inputs.json"):
            for role in Role:
                with self.subTest(name=case["name"], role=role):
                    self.assertEqual(case["name"] in ToolCall.allowed_names(role),
                                     role.value in case["allowed_roles"])
                    data = dict(call_id="K1", session_id="session", task_id="T1",
                                constraint_version=1, role=role.value,
                                name=case["name"], args=case["args"])
                    if role.value in case["allowed_roles"]:
                        ToolCall.model_validate(data)
                    else:
                        with self.assertRaises(ValidationError):
                            ToolCall.model_validate(data)

    def test_tool_binding(self):
        case = sample("h03.json")
        raw, response = case["tool_example"]
        call = ToolCall.model_validate(raw)
        task = next(row for row in case["messages"]
                    if row["type"] == "TASK" and row["task_id"] == call.task_id)
        call.check_task(Message.model_validate(task))
        handler = Mock(side_effect=lambda c: ToolResponse(**dict(response, call_id=c.call_id)))
        agent = Mock(role=Role.ANALYST)
        def run(payload, context, tools):
            self.assertEqual(set(tools), {"calculate_cost"})
            with self.assertRaises(ValidationError):
                tools["calculate_cost"]({"role": "Scout"})
            handler.assert_not_called()
            tools["calculate_cost"](call.args)
            reply = next(row for row in case["messages"] if row["reply_to"] == task["message_id"])
            return Result.model_validate(reply["payload"])

        agent.run.side_effect = run
        run_checked(agent, Message.model_validate(task), {},
                    {"calculate_cost": handler, "book": Mock(), "search_listings": Mock()})
        handler.assert_called_once()
        ToolResponse.model_validate(response).check_call(call)
        with self.assertRaises(ValueError):
            call.check_task(Message.model_validate(dict(task, session_id="other")))
        with self.assertRaises(ValueError):
            ToolResponse.model_validate(dict(response, call_id="K99")).check_call(call)
