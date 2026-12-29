"""离线客户端经受控入口调用真实业务工具，不注入模型回包。"""

import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

from rental.adapters.demo import load_snapshot
from rental.adapters.offline import OfflineClient
from rental.agents import run_checked
from rental.agents.analyst import AnalystAgent
from rental.agents.auditor import AuditorAgent
from rental.agents.scout import ScoutAgent
from rental.schemas import Message
from rental.tools.analyst import AnalystTools
from rental.tools.clauses import ClauseTools
from rental.tools.listings import ScoutTools, demo_ads


class OfflineClientTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = load_snapshot()
        self.now = datetime.fromisoformat("2027-01-08T18:01:00+08:00")
        self.clock = lambda: self.now
        self.events = []

    def task(self, role, scope, refs=(), budget=40):
        return Message(protocol_version="1.0", session_id="offline", seq=1, message_id=uuid4().hex,
                       task_id=uuid4().hex, constraint_version=1, at=self.now.isoformat(), type="TASK",
                       sender="Host", recipient=role, reply_to=None, payload=dict(
                           goal="离线核验", input=scope, evidence_refs=list(refs),
                           constraints=dict(home=dict(move_in="2027-02-01"), work=dict(destination="中关村")),
                           budget_left=dict(dispatches=5, tool_calls=budget,
                                            deadline=(self.now + timedelta(minutes=5)).isoformat())))

    def execute(self, role, task, tools, **context):
        agent = role(OfflineClient(), clock=self.clock, record=self.events.append)
        return run_checked(agent, task, context, tools.handlers)

    def test_scout_preserves_missing_location_and_supports_other_ids(self):
        msg = self.task("Scout", dict(area_ids=["Z1"], source_ids=["DEMO"], limit=2, exclude_ids=[]))
        ads = demo_ads(self.snapshot)[:2]
        listing = ads[1].listing.model_copy(update=dict(listing_id="X7", place_id="PX", missing_fields=()))
        ads[1] = replace(ads[1], listing=listing)
        result = self.execute(ScoutAgent, msg, ScoutTools(msg, ads, clock=self.clock))
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual([c["listing_id"] for c in result.output["candidates"]], ["X7"])
        self.assertIn("place_id", result.output["excluded"][0]["reason"])
        self.assertEqual(len(self.events), 3)
        for event in self.events:
            self.assertEqual((event["model"], event["input_tokens"], event["output_tokens"]), ("offline", 0, 0))

    def test_insufficient_budget_does_not_execute_partial_batch(self):
        msg = self.task("Scout", dict(area_ids=["Z1"], source_ids=["DEMO"], limit=2, exclude_ids=[]),
                        budget=2)
        tools = ScoutTools(msg, demo_ads(self.snapshot), clock=self.clock)
        self.assertEqual(self.execute(ScoutAgent, msg, tools).status, "BLOCKED")
        self.assertEqual([e["call"]["name"] for e in tools.evidence.values()], ["search_listings"])

    def audit(self, claims):
        msg = self.task("Auditor", dict(listing_ids=["H02", "H03"], document_refs=[],
                                        reply_refs=[], claim_refs=list(claims)))
        tools = ClauseTools(msg, self.snapshot, clock=self.clock)
        result = self.execute(AuditorAgent, msg, tools, **tools.context, claim_listings=claims)
        self.assertEqual([r["verdict"] for r in result.output["reviews"]], ["BLOCK", "CLEAR"])
        return result, tools.fee_review_for(result, "H03", expires_at=self.now + timedelta(minutes=3))

    def test_auditor_requires_a_matching_claim_to_suggest_revision(self):
        for claims in ({}, {"unrelated": "H02"}):
            result, review = self.audit(claims)
            self.assertIsNone(result.request)
            self.assertEqual(len(review.fees), 2)

    def test_repricing_reuses_fare_and_only_calls_cost(self):
        scope = dict(listing_ids=["H03"], checks=["TRIP", "COST"], fee_refs=[])
        msg = self.task("Analyst", scope)
        tools = AnalystTools(msg, self.snapshot, clock=self.clock)
        initial = self.execute(AnalystAgent, msg, tools, **tools.context).output["assessments"][0]
        self.assertEqual((initial["monthly_fen"], initial["basis"]), (311200, "PROVISIONAL"))
        audit, review = self.audit({"claim": "H03"})
        self.assertEqual((audit.request["action"], audit.request["target_claim_id"]), ("REVISE", "claim"))
        ref = initial["trip_ref"]
        msg = self.task("Analyst", dict(scope, checks=["COST"], fee_refs=[f.fee_id for f in review.fees]),
                        [ref, *review.evidence_refs])
        updated = AnalystTools(msg, self.snapshot, clock=self.clock,
                               fares={ref: tools.transit.fares[ref]}, reviews=[review])
        final = self.execute(AnalystAgent, msg, updated, **updated.context).output["assessments"][0]
        self.assertEqual((final["monthly_fen"], final["basis"], final["trip_ref"]), (346400, "REVIEWED", ref))
        self.assertEqual([e["call"]["name"] for e in updated.evidence.values()], ["calculate_cost"])
