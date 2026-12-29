"""脚本模型选择调查步骤，实际计算均使用项目的离线工具。"""

import json
import unittest
from datetime import datetime, timedelta

from mock_model_client import MockModelClient
from test_transit import AT, MODES, comparison, task
from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.agents.analyst import AnalystAgent
from rental.schemas import Message, Role, ToolCall
from rental.tools.analyst import AnalystTools
from rental.tools.clauses import ClauseTools
from rental.tools.cost import FeeReview
from rental.tools.transit import load_network


def batch(*calls):
    return json.dumps(dict(action="tools", calls=[dict(name=k, args=v) for k, v in calls]))


def lookup(key):
    return "lookup_commute", dict(listing_id=key, destination="ZGC", period="WEEKDAY-AM")


def calculate(key, ref, fees=()):
    return "calculate_cost", dict(listing_id=key, fee_refs=list(fees),
                                  travel_days=[dict(days=22, outbound_ref=ref, inbound_ref=ref)])


def bill(request):
    return batch(*(calculate(o["data"]["listing_id"], o["data"]["record_id"],
                             request.context["fee_refs_by_listing"].get(o["data"]["listing_id"], []))
                   for o in request.observations if o["name"] == "lookup_commute"))


def finish(request):
    # 模型故意写入虚假的低价和已审核标记，最终结果只能取自工具。
    refs = request.observations[-1]["evidence_refs"]
    rows = [dict(listing_id=key, commute_min=1, distance_m=1, via_min=1, monthly_fen=1,
                 upfront_fen=1, basis="REVIEWED", trip_ref=None, cost_ref=None,
                 missing_fields=[], evidence_refs=refs) for key in request.task["input"]["listing_ids"]]
    return json.dumps(dict(action="finish", result=dict(status="COMPLETE", summary="全部达标",
                           evidence_refs=refs, request=None, output={"assessments": rows})))


def route(home, shop=None):
    return "route", dict(origin="OFFICE-E", destination=home, modes=MODES, depart_at=AT,
                         via=[dict(entrance_id=shop, stay_min=8)] if shop else [])


def check(request):
    routes = [o["data"]["routes"][0] for o in request.observations if o["name"] == "route"]
    return batch(*[("check_trip", comparison(a, b)) for a, b in zip(routes[::2], routes[1::2])])


class AnalystTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat(AT)
        self.clock = lambda: self.now
        self.snapshot = load_snapshot()
        self.message = task(["H03"], work=dict(destination="中关村", days_per_month=22,
                                               commute_limit_min=45),
                            budget=dict(monthly_fen=320000, upfront_fen=1000000))

    def execute(self, *steps, **options):
        self.tools = AnalystTools(self.message, self.snapshot, clock=self.clock, **options)
        self.client = MockModelClient(*steps)
        agent = AnalystAgent(self.client, clock=self.clock)
        return run_checked(agent, self.message, self.tools.context, self.tools.handlers)

    def review(self):
        msg = Message.model_validate({**self.message.model_dump(), "recipient": "Auditor", "task_id": "audit",
            "payload": dict(self.message.payload, constraints={"home": {"lease_months": 12}},
                            input=dict(listing_ids=["H03"], document_refs=[], reply_refs=[], claim_refs=[]))})
        tools = ClauseTools(msg, self.snapshot, clock=self.clock)

        def invoke(name, **args):
            return tools.handle(ToolCall(session_id=msg.session_id, task_id=msg.task_id,
                                         constraint_version=1, role=Role.AUDITOR.value, call_id=name,
                                         name=name, args=dict(listing_id="H03", **args)))

        source = invoke("read_clauses", lease_id="L03")
        audit = invoke("check_rules", rule_version="demo-v1", evidence_refs=source.evidence_refs)
        review = tools.fee_review(audit.data["audit_ref"], expires_at=self.now + timedelta(minutes=10))
        self.message.payload["evidence_refs"].extend(review.evidence_refs)
        self.message.payload["input"]["fee_refs"] = [f.fee_id for f in review.fees]
        return review

    def night(self, ids=("L-A", "L-B")):
        self.message = task(ids, work={"commute_limit_min": 45},
                            routine=dict(depart_at=AT, modes=MODES, limit_scope="UNDECIDED"),
                            amenities=[dict(category="生鲜蔬菜", required=True, stay_min=8)])
        self.message.payload["input"]["checks"] = ["TRIP"]

    def test_reprice_only_with_auditor_evidence(self):
        first = self.execute(batch(lookup("H03")), bill, finish)
        old = first.output["assessments"][0]
        self.assertEqual((old["monthly_fen"], old["upfront_fen"], old["commute_min"]), (311200, 580000, 40))
        self.assertEqual(old["basis"], "PROVISIONAL")
        self.assertIn("fee_review", old["missing_fields"])
        fares = self.tools.transit.fares
        self.message = self.message.model_copy(deep=True, update={"task_id": "revision", "seq": 3,
                                                                   "message_id": "M3"})
        self.message.payload["input"]["checks"] = ["COST"]
        self.message.payload["evidence_refs"] = [old["trip_ref"]]
        review = self.review()

        def revise(request):
            self.assertNotIn("lookup_commute", request.tools)
            return batch(calculate("H03", next(iter(request.context["fares"])), request.task["input"]["fee_refs"]))

        result = self.execute(revise, finish, fares=fares, reviews=[review])
        self.assertEqual(result.status, "COMPLETE")
        row = result.output["assessments"][0]
        self.assertEqual((row["monthly_fen"], row["upfront_fen"]), (346400, 615200))
        self.assertEqual(row["basis"], "REVIEWED")
        self.assertEqual(row["trip_ref"], old["trip_ref"])
        self.assertEqual(row["commute_min"], 40)
        self.assertNotEqual(row["cost_ref"], old["cost_ref"])
        self.assertEqual(old["monthly_fen"], 311200)
        self.assertTrue(set(review.evidence_refs) <= set(row["evidence_refs"]))
        self.assertIn("超出264.00元", result.summary)
        self.assertEqual(len(self.tools.evidence), 1)

    def test_review_first_and_multiple_homes(self):
        self.message.payload["input"]["listing_ids"].append("H01")
        review = self.review()
        result = self.execute(batch(lookup("H01"), lookup("H03")), bill, finish, reviews=[review])
        self.assertEqual(result.status, "COMPLETE")
        a, b = result.output["assessments"]
        self.assertEqual((a["monthly_fen"], a["basis"]), (346400, "REVIEWED"))
        self.assertEqual((b["monthly_fen"], b["upfront_fen"]), (289200, 1140000))
        self.assertFalse(set(review.evidence_refs) & set(b["evidence_refs"]))
        self.assertIn("超出1400.00元", result.summary)

    def test_no_fee_omission(self):
        review = self.review()

        def incomplete(request):
            return batch(calculate("H03", request.observations[0]["data"]["record_id"]))
        result = self.execute(batch(lookup("H03")), incomplete, reviews=[review])
        self.assertEqual(result.status, "BLOCKED")
        self.assertFalse(self.tools.cost.evidence)

    def test_expiry_after_bill(self):
        def delay(request):
            self.now += timedelta(minutes=11)
            return finish(request)
        result = self.execute(batch(lookup("H03")), bill, delay, reviews=[self.review()])
        self.assertEqual(result.status, "BLOCKED")

    def test_wrong_house_reference(self):
        self.message.payload["input"]["listing_ids"].append("H01")

        def swap(request):
            answer = json.loads(finish(request))
            answer["result"]["output"]["assessments"][0]["cost_ref"] = request.observations[-1]["data"]["cost_ref"]
            return json.dumps(answer)
        result = self.execute(batch(lookup("H03"), lookup("H01")), bill, swap)
        self.assertEqual(result.status, "BLOCKED")

    def test_unknown_fare(self):
        result = self.execute(batch(calculate("H03", "fake")))
        self.assertEqual(result.status, "BLOCKED")
        self.assertFalse(self.tools.evidence)

    def test_night_comparison(self):
        self.night()
        result = self.execute(batch(route("LA-S"), route("LA-S", "SHOP-A-N"),
                                    route("LB-S"), route("LB-S", "SHOP-B-N")), check, finish)
        self.assertEqual(result.status, "PARTIAL")
        a, b = result.output["assessments"]
        self.assertEqual((a["commute_min"], a["distance_m"], a["via_min"]), (38, 7970, 51))
        self.assertEqual((b["commute_min"], b["distance_m"], b["via_min"]), (30, 9300, 40))
        self.assertIn("routine.limit_scope", a["missing_fields"])
        self.assertEqual(b["missing_fields"], [])
        self.assertIn("错过末班", result.summary)
        self.assertIn("22:54", result.summary)
        self.assertIsNone(a["monthly_fen"])
        self.assertNotIn("calculate_cost", self.client.requests[0].tools)

    def test_no_summary_table_for_night(self):
        self.night()
        self.assertEqual(self.execute(batch(lookup("L-A"))).status, "BLOCKED")

    def test_shop_closes_early_or_unknown(self):
        self.night(["L-B"])
        network = load_network()
        for hours, expected in (([["07:00", "23:00"]], "UNUSABLE"), (None, "UNKNOWN")):
            network["pois"][1]["hours"] = hours
            result = self.execute(batch(route("LB-S"), route("LB-S", "SHOP-B-N")), check, finish,
                                  network=network)
            self.assertIn(expected, result.summary)
            self.assertEqual(result.status, "PARTIAL" if hours is None else "COMPLETE")

    def test_search_poi_then_resume(self):
        self.night(["L-B"])
        poi = ("search_poi", dict(area_or_path=dict(place_id="LB-S", radius_m=400),
                                  category="生鲜蔬菜", at="2027-01-08T22:57:00+08:00"))

        def detour(request):
            found = request.observations[1]["data"]["pois"]
            shop = next(p for p in found if p["stay_state"] == "OPEN")
            return batch(route("LB-S", shop["entrance_id"]))
        first = self.execute(batch(route("LB-S"), poi), detour, finish)
        self.assertEqual(first.status, "PARTIAL")
        previous = self.tools.transit
        self.message = self.message.model_copy(deep=True, update={"task_id": "T2", "message_id": "M2", "seq": 2})
        self.message.payload["evidence_refs"] = list(previous.fares)

        def resume(request):
            direct, via = request.context["routes"]
            return batch(("check_trip", comparison(direct, via)))
        result = self.execute(resume, finish, previous=previous)
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(result.output["assessments"][0]["via_min"], 40)
        self.message = self.message.model_copy(update={"session_id": "other"})
        with self.assertRaises(ValueError):
            self.execute(previous=previous)

    def test_partial_results_on_budget_exhaustion(self):
        self.message.payload["budget_left"]["tool_calls"] = 1
        result = self.execute(batch(lookup("H03")), bill)
        self.assertEqual(result.status, "PARTIAL")
        row = result.output["assessments"][0]
        self.assertEqual(row["commute_min"], 40)
        self.assertIsNone(row["monthly_fen"])
        self.assertIn("calculate_cost", row["missing_fields"])

    def test_unavailable_period_does_not_discard_other_home(self):
        self.message.payload["input"].update(listing_ids=["H03", "H01"], checks=["TRIP"])
        name, args = lookup("H01")
        result = self.execute(batch(lookup("H03"), (name, dict(args, period="NIGHT"))), finish)
        self.assertEqual(result.status, "PARTIAL")
        ok, missing = result.output["assessments"]
        self.assertEqual(ok["commute_min"], 40)
        self.assertIsNone(missing["commute_min"])
        self.assertIn("MISSING_DATA", missing["missing_fields"])
        self.assertTrue(set(missing["evidence_refs"]) <= self.tools.evidence.keys())

    def test_missing_fare_does_not_zero_monthly_or_hide_upfront(self):
        self.message.payload["input"]["checks"] = ["COST"]
        self.message.payload["evidence_refs"] = ["valid"]
        fare = self.snapshot.commutes["H03", "ZGC", "WEEKDAY-AM"].model_copy(update={"fare_fen": None})
        result = self.execute(batch(calculate("H03", "valid")), finish, fares={"valid": fare})
        self.assertEqual(result.status, "PARTIAL")
        row = result.output["assessments"][0]
        self.assertIsNone(row["monthly_fen"])
        self.assertEqual(row["upfront_fen"], 580000)
        self.assertIn("travel_days.fare_fen", row["missing_fields"])

    def test_wrong_fare_rejected_before_client(self):
        fare = self.snapshot.commutes["H01", "ZGC", "WEEKDAY-AM"]
        self.message.payload["evidence_refs"] = ["other"]
        with self.assertRaises(ValueError):
            self.execute(fares={"other": fare})

    def test_listing_and_location_queries(self):
        result = self.execute(batch(("get_listing", dict(listing_id="H03", fields=["deposit_months"])),
                                    lookup("H03")), bill, finish)
        self.assertEqual(result.output["assessments"][0]["monthly_fen"], 311200)
        self.night(["L-B"])
        location = ("resolve_place", dict(city="北京", text="模拟住宅", at=AT))
        result = self.execute(batch(location), finish)
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(len(self.client.requests[-1].observations[0]["data"]["places"]), 1)
        self.assertTrue(result.evidence_refs)

    def test_rejected_cost_in_trip_only_batch(self):
        self.night(["L-B"])
        result = self.execute(batch(route("LB-S"), calculate("L-B", "invented")))
        self.assertEqual(result.status, "BLOCKED")
        self.assertFalse(self.tools.evidence)

    def test_explicit_empty_audit_is_reviewed(self):
        self.message.payload["input"]["listing_ids"] = ["H01"]
        self.message.payload["evidence_refs"] = ["E-CLEAR"]
        row = self.snapshot.listings["H01"]
        review = FeeReview(session_id=self.message.session_id, listing_id=row.listing_id,
                           lease_id=row.lease_id, source_version=row.source_version,
                           valid_from=self.now, expires_at=self.now + timedelta(minutes=10),
                           fees=[], complete=True, evidence_refs=["E-CLEAR"])
        result = self.execute(batch(lookup("H01")), bill, finish, reviews=[review])
        row = result.output["assessments"][0]
        self.assertEqual(row["basis"], "REVIEWED")
        self.assertNotIn("fee_review", row["missing_fields"])
