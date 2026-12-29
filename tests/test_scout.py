"""脚本模型经公共入口调用真实离线检索工具，无固定答案注入运行时。"""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta

from mock_model_client import MockModelClient
from test_listings import task
from rental.agents import run_checked
from rental.agents.scout import ScoutAgent
from rental.tools.listings import ScoutTools


def batch(*calls):
    return json.dumps({"action": "tools", "calls": [dict(name=k, args=v) for k, v in calls]})


def verify(request):
    ids = request.context.get("listing_ids") or [
        item["listing_id"] for item in request.observations[-1]["data"]["items"]]
    return batch(*[("get_listing", dict(listing_id=k)) for k in ids],
                 ("deduplicate", dict(listing_ids=ids)),
                 ("check_availability", dict(listing_ids=ids,
                                             move_in=request.task["constraints"]["home"]["move_in"])))


def propose(request):
    # 故意将别名、过期记录和错误地点一起提名，不能依靠模型自行遵守限制。
    refs = request.observations[-1]["evidence_refs"]
    candidates = [dict(listing_id=o["args"]["listing_id"], place_id="wrong",
                       source_ids=["wrong"], missing_fields=[], evidence_refs=refs)
                  for o in request.observations if o["name"] == "get_listing"]
    output = dict(candidates=candidates, excluded=[], searched_scopes=["invented"], exhausted=True)
    return json.dumps(dict(action="finish", result=dict(status="COMPLETE",
                           summary="依据最新查询交回本批结果", output=output, request=None,
                           evidence_refs=refs)))


class ScoutTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat("2027-01-08T22:30:00+08:00")
        self.message = task(night=True, constraints={"home": dict(
            rental_type="整租", bedrooms=1, private_bath=True, move_in="2027-02-01")})
        self.hint = dict(line_id="N8", direction="outbound", at=self.now.isoformat())
        self.message.payload["input"]["access_hint"] = self.hint
        self.message.payload["evidence_refs"] = ["E-NIGHT"]
        self.search = dict(area_ids=["Z2"], source_ids=["A", "B"], filters={}, limit=10)
        self.tools = ScoutTools.night(self.message, clock=lambda: self.now)

    def execute(self, *steps, context=None, handlers=None):
        self.client = MockModelClient(*steps)
        agent = ScoutAgent(self.client, clock=lambda: self.now)
        return run_checked(agent, self.message, context or {}, handlers or self.tools.handlers)

    def test_night_replan_and_redispatch(self):
        def along_line(request):
            stops = request.observations[-1]["data"]["stops"]
            return batch(("search_listings", dict(self.search, stop_ids=[s["stop_id"] for s in stops],
                                                   radius_m=800)))
        first = self.execute(batch(("find_stops", dict(self.hint, area_ids=["Z1", "Z2"]))),
                             along_line, propose)
        self.assertEqual(first.status, "PARTIAL")
        self.assertEqual(first.output["candidates"], [])
        self.assertFalse(first.output["exhausted"])
        page = self.tools.evidence[first.evidence_refs[-1]]["result"]["data"]
        self.assertEqual(first.output["searched_scopes"], [page["scope_id"]])
        ids = [item["listing_id"] for item in page["items"]]
        self.assertEqual(len(ids), 4)
        self.message = self.message.model_copy(update={"task_id": "T2", "message_id": "M2", "seq": 2})
        self.message.payload["evidence_refs"] = first.evidence_refs
        self.tools = ScoutTools.night(self.message, clock=lambda: self.now)
        second = self.execute(verify, propose, context={"listing_ids": ids})
        self.assertEqual(second.status, "COMPLETE")
        a, d = second.output["candidates"]
        self.assertEqual((a["listing_id"], d["listing_id"]), ("S-A", "S-D"))
        self.assertEqual((a["place_id"], a["source_ids"]), ("P7", ["A", "B"]))
        self.assertIn("sunlight", d["missing_fields"])
        excluded = {row["listing_id"]: row["reason"] for row in second.output["excluded"]}
        self.assertIn("S-A", excluded["S-B"])
        self.assertIn("有效期", excluded["S-C"])
        self.assertEqual(len(a["evidence_refs"]), 4)
        self.assertTrue(set(second.evidence_refs) <= self.tools.evidence.keys())
        self.assertEqual(self.client.requests[0].prompt_version, "scout-1.0")

    def test_search_and_verify_in_one_dispatch(self):
        self.message.payload["input"]["limit"] = 1
        result = self.execute(batch(("search_listings", self.search)), verify, propose)
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual([c["listing_id"] for c in result.output["candidates"]], ["S-A"])
        self.assertEqual(len(result.output["excluded"]), 3)
        self.assertFalse(result.output["exhausted"])

    def test_no_line_evidence_or_invented_stop(self):
        self.message.payload["evidence_refs"] = []
        for call in [("find_stops", dict(self.hint, area_ids=["Z2"])),
                     ("search_listings", dict(self.search, stop_ids=["T8"], radius_m=800))]:
            self.assertEqual(self.execute(batch(call)).status, "BLOCKED")
        self.assertFalse(self.tools.evidence)

    def test_forbidden_area_and_changed_move_in(self):
        self.message.payload["input"]["area_ids"] = ["Z1"]
        self.assertEqual(self.execute(batch(("search_listings", self.search))).status, "BLOCKED")
        self.message.payload["input"]["area_ids"] = ["Z2"]
        result = self.execute(batch(("get_listing", {"listing_id": "S-D"}),
                                    ("check_availability", dict(listing_ids=["S-D"], move_in="2027-02-02"))),
                              context={"listing_ids": ["S-D"]})
        self.assertEqual(result.status, "BLOCKED")
        self.assertFalse(self.tools.evidence)

    def test_missing_hard_requirement_and_distinct_units(self):
        ad = self.tools.ads["S-B"]
        self.tools.ads["S-B"] = replace(ad, unit="other")
        ad = self.tools.ads["S-D"]
        spec = ad.listing.spec.model_copy(update={"private_bath": None})
        self.tools.ads["S-D"] = replace(ad, listing=ad.listing.model_copy(update={"spec": spec}))
        result = self.execute(batch(("search_listings", self.search)), verify, propose)
        self.assertEqual([c["listing_id"] for c in result.output["candidates"]], ["S-A", "S-B"])
        self.assertIn("private_bath", result.output["excluded"][-1]["reason"])

    def test_conflicting_quotes(self):
        ad = self.tools.ads["S-B"]
        self.tools.ads["S-B"] = replace(ad, listing=ad.listing.model_copy(update={"rent_fen": 123400}))
        result = self.execute(verify, propose, context={"listing_ids": ["S-A", "S-B"]})
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.output["candidates"])
        self.assertIn("冲突", result.output["excluded"][0]["reason"])

    def test_expiry_during_model_call(self):
        self.message.payload["budget_left"]["deadline"] = "2027-01-09T00:10:00+08:00"

        def delayed(request):
            self.now += timedelta(minutes=90)
            return propose(request)
        result = self.execute(verify, delayed, context={"listing_ids": ["S-D"]})
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.output["candidates"])

    def test_no_result_is_not_global_exhaustion(self):
        query = dict(self.search, query="不存在的地名")
        result = self.execute(batch(("search_listings", query)), propose)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.output["exhausted"])
        self.assertEqual(len(result.output["searched_scopes"]), 1)

    def test_budget_preserves_first_page(self):
        self.message.payload["budget_left"]["tool_calls"] = 1
        result = self.execute(batch(("search_listings", dict(self.search, limit=1))), verify)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.output["exhausted"])
        self.assertEqual(len(result.evidence_refs), 1)
        self.assertEqual(len(self.tools.evidence), 1)

    def test_fully_covered_empty_snapshot(self):
        self.message.payload["input"].update(area_ids=["Z2"], exclude_ids=list(self.tools.ads))
        self.tools = ScoutTools.night(self.message, clock=lambda: self.now)
        result = self.execute(batch(("search_listings", self.search)), propose)
        self.assertEqual(result.status, "COMPLETE")
        self.assertTrue(result.output["exhausted"])
        self.assertFalse(result.output["candidates"])

    def test_page_cursor_controls_exhaustion(self):
        self.message.payload["input"]["area_ids"] = ["Z2"]
        self.tools = ScoutTools.night(self.message, clock=lambda: self.now)
        args = dict(self.search, limit=2)

        def next_page(request):
            cursor = request.observations[-1]["data"]["next_cursor"]
            return batch(("search_listings", dict(args, cursor=cursor)))

        result = self.execute(batch(("search_listings", args)), next_page, propose)
        self.assertEqual(result.status, "PARTIAL")
        self.assertTrue(result.output["exhausted"])
        self.assertEqual(len(result.output["searched_scopes"]), 1)
        self.assertEqual(len(result.output["excluded"]), 4)

    def test_demo_missing_place_id(self):
        from rental.adapters.demo import load_snapshot
        from rental.tools.listings import demo_ads

        self.message = task(constraints=self.message.payload["constraints"])
        self.tools = ScoutTools(self.message, demo_ads(load_snapshot()), clock=lambda: self.now)
        result = self.execute(verify, propose, context={"listing_ids": ["H03"]})
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.output["candidates"], [])
        self.assertIn("place_id", result.output["excluded"][0]["reason"])

    def test_malformed_stop_data_never_reaches_model(self):
        def broken(call):
            response = self.tools.handle(call)
            return response.model_copy(update={"data": {"stops": [{"id": "unknown"}]}})

        result = self.execute(batch(("find_stops", dict(self.hint, area_ids=["Z2"]))),
                              handlers={"find_stops": broken})
        self.assertEqual(result.status, "BLOCKED")
        self.assertEqual(len(self.client.requests), 1)

    def test_model_order_decides_between_verified_units(self):
        self.message.payload["input"]["limit"] = 1

        def reverse(request):
            answer = json.loads(propose(request))
            answer["result"]["output"]["candidates"].reverse()
            return json.dumps(answer)
        result = self.execute(verify, reverse, context={"listing_ids": ["S-A", "S-D"]})
        self.assertEqual(result.output["candidates"][0]["listing_id"], "S-D")

    def test_missing_dedup_does_not_release_both_ads(self):
        def omit_mapping(request):
            calls = json.loads(verify(request))["calls"]
            return json.dumps(dict(action="tools", calls=[c for c in calls if c["name"] != "deduplicate"]))
        result = self.execute(omit_mapping, propose, context={"listing_ids": ["S-A", "S-B"]})
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.output["candidates"])

    def test_no_search_cannot_claim_exhaustion(self):
        empty = dict(candidates=[], excluded=[], searched_scopes=[], exhausted=True)
        forged = dict(status="COMPLETE", summary="无房", output=empty, request=None, evidence_refs=[])
        self.assertEqual(self.execute(json.dumps(dict(action="finish", result=forged))).status, "BLOCKED")
