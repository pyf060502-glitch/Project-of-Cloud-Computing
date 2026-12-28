import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import Mock
from uuid import uuid4

from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.schemas import Message, Result, Role, ToolCall
from rental.tools.listings import ScoutTools, demo_ads


def task(*, night=False, exclude=(), constraints=None):
    scope = dict(area_ids=["Z1", "Z2"] if night else ["Z1"],
                 source_ids=["A", "B"] if night else ["DEMO"],
                 exclude_ids=list(exclude), limit=2)
    return Message(protocol_version="1.0", session_id="session", task_id="T1",
                   seq=1, message_id="M1", constraint_version=1, type="TASK",
                   at="2027-01-08T22:30:00+08:00", sender="Host", recipient="Scout",
                   reply_to=None, payload=dict(
                       goal="按授权范围查找整租房源", input=scope, constraints=constraints or {},
                       evidence_refs=[], budget_left=dict(dispatches=4, tool_calls=30,
                                                          deadline="2027-01-08T23:00:00+08:00")))


def search(**params):
    return {**dict(area_ids=["Z1"], source_ids=["DEMO"], filters={}, limit=10), **params}


def call(tools, name, **args):
    request = ToolCall(session_id="session", task_id="T1", constraint_version=1,
                       role="Scout", call_id=uuid4().hex, name=name, args=args)
    response = tools.handlers[name](request)
    response.check_call(request)
    return response


def ids(response):
    return [row["listing_id"] for row in response.data["items"]]


class ListingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.fromisoformat("2027-01-08T22:30:00+08:00")
        self.clock = lambda: self.now
        self.ads = demo_ads(load_snapshot())
        self.tools = ScoutTools(task(), self.ads, clock=self.clock)

    def test_hard_filters_and_exclusions(self):
        scoped = task(exclude=["H01"], constraints={
            "budget": {"monthly_fen": 280000}, "home": {"private_bath": True}})
        tools = ScoutTools(scoped, self.ads, clock=self.clock)
        result = call(tools, "search_listings", **search(filters={"rent_max_fen": 400000}))
        self.assertEqual(ids(result), ["H04", "H05", "H06", "H07"])
        evidence = tools.evidence[result.evidence_refs[0]]
        self.assertEqual(evidence["rows"][0]["source_row"], 5)
        self.assertEqual(call(tools, "get_listing", listing_id="H01").status, "ERROR")
        for filters in ({"private_bath": False}, {"bedrooms": 2}, {"move_in": "2027-01-31"},
                        {"rental_type": "合租"}, {"rent_max_fen": 0}):
            with self.subTest(filters=filters):
                result = call(tools, "search_listings", **search(filters=filters))
                self.assertEqual(result.status, "EMPTY")
                self.assertEqual(tools.evidence[result.evidence_refs[0]]["source_versions"], ["demo-v1"])

    def test_query_details_missing_fields(self):
        result = call(self.tools, "search_listings", **search(query="梧桐"))
        self.assertEqual(ids(result), ["H05"])
        details = call(self.tools, "get_listing", listing_id="H05",
                       fields=["utilities_fen", "description"]).data
        self.assertNotIn("broker_fen", details)
        self.assertEqual(details["utilities_fen"], 8000)
        self.assertIsNone(details["description"])
        self.assertEqual(set(details["missing_fields"]),
                         {"place_id", "sunlight", "soundproofing", "description"})
        self.assertEqual(call(self.tools, "get_listing", listing_id="H05",
                              fields=["raw_rows"]).status, "ERROR")

    def test_unknown_rent_is_pending(self):
        ad = self.ads[0]
        row = ad.listing.model_copy(update={"rent_fen": None, "missing_fields": ("rent_fen",)})
        tools = ScoutTools(task(), [replace(ad, listing=row)], clock=self.clock)
        result = call(tools, "search_listings", **search(filters={"rent_max_fen": 0}))
        self.assertIsNone(result.data["items"][0]["rent_fen"])
        self.assertIn("rent_fen", result.data["items"][0]["missing_fields"])

    def test_pages_bound_to_query_and_instance(self):
        page = call(self.tools, "search_listings", **search(limit=3))
        keys = ids(page)
        cursor = page.data["next_cursor"]
        other = ScoutTools(task(), self.ads, clock=self.clock)
        for tools, params in ((self.tools, {"query": "松风"}), (other, {})):
            result = call(tools, "search_listings", **search(limit=3, cursor=cursor, **params))
            self.assertEqual(result.error["code"], "INVALID_CURSOR")
        scope = page.data["scope_id"]
        while page.data["next_cursor"]:
            page = call(self.tools, "search_listings", **search(limit=3, cursor=page.data["next_cursor"]))
            self.assertEqual(page.data["scope_id"], scope)
            keys.extend(ids(page))
        self.assertEqual(keys, sorted(load_snapshot().listings))

    def test_out_of_scope_and_unavailable(self):
        for args in (search(area_ids=["Z2"]), search(source_ids=["B"]),
                     search(stop_ids=["T7"], radius_m=800)):
            self.assertEqual(call(self.tools, "search_listings", **args).status, "ERROR")
        self.assertEqual(call(self.tools, "resolve_place", city="北京", text="学校",
                              at=self.now.isoformat()).error["code"], "SOURCE_UNAVAILABLE")
        with self.assertRaises(ValueError):
            self.tools.handle(ToolCall(session_id="other", task_id="T1", constraint_version=1,
                                       role="Scout", name="search_listings", args=search(), call_id="K1"))

    def test_snapshot_time_and_data_gaps(self):
        self.now = self.ads[0].listing.observed_at - timedelta(seconds=1)
        self.assertEqual(call(self.tools, "search_listings", **search()).error["code"], "STALE_SOURCE")
        self.now = self.ads[0].expires
        tools = ScoutTools(task(constraints={"home": {"lease_months": 6}}), self.ads, clock=self.clock)
        item = call(tools, "search_listings", **search(limit=1)).data["items"][0]
        self.assertIn("availability", item["missing_fields"])
        self.assertIn("lease_months", item["missing_fields"])

    def test_move_in_and_expiry(self):
        for day, state in (("2027-01-31", "UNAVAILABLE"), ("2027-02-01", "AVAILABLE"),
                           ("2027-02-02", "UNKNOWN")):
            if state == "UNKNOWN":
                self.now += timedelta(days=1)
            result = call(self.tools, "check_availability", listing_ids=["H01"], move_in=day)
            self.assertEqual(result.data["items"][0]["state"], state)

    def test_night_scope_aliases_and_service_day(self):
        tools = ScoutTools.night(task(night=True, exclude=["S-B"]), clock=self.clock)
        for name in ("S-A", "S-B"):
            self.assertEqual(call(tools, "get_listing", listing_id=name).status, "ERROR")
        result = call(tools, "resolve_place", city="北京", text="模拟园区", at=self.now.isoformat())
        self.assertEqual(len(result.data["places"]), 2)
        result = call(tools, "find_stops", area_ids=["Z2"], line_id="N8", direction="outbound",
                      at=(self.now + timedelta(days=1)).isoformat())
        self.assertEqual(result.status, "ERROR")
        result = call(tools, "search_listings", **search(area_ids=["Z2"], source_ids=["A", "B"],
                                                        stop_ids=["T7"], radius_m=500))
        self.assertEqual(ids(result), ["S-C"])

    def test_scout_round_trip_with_scripted_agent(self):
        msg = task(night=True)
        handlers = ScoutTools.night(msg, clock=self.clock)

        def scout_run(payload, context, tools):
            stops = tools["find_stops"](dict(area_ids=payload.input["area_ids"], line_id="N8",
                                              direction="outbound", at=self.now.isoformat()))
            stop_ids = [s["stop_id"] for s in stops.data["stops"]]
            self.assertEqual(stop_ids, ["T7", "T8"])
            page = tools["search_listings"](search(area_ids=["Z2"], source_ids=["A", "B"],
                                                   stop_ids=stop_ids, radius_m=800))
            self.assertEqual(ids(page), ["S-A", "S-B", "S-C", "S-D"])
            groups = tools["deduplicate"]({"listing_ids": ids(page)})
            self.assertEqual(groups.data["groups"][0]["member_ids"], ["S-A", "S-B"])
            live = tools["check_availability"](dict(listing_ids=ids(page), move_in="2027-02-01"))
            states = {i["listing_id"]: i["state"] for i in live.data["items"]}
            self.assertEqual(states["S-C"], "UNKNOWN")
            items = {row["listing_id"]: row for row in page.data["items"]}
            refs = [r.evidence_refs[0] for r in (stops, page, groups, live)]
            candidates = []
            for group in groups.data["groups"]:
                key = group["canonical_id"]
                if states[key] == "AVAILABLE":
                    candidates.append(dict(listing_id=key, place_id=items[key]["place_id"],
                                           source_ids=[items[k]["source_id"] for k in group["member_ids"]],
                                           missing_fields=items[key]["missing_fields"], evidence_refs=refs))
            return Result(status="COMPLETE", summary="两套待进一步核验", request=None,
                          evidence_refs=refs, output=dict(candidates=candidates, excluded=[],
                          searched_scopes=[page.data["scope_id"]], exhausted=False))

        agent = Mock(role=Role.SCOUT)
        agent.run.side_effect = scout_run
        result = run_checked(agent, msg, {}, handlers.handlers)
        self.assertEqual([item["listing_id"] for item in result.output["candidates"]], ["S-A", "S-D"])
