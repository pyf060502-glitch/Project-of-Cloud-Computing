"""只用本地替身检验四个角色共用的队列、暂停、恢复与独立预算。"""

import sqlite3
import unittest
from unittest.mock import Mock

from rental.orchestration.agent_loop import AgentLoop
from rental.schemas import Role


def call(key, name="read", **args):
    return {"id": key, "name": name, "args": args}


DONE = {"result": {"complete": True}}


class AgentLoopTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.context = Mock(side_effect=lambda t: {"prompt": t["role"], "v": t["step"]})
        self.decide = Mock(return_value=DONE)
        self.execute = Mock(return_value={"found": True})
        self.finish = Mock(return_value=None)

    def loop(self, session="one", db=None, **kwargs):
        return AgentLoop(db or self.db, session, context=self.context, decide=self.decide,
                         execute=self.execute, finish=self.finish, **kwargs)

    def test_four_roles_priority_dynamic_context_and_idle(self):
        loop = self.loop()
        self.assertIsNone(loop.step())
        for role in Role:
            self.assertTrue(loop.post(role, "task", "start", {"role": role.value},
                                      priority=10 if role == Role.AUDITOR else 0))
        self.decide.side_effect = [{"calls": [call("r1"), call("r2", "check")]}] + [DONE] * 4
        trace = loop.run()
        self.assertEqual([s["role"] for s in trace],
                         ["Auditor", "Auditor", "Coordinator", "Scout", "Analyst"])
        self.assertEqual(trace[0]["calls"], ["read", "check"])
        self.assertEqual(loop.pending(), [])
        self.assertEqual(loop.get_status()["steps"], 5)
        for pos, (args, _) in enumerate(self.decide.call_args_list):
            turn, context = args
            self.assertEqual(context["prompt"], turn["payload"]["role"])
            self.assertEqual(context["v"], 2 if pos == 1 else 1)
            self.assertEqual([c["id"] for c in turn["observations"]], ["r1", "r2"] if pos == 1 else [])
        self.assertEqual(loop.run(), [])
        self.assertEqual(self.decide.call_count, 5)
        with self.assertRaises(ValueError):
            loop.post("Host", "task", "start", {})

    def test_wait_dedup_restart_scope_and_new_event(self):
        loop = self.loop()
        other = self.loop("two")
        self.decide.side_effect = [{"wait": True}, DONE, DONE]
        for actor in (loop, other):
            self.assertTrue(actor.post("Analyst", "t", "start", {}))
        self.assertEqual(loop.run()[0]["status"], "WAITING")
        self.assertFalse(loop.post("Analyst", "t", "start", {"unexpected": True}))
        self.assertEqual(other.step()["status"], "DONE")
        self.assertEqual(loop.pending()[0]["status"], "WAITING")
        self.assertEqual(loop.run(), [])
        db2 = sqlite3.connect(":memory:")
        self.addCleanup(db2.close)
        self.db.backup(db2)
        restored = self.loop(db=db2)
        self.assertIsNone(restored.step())
        self.assertTrue(restored.post("Analyst", "t", "decision", {"grant": "g"}))
        self.assertEqual(restored.run()[0]["status"], "DONE")
        self.assertEqual(restored.pending(), [])
        self.assertEqual(restored.get_status()["counts"], {"DONE": 2})
        self.assertEqual(self.finish.call_args[0][0]["payload"], {"grant": "g"})

    def test_idempotent_batch_across_restart_and_changed_arguments(self):
        loop = self.loop()
        loop.post("Scout", "t", "e", {})
        first = call("c", x=1, y=False)
        repeated = call("c", y=False, x=1)
        self.decide.side_effect = [{"calls": [first, repeated]}, {"calls": [repeated]},
                                   {"calls": [call("next"), call("c", x=True, y=False)]}, DONE]
        self.assertEqual(loop.step()["calls"], ["read"])
        trace = self.loop().run()
        self.assertEqual(trace[0]["calls"], [])
        self.assertEqual(trace[1]["error"], "CALL_ID_CONFLICT")
        self.assertEqual(self.execute.call_count, 1)
        turn = self.finish.call_args[0][0]
        self.assertEqual(turn["observations"], [{"id": "c", "name": "read", "result": {"found": True}}])
        self.assertEqual(turn["feedback"]["error"], "CALL_ID_CONFLICT")

    def test_retry_bad_batch_control_yield_and_wait(self):
        loop = self.loop(control_tools={"ask", "yield"})
        loop.post("Analyst", "t", "start", {})
        self.decide.side_effect = [{"calls": [call("q", "ask"), call("r")]},
                                   {"calls": [call("r"), call("q", "ask")]},
                                   {"calls": [call("q", "yield")]}]
        self.execute.side_effect = [ValueError("NO_ACCESS"), {"_wait": True}, {"_done": True}]
        trace = loop.run()
        self.assertEqual(trace[0]["error"], "CONTROL_MUST_BE_LAST")
        self.assertEqual(trace[0]["calls"], [])
        self.assertEqual(trace[1]["status"], "WAITING")
        self.assertEqual(self.execute.call_count, 2)
        self.assertTrue(loop.post("Analyst", "t", "resume", {}))
        self.assertEqual(loop.step()["status"], "DONE")
        self.finish.assert_not_called()

    def test_feedback_and_delivery_validation(self):
        loop = self.loop()
        loop.post("Coordinator", "plan", "start", {})
        self.decide.side_effect = [ValueError("FORMAT"), {"calls": [call("r")]}, DONE, DONE, DONE]
        self.execute.side_effect = ValueError("PERMISSION_REQUIRED")
        self.finish.side_effect = [{"error": "MISSING_EVIDENCE"}, ValueError("REVIEW_PENDING"), None]
        trace = loop.run()
        self.assertEqual([s["error"] for s in trace],
                         ["FORMAT", None, "MISSING_EVIDENCE", "REVIEW_PENDING", None])
        self.assertEqual(self.finish.call_args[0][0]["observations"][0]["result"],
                         {"error": "PERMISSION_REQUIRED"})
        self.assertEqual(trace[-1]["status"], "DONE")

    def test_independent_budget_survives_restart_and_cannot_cancel_supervision(self):
        loop = self.loop(max_steps=3, audit_steps=1, audit_task_id="supervision")
        loop.post("Auditor", "contract", "read", {})
        loop.post("Coordinator", "t", "plan", {})
        loop.post("Auditor", "contract", "extra", {})
        loop.post("Auditor", "supervision", "review", {})
        self.assertFalse(loop.cancel("Auditor", "supervision"))
        loop.step()
        loop.step()
        restored = self.loop(max_steps=100)
        self.assertEqual(restored.get_status()["remaining_business"], 0)
        self.assertEqual(restored.step()["status"], "LIMIT")
        self.assertEqual(restored.step()["status"], "DONE")
        self.assertEqual(restored.get_status()["audit_used"], 1)
        self.assertEqual(restored.get_status()["remaining"], 0)
        self.assertEqual(self.decide.call_count, 3)

    def test_turn_limit_and_rejected_actions_are_bounded(self):
        loop = self.loop(max_turn_steps=3, max_batch=1)
        loop.post("Analyst", "t", "start", {})
        self.decide.side_effect = [{"calls": [call("r"), call("s")]},
                                   {"calls": [call("a")], "result": {}},
                                   {"calls": [call("q")]}]
        trace = loop.run()
        self.assertEqual([t["error"] for t in trace],
                         ["INVALID_BATCH", "EXPECTED_ONE_ACTION", "TURN_BUDGET"])
        self.assertEqual(loop.pending()[0]["status"], "LIMIT")
        self.assertEqual(self.execute.call_count, 1)
        self.assertEqual(loop.run(), [])

    def test_cancellation_in_batch_blocks_remaining_calls_and_late_posts(self):
        loop = self.loop()
        loop.post("Scout", "t", "start", {})
        loop.post("Scout", "t", "extra", {})
        self.decide.return_value = {"calls": [call("a"), call("b")]}

        def cancel(*args):
            self.assertTrue(loop.cancel("Scout", "t"))
            return {}

        self.execute.side_effect = cancel
        self.assertEqual(loop.step()["status"], "CANCELLED")
        self.assertFalse(loop.post("Scout", "t", "late", {}))
        self.assertEqual(loop.run(), [])
        self.assertEqual(self.execute.call_count, 1)

    def test_transaction_rollback_no_recursive_steps(self):
        loop = self.loop()
        self.db.execute("BEGIN")
        loop.post("Coordinator", "t", "start", {})
        loop.step()
        self.db.rollback()
        self.assertEqual(loop.get_status()["counts"], {})
        self.assertTrue(loop.post("Coordinator", "t", "start", {}))

        def reply(*args):
            loop.post("Scout", "s", "query", {})
            loop.step()

        self.finish.side_effect = reply
        with self.assertRaisesRegex(RuntimeError, "RECURSIVE_STEP"):
            loop.run()
        self.assertEqual(loop.get_status()["steps"], 0)
        self.assertEqual([row["role"] for row in loop.pending()], ["Coordinator"])
        self.finish.side_effect = None
        self.assertEqual(loop.step()["step"], 1)

    def test_refused_call_rolls_back_only_its_effects(self):
        loop = self.loop()
        loop.post("Analyst", "t", "start", {})
        self.decide.side_effect = [{"calls": [call("a"), call("b")]}, DONE]
        self.db.execute("CREATE TABLE effects(id TEXT)")

        def execute(turn, name, args, key):
            self.db.execute("INSERT INTO effects VALUES (?)", (key,))
            if key == "b":
                loop.post("Scout", "s", "unapproved", {})
                raise PermissionError("STALE_GRANT")
            return {"ok": True}

        self.execute.side_effect = execute
        loop.run()
        self.assertEqual(self.db.execute("SELECT * FROM effects").fetchall(), [("a",)])
        self.assertEqual(self.finish.call_args[0][0]["observations"][1]["result"], {"error": "STALE_GRANT"})
        self.assertEqual(loop.get_status()["counts"], {"DONE": 1})


if __name__ == "__main__":
    unittest.main()
