"""验证四角色协作、主动纠偏、用户审批和恢复后的实际工具调用。"""

import json
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from rental.application import create_harness, create_workflow
from rental.agents.model import ModelResponse
from rental.orchestration.work_policy import offline_decision


def tool(name, **args):
    return dict(calls=[dict(name=name, args=args, id=name)])


def count(report, name):
    return sum(call["name"] == name for call in report["business_calls"])


class Model:
    def __init__(self, strategy):
        self.strategy = strategy
        self.inputs = []

    def complete(self, prompt, data, timeout):
        self.inputs.append((prompt, data))
        result = self.strategy(data)
        return SimpleNamespace(content=json.dumps(result, ensure_ascii=False))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.now = datetime.now(timezone.utc)

    def create(self, **kwargs):
        return create_workflow(self.db, clock=lambda: self.now, **kwargs)

    def pending(self):
        w = self.create(focus="H03", withhold_cost=True)
        r = w.run()
        self.assertEqual(r["status"], "WAITING")
        self.assertEqual(count(r, "lookup_commute"), 1)
        self.assertEqual(count(r, "calculate_cost"), 0)
        self.assertEqual(r["facts"]["H03"]["commute_min"], 40)
        self.assertEqual(r["permissions"][0]["status"], "PENDING_USER")
        self.assertEqual(w.run()["budget"], r["budget"])
        return w, r["permissions"][0]

    def decide(self, w, req, yes):
        return w.decide_permission(req["request_id"], yes, version=req["version"], scope_id=req["scope_id"])

    def test_full_run_uses_four_roles_and_optional_plan(self):
        r = self.create().run()
        self.assertEqual(r["status"], "COMPLETE")
        self.assertEqual([x["listing_id"] for x in r["recommendations"]], ["H07", "H05"])
        self.assertEqual({t["role"] for t in r["trace"]}, {"Auditor", "Scout", "Analyst", "Coordinator"})
        self.assertEqual(r["plan"]["revision"], 2)
        self.assertEqual(r["reviews"][-1]["verdict"], "PASS")
        self.assertFalse(r["permissions"] or r["pending_reviews"])
        self.assertEqual(r["model_calls"], 0)
        simple = self.create(focus="H07").run()
        self.assertEqual(simple["plan"]["revision"], 0)
        self.assertEqual(simple["status"], "COMPLETE")
        self.assertFalse(any("plan" in name for t in simple["trace"] for name in t["calls"]))

    def test_h03_reopen_and_duplicate_consent(self):
        w, req = self.pending()
        db2 = sqlite3.connect(":memory:")
        self.addCleanup(db2.close)
        self.db.backup(db2)
        w = create_workflow(db2, session_id=w.session_id, clock=lambda: self.now)
        with self.assertRaises(PermissionError):
            w.decide_permission(req["request_id"], True, version=1, scope_id="old")
        for _ in range(2):
            self.decide(w, req, True)
        r = w.run()
        self.assertEqual(count(r, "calculate_cost"), 1)
        self.assertEqual(count(r, "lookup_commute"), 1)
        self.assertEqual(r["facts"]["H03"]["monthly_fen"], 346400)
        self.assertEqual(r["facts"]["H03"]["upfront_fen"], 615200)
        self.assertFalse(r["recommendations"])
        self.assertEqual(self.decide(w, req, True)["status"], "APPROVED")
        self.assertEqual(w.run(), r)

    def test_denial_timeout_and_revocation_keep_fare(self):
        for path in ("deny", "expire", "revoke"):
            with self.subTest(path=path):
                w, req = self.pending()
                if path == "deny":
                    self.decide(w, req, False)
                elif path == "expire":
                    self.now += timedelta(minutes=6)
                    with self.assertRaises(PermissionError):
                        self.decide(w, req, True)
                else:
                    grant = self.decide(w, req, True)
                    w.revoke(grant["grant_id"])
                r = w.run()
                self.assertEqual(r["status"], "PARTIAL")
                self.assertEqual(count(r, "calculate_cost"), 0)
                self.assertEqual(r["facts"]["H03"]["commute_min"], 40)
                self.assertNotIn("monthly_fen", r["facts"]["H03"])
                self.assertFalse(r["permissions"])

    def test_unsolicited_review_and_corrected_exclusion(self):
        proposed = []

        def strategy(c):
            if c["role"] == "Coordinator" and c["facts"] and not proposed:
                proposed.append(True)
                return tool("exclude", listing_id="H01", distance_km=16, reason="距离太远")
            return offline_decision(c)

        model = Model(strategy)
        w = self.create(focus="H01", client=model)
        r = w.run()
        self.assertEqual(r["routes"]["H01"]["commute_min"], 35)
        decisions = [d for d in r["reviews"] if d["kind"] == "exclusion"]
        self.assertEqual([d["verdict"] for d in decisions], ["REVIEW", "PASS"])
        self.assertEqual([d["version"] for d in decisions], [1, 2])
        self.assertIn("45", decisions[0]["reason"])
        self.assertEqual(r["excluded"], [])
        self.assertFalse(r["questions"] or r["permissions"] or r["pending_reviews"])
        self.assertEqual(len(model.inputs), r["model_calls"])
        self.assertTrue(any("平级" in p and c["independent"] for p, c in model.inputs))
        # 纠正了通勤误判也不能跳过签约费用上限。
        self.assertFalse(r["recommendations"])
        self.assertEqual(r["facts"]["H01"]["upfront_fen"], 1140000)

    def test_supervision_cannot_be_cancelled_or_bypassed(self):
        def strategy(c):
            if c["role"] == "Coordinator" and not c["facts"]:
                if c["step"] == 1:
                    return tool("cancel_task", task_id="independent")
                if c["step"] == 2:
                    return {"result": {"status": "COMPLETE"}}
                return tool("propose", kind="no_match", ids=[], reason="尚未搜索")
            return offline_decision(c)
        model = Model(strategy)
        w = self.create(client=model, max_steps=8)
        r = w.run()
        self.assertEqual(r["status"], "BLOCKED")
        self.assertEqual(model.inputs[1][1]["observations"][0]["result"]["error"], "NOT_CANCELLABLE")
        self.assertEqual(model.inputs[2][1]["feedback"]["error"], "PROPOSE_FOR_REVIEW")
        self.assertFalse(r["recommendations"] or r["business_calls"])
        self.assertTrue(w.pm.allowed("independent", "review_permission"))

    def test_missing_reviewer_response_cannot_be_success(self):
        def strategy(c):
            if any(d["kind"] == "recommendation" for d in c.get("reviews", [])):
                return {"wait": True}
            return offline_decision(c)
        w = self.create(client=Model(strategy), focus="H07")
        r = w.run()
        self.assertNotEqual(r["status"], "COMPLETE")
        self.assertFalse(r["recommendations"])
        self.assertEqual(r["pending_reviews"][0]["kind"], "recommendation")
        self.assertEqual(w.run()["budget"], r["budget"])

    def test_question_wakes_only_once_and_cannot_approve(self):
        def strategy(c):
            if c["role"] == "Coordinator" and c["event"]["event"] == "goal":
                return tool("ask_user", question="是否继续查看？")
            return offline_decision(c)
        w = self.create(client=Model(strategy), focus="H07")
        r = w.run()
        self.assertEqual(r["status"], "WAITING")
        qid = next(iter(r["questions"]))
        w.answer(qid, "继续")
        with self.assertRaises(ValueError):
            w.answer(qid, "重复")
        self.assertEqual(w.run()["status"], "COMPLETE")

    def test_old_find_model_can_delegate_without_planning(self):
        h = create_harness()
        def complete(prompt, data, timeout):
            action = dict(tool="delegate_task", steps=[dict(action="search", role="Scout", ids=[], goal="查一批房")])
            return ModelResponse(content=json.dumps(action), model="test", input_tokens=1, output_tokens=1)
        h.coordinator.client = SimpleNamespace(complete=complete)
        h.step()
        self.assertEqual(h.next_plan().revision, 0)
        self.assertEqual(h.trace[0]["plan_tool"], "delegate_task")
        self.assertFalse(any(i["event"] == "read_plan" for i in h.host.usage.snapshot()))

    def test_review_can_narrow_and_deny_without_user_prompt(self):
        for verdict in ("APPROVE", "DENY"):
            def strategy(c):
                if c["independent"] and "permission" in c:
                    req = c["permission"]
                    return tool("review_permission", request_id=req["request_id"], verdict=verdict,
                                reason="只需一套的核费", objects=["H03"], uses=1)
                return offline_decision(c)

            w = self.create(client=Model(strategy), withhold_cost=True)
            r = w.run()
            self.assertEqual(count(r, "calculate_cost"), 0)
            if verdict == "DENY":
                self.assertFalse(r["permissions"] or r["questions"])
                self.assertEqual(r["status"], "PARTIAL")
                continue
            req = r["permissions"][0]
            self.assertGreater(len(req["original"]["objects"]), 1)
            self.assertEqual(req["objects"], ["H03"])
            self.decide(w, req, True)
            r = w.run()
            self.assertEqual([x["listing_id"] for x in r["business_calls"] if x["name"] == "calculate_cost"],
                             ["H03"])
            self.assertEqual(r["status"], "PARTIAL")
            self.assertFalse(r["recommendations"])

    def test_external_approval_does_not_send_or_relax(self):
        for kind in ("external", "visit", "relax"):
            def strategy(c):
                if c["role"] == "Coordinator" and c["event"]["event"] == "goal":
                    return tool("propose", kind=kind, ids=[], reason="草案")
                if c["role"] == "Coordinator":
                    return {"result": {"status": "PARTIAL"}}
                return offline_decision(c)
            w = self.create(client=Model(strategy))
            r = w.run()
            self.assertEqual(r["reviews"][0]["verdict"], "PASS")
            self.assertEqual(r["proposals"][0]["kind"], kind)
            self.assertFalse(r["proposals"][0]["executed"])
            self.assertFalse(r["business_calls"] or r["recommendations"])

    def test_unprivileged_access_rejected_then_alternative(self):
        def strategy(c):
            if c["role"] == "Analyst" and c["step"] == 1:
                return tool("get_listing", listing_id="H05")
            if c["role"] == "Analyst" and c["step"] == 2:
                return tool("lookup_commute", ids=["H03"])
            return offline_decision(c)
        model = Model(strategy)
        r = self.create(client=model, focus="H03").run()
        context = [c for _, c in model.inputs if c["role"] == "Analyst"][1]
        self.assertEqual(context["observations"][0]["result"]["error"], "LISTING_SCOPE")
        self.assertNotIn("get_listing", context["tools"])
        self.assertNotIn("H05", str(context))
        self.assertEqual(count(r, "lookup_commute"), 1)
        self.assertEqual(set(r["facts"]), {"H03"})

    def test_independent_review_cannot_self_approve(self):
        requested = []

        def strategy(c):
            if any(d["kind"] == "recommendation" for d in c.get("reviews", [])) and not requested:
                requested.append(True)
                return tool("request_permission", capability="get_listing", objects=["H07"],
                            reason="需复核挂牌原文")
            return offline_decision(c)

        w = self.create(client=Model(strategy), focus="H07")
        r = w.run()
        req = r["permissions"][0]
        self.assertTrue(req["manual_review"])
        self.assertEqual(req["role"], "Auditor")
        self.assertEqual(req["status"], "PENDING_USER")
        with self.assertRaises(PermissionError):
            w.pm.review(req["request_id"], "independent", "APPROVE", "自己确认")
        self.decide(w, req, True)
        resumed = w.run()
        self.assertEqual(resumed["status"], "COMPLETE")
        self.assertFalse(resumed["pending_reviews"])

    def test_session_deadline_cannot_restart(self):
        w, req = self.pending()
        self.now += timedelta(hours=2)
        self.assertEqual(w.run()["status"], "EXPIRED")
        with self.assertRaises(PermissionError):
            self.decide(w, req, True)
        r = self.create(session_id=w.session_id).run()
        self.assertEqual(r["status"], "EXPIRED")
        self.assertEqual(count(r, "calculate_cost"), 0)

    def test_host_fee_observation_reopened_only_with_new_bill(self):
        def strategy(c):
            for item in c.get("reviews", []):
                if item["kind"] == "fee_changed" and item["version"] == 1 and item["verdict"] == "PENDING":
                    return tool("submit_review", decision_id=item["decision_id"], version=1,
                                verdict="REVIEW", reason="补查月总", evidence_refs=item["evidence_refs"][:1])
            return offline_decision(c)
        r = self.create(client=Model(strategy), focus="H03").run()
        fees = [d for d in r["reviews"] if d["kind"] == "fee_changed"]
        self.assertEqual([d["verdict"] for d in fees], ["REVIEW", "PASS"])
        self.assertEqual(fees[1]["actor"], "Host")
        self.assertIn(r["facts"]["H03"]["cost_ref"], fees[1]["evidence_refs"])
        self.assertFalse(r["pending_reviews"])
        self.assertEqual(count(r, "calculate_cost"), 1)

    def test_even_partial_close_delivers_buffered_plan(self):
        def strategy(c):
            if c["role"] == "Coordinator":
                if c["step"] == 1:
                    return tool("submit_plan", steps=["需要新资料"], revision=0)
                return {"result": {"status": "PARTIAL"}}
            return offline_decision(c)
        model = Model(strategy)
        r = self.create(client=model).run()
        self.assertEqual(r["status"], "PARTIAL")
        self.assertFalse(r["inbox"])
        self.assertTrue(any(d["kind"] == "plan_changed" for _, c in model.inputs for d in c.get("reviews", [])))

    def test_single_use_result_visible_without_regranting_tool(self):
        model = Model(offline_decision)
        w = self.create(client=model, focus="H03", withhold_cost=True)
        self.decide(w, w.run()["permissions"][0], True)
        r = w.run()
        last = [c for _, c in model.inputs if c["role"] == "Analyst"][-1]
        self.assertNotIn("calculate_cost", last["tools"])
        self.assertEqual(last["observations"][-1]["result"]["rows"]["H03"]["monthly_fen"], 346400)
        self.assertEqual(count(r, "calculate_cost"), 1)
