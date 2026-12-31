"""验证管家接收用户原话、按需解析、追问合并与跨进程恢复。"""

import json
import sqlite3
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from rental.application import create_workflow
from rental.orchestration.work_policy import offline_decision


VAGUE = "我准备去北京实习，想找一个住得舒服一点的地方，平时可能经常加班，帮我看看。"
FIRST = "我在中关村上班，通勤最多45分钟"
MORE = "月总预算3200元，签约最多1万元，找两套，2027-02-01入住，每月通勤22天"
FULL = FIRST + "，" + MORE
WORK = dict(destination="中关村", commute=45)
COST = dict(monthly=3200, upfront=10000, count=2, move_in="2027-02-01", days_per_month=22)


def call(name, **args):
    return {"calls": [dict(name=name, id=name, args=args)]}


@contextmanager
def forbid_parser():
    """覆盖工具本身及旧入口处已有的直接导入。"""
    error = AssertionError("本次不应调用 parse_query")
    with patch("rental.requirements.parse_query", side_effect=error), \
            patch("rental.application.parse_query", create=True, side_effect=error):
        yield


class Script:
    """只指定管家最初的几次动作，业务调查和审核仍由已有离线策略决定。"""

    def __init__(self, *actions):
        self.actions = iter(actions)
        self.inputs = []

    def complete(self, prompt, data, timeout):
        self.inputs.append(data)
        action = next(self.actions, offline_decision) if data["role"] == "Coordinator" else offline_decision
        return SimpleNamespace(content=json.dumps(action(data), ensure_ascii=False))


def users(messages):
    return [m for m in messages if m["role"] == "user"]


def update(fields):
    return lambda c: call("update_requirements", message_id=users(c["messages"])[-1]["id"], fields=fields)


def ask(_):
    return call("ask_user", question="请补充工作地、通勤要求和开支上限。")


class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.db = self.connection()

    def connection(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        return db

    def reopen(self, workflow, client=None):
        # 新连接只从上次提交的 SQLite 数据恢复，不依赖模型对象或 Python 变量。
        fresh = self.connection()
        self.db.backup(fresh)
        self.db = fresh
        return create_workflow(fresh, session_id=workflow.session_id, client=client)

    def test_manager_sees_original_text_before_any_tool(self):
        client = Script(ask)
        with forbid_parser():
            w = create_workflow(self.db, VAGUE, client=client)
            self.assertFalse(client.inputs)
            report = w.run()
        self.assertEqual(len(client.inputs), 1)
        first = client.inputs[0]
        self.assertEqual(first["role"], "Coordinator")
        self.assertEqual(first["event"]["role"], "user")
        self.assertEqual(first["goal"], VAGUE)
        self.assertEqual(first["constraints"], {})
        messages = users(first["messages"])
        self.assertEqual([m["content"] for m in messages], [VAGUE])
        self.assertTrue(messages[0]["id"])
        self.assertIn("parse_query", first["tools"])
        self.assertIn("update_requirements", first["tools"])
        self.assertEqual(report["status"], "WAITING")
        self.assertEqual(report["constraints"], {})
        self.assertFalse(report["business_calls"])

    def test_offline_vague_question_then_recovery(self):
        with forbid_parser():
            workflow = create_workflow(self.db, VAGUE)
        waiting = workflow.run()
        self.assertEqual(waiting["status"], "WAITING")
        self.assertEqual(waiting["goal"], VAGUE)
        self.assertEqual(waiting["constraints"], {})
        qid, = waiting["questions"]
        with forbid_parser():
            workflow = self.reopen(workflow)
            self.assertEqual(workflow.run()["questions"], waiting["questions"])
            workflow.answer(qid, FULL)
            workflow = self.reopen(workflow)
        report = workflow.run()
        self.assertEqual(report["status"], "COMPLETE")
        self.assertTrue(report["recommendations"])
        self.assertEqual(report["goal"], VAGUE)
        self.assertEqual([m["content"] for m in users(report["messages"])], [VAGUE, FULL])
        self.assertIn("早高峰", "".join(report["limitations"]))
        self.assertEqual(report["constraints"]["budget"]["monthly_fen"], 320000)
        self.assertEqual(report["constraints"]["work"]["destination"], "中关村")
        self.assertFalse(report["questions"])

    def test_direct_updates_merge_two_messages_without_parser(self):
        start = Script(update(WORK), ask)
        resumed = Script(update(COST))
        with forbid_parser():
            workflow = create_workflow(self.db, FIRST, client=start)
            waiting = workflow.run()
            self.assertEqual(waiting["constraints"]["work"]["destination"], "中关村")
            self.assertNotIn("budget", waiting["constraints"])
            qid, = waiting["questions"]
            workflow.answer(qid, MORE)
            report = self.reopen(workflow, resumed).run()
        self.assertEqual(resumed.inputs[0]["goal"], FIRST)
        self.assertEqual(resumed.inputs[0]["event"]["role"], "user")
        self.assertEqual([m["content"] for m in users(resumed.inputs[0]["messages"])], [FIRST, MORE])
        self.assertEqual(report["status"], "COMPLETE")
        self.assertTrue(report["recommendations"])
        self.assertEqual(report["constraints"]["work"]["commute_limit_min"], 45)
        self.assertEqual(report["constraints"]["work"]["days_per_month"], 22)
        self.assertEqual(report["constraints"]["budget"]["monthly_fen"], 320000)
        self.assertFalse(any("parse_query" in t["calls"] for t in report["trace"]))
        for c in resumed.inputs:
            if c["role"] != "Coordinator":
                self.assertNotIn("parse_query", c["tools"])
                self.assertNotIn("update_requirements", c["tools"])

    def test_manager_can_inspect_before_parsing_and_review_candidates(self):
        def parse(c):
            return call("parse_query", message_id=users(c["messages"])[0]["id"])

        def accept(c):
            observation = c["observations"][-1]
            self.assertEqual(observation["name"], "parse_query")
            self.assertEqual(c["constraints"], {})
            fields = observation["result"]["fields"]
            self.assertEqual(fields, {**WORK, **COST})
            return update(fields)(c)

        client = Script(lambda c: call("inspect_state"), parse, accept)
        with forbid_parser():
            w = create_workflow(self.db, FULL, client=client)
            self.assertEqual(w.step()["calls"], ["inspect_state"])
        self.assertEqual(w.step()["calls"], ["parse_query"])
        report = w.run()
        self.assertEqual(report["status"], "COMPLETE")
        self.assertTrue(report["recommendations"])
        self.assertEqual(report["constraints"]["home"]["move_in"], "2027-02-01")

    def test_invented_budget_is_rejected(self):
        client = Script(update({"monthly": 9900}), ask)
        with forbid_parser():
            report = create_workflow(self.db, FULL, client=client).run()
        self.assertIn("error", client.inputs[1]["observations"][-1]["result"])
        self.assertEqual(report["constraints"], {})
        self.assertEqual(report["status"], "WAITING")
        self.assertFalse(report["business_calls"])

    def test_unknown_message_cannot_supply_a_condition(self):
        client = Script(lambda c: call("update_requirements", message_id="not-a-user-message",
                                       fields={"monthly": 3200}), ask)
        with forbid_parser():
            report = create_workflow(self.db, FULL, client=client).run()
        self.assertIn("error", client.inputs[1]["observations"][-1]["result"])
        self.assertEqual(report["constraints"], {})
        self.assertFalse(report["business_calls"])

    def test_answer_conflict_cannot_silently_increase_budget(self):
        client = Script(update({"monthly": 3200}), ask, update({"monthly": 4800}), ask)
        with forbid_parser():
            w = create_workflow(self.db, "月总预算3200元", client=client)
            initial = w.run()
            qid, = initial["questions"]
            w.answer(qid, "月总预算4800元")
            report = w.run()
        self.assertEqual(report["status"], "WAITING")
        self.assertEqual(report["constraints"]["budget"]["monthly_fen"], 320000)
        self.assertFalse(report["business_calls"])

    def test_user_specified_no_limit_is_different_from_missing_fields(self):
        client = Script(update({"commute": "不限", "upfront": "不限"}), ask)
        with forbid_parser():
            r = create_workflow(self.db, "单程通勤不限，签约支出不限", client=client).run()
        self.assertIsNone(r["constraints"]["work"]["commute_limit_min"])
        self.assertIsNone(r["constraints"]["budget"]["upfront_fen"])
        self.assertNotIn("monthly_fen", r["constraints"]["budget"])
        self.assertNotIn("destination", r["constraints"]["work"])

    def test_empty_intake_can_build_a_plan_without_setting_budget(self):
        client = Script(lambda c: call("submit_plan", revision=0, steps=["咨询通勤目的地"]), ask)
        with forbid_parser():
            report = create_workflow(self.db, VAGUE, client=client).run()
        self.assertEqual(report["plan"]["steps"], ["咨询通勤目的地"])
        self.assertEqual(report["status"], "WAITING")
        self.assertEqual(report["constraints"], {})
        self.assertFalse(report["business_calls"])

    def test_ranking_requires_conditions_at_call_time(self):
        client = Script(lambda c: call("rank_candidates"), ask)
        with forbid_parser():
            report = create_workflow(self.db, VAGUE, client=client).run()
        failure = client.inputs[1]["observations"][-1]["result"]["error"]
        self.assertIn("MISSING_REQUIREMENTS", failure)
        self.assertIn("destination", failure)
        self.assertIn("monthly", failure)
        self.assertEqual(report["status"], "WAITING")
        self.assertFalse(report["recommendations"])

    def test_offline_single_fact_uses_no_parser_or_demo_values(self):
        with forbid_parser():
            w = create_workflow(self.db, "我在望京实习。")
            r = w.run()
        self.assertEqual(r["constraints"], {"work": {"destination": "望京"}})
        self.assertIsNone(r["target"])
        self.assertFalse(r["demo"])
        self.assertEqual(r["status"], "WAITING")
        self.assertEqual(r["trace"][0]["calls"], ["update_requirements"])
        self.assertEqual(r["sources"]["destination"], r["messages"][0]["id"])

    def test_user_answers_merge_then_grant_review_survives_reopen(self):
        w = create_workflow(self.db, VAGUE, focus="H03", withhold_cost=True)
        first = w.run()
        w.answer(next(iter(first["questions"])), "中关村，月总预算3200元")
        second = w.run()
        self.assertEqual(second["constraints"], {"work": {"destination": "中关村"},
                                                  "budget": {"monthly_fen": 320000}})
        self.assertEqual(second["requirements_revision"], 1)
        w.answer(next(iter(second["questions"])), "签约最多1万元，通勤45分钟，2027-02-01入住，每月通勤22天")
        waiting = w.run()
        self.assertEqual(waiting["requirements_revision"], 2)
        request, = waiting["permissions"]
        self.assertEqual(request["status"], "PENDING_USER")
        self.assertNotIn("monthly_fen", waiting["facts"]["H03"])
        self.assertFalse(waiting["questions"])
        with forbid_parser():
            w = self.reopen(w)
            w.decide_permission(request["request_id"], True, version=request["version"], scope_id=request["scope_id"])
            done = w.run()
        self.assertEqual(done["facts"]["H03"]["monthly_fen"], 346400)
        self.assertEqual(len(users(done["messages"])), 3)
        self.assertEqual(done["constraints"], waiting["constraints"])
        self.assertEqual(sum(c["name"] == "calculate_cost" for c in done["business_calls"]), 1)

    def test_current_question_is_not_evidence_for_amount(self):
        def fake(c):
            return call("update_requirements", message_id=c["messages"][-2]["id"], fields={"monthly": 3500})
        model = Script(lambda c: call("ask_user", question="月总预算3500元可以吗？"), fake, ask)
        with forbid_parser():
            w = create_workflow(self.db, VAGUE, client=model)
            r = w.run()
            w.answer(next(iter(r["questions"])), "还没想好")
            r = w.run()
        self.assertEqual(r["constraints"], {})
        self.assertEqual(model.inputs[-1]["observations"][-1]["result"]["error"], "USER_MESSAGE_REQUIRED")

    def test_only_move_in_needed_for_initial_search(self):
        def search(c):
            return call("delegate_task", role="Scout", ids=[], checks=["verify_listings"],
                        grants=["verify_listings"], goal="先核在租状态", done_when="核对入住日期")
        client = Script(update({"move_in": "2027-02-01"}), search, ask)
        with forbid_parser():
            r = create_workflow(self.db, "2027-02-01入住", client=client).run()
        self.assertEqual(r["constraints"], {"home": {"move_in": "2027-02-01"}})
        self.assertEqual(r["status"], "WAITING")
        self.assertTrue(r["facts"])
        self.assertFalse(r["recommendations"])
        self.assertTrue(all("messages" not in c for c in client.inputs if c["role"] != "Coordinator"))
