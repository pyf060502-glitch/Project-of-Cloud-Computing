"""P1-04 分时通勤、证据重用和生活配套的业务验收。"""

import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from rental.adapters.demo import load_snapshot
from rental.tools.transit import TransitTools, breakdown, load_network
from rental.agents import run_checked
from rental.agents.analyst import AnalystAgent
from rental.tools.analyst import AnalystTools
from mock_model_client import MockModelClient
from test_analyst import batch, check, finish, route as route_request
from test_transit import AT, MODES, call, comparison, route, task
from test_ranking import BASE, evaluate, rank, verified

AM = "2027-01-08T08:00:00+08:00"


def checked(tools, **kwargs):
    direct = route(tools, **kwargs).data["routes"][0]
    return call(tools, "check_trip", legs=dict(direct=direct["leg_refs"]), stops=[],
                limits=dict(scope="DIRECT", max_min=45)).data


class LifeFitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.snapshot = load_snapshot()
        cls.row = evaluate(cls.snapshot, BASE, 1)["H07"]

    def setUp(self):
        self.net = load_network()
        self.now = datetime.fromisoformat(AT)

    def tools(self, at=AT, **extra):
        msg = task(routine=dict(depart_at=at, modes=MODES, limit_scope="DIRECT"), **extra)
        return TransitTools(msg, self.snapshot, network=self.net, clock=lambda: self.now)

    def test_agent_rebuilds_night_summary(self):
        msg = task(["L-B"], routine=dict(depart_at=AT, modes=MODES, limit_scope="UNDECIDED"),
                   work=dict(commute_limit_min=45),
                   amenities=[dict(category="生鲜蔬菜", required=True, stay_min=8)])
        msg.payload["input"]["checks"] = ["TRIP"]
        tools = AnalystTools(msg, self.snapshot, clock=lambda: self.now, network=self.net)
        model = MockModelClient(batch(route_request("LB-S"), route_request("LB-S", "SHOP-B-N")),
                                check, finish)
        result = run_checked(AnalystAgent(model, clock=lambda: self.now), msg, tools.context, tools.handlers)
        self.assertEqual(result.status, "COMPLETE")
        self.assertEqual(result.output["assessments"][0]["via_min"], 40)
        for word in ("步行", "候车", "停留8分钟", "生鲜蔬菜 USABLE"):
            self.assertIn(word, result.summary)

    def test_round_trip_and_missing_return(self):
        am, pm = self.tools(AM), self.tools()
        out = checked(am, origin="LB-S", destination="OFFICE-E", depart_at=AM)["trip_ref"]
        self.assertEqual(am.round_trip(out, pm, "missing")["state"], "UNKNOWN")
        back = checked(pm)["trip_ref"]
        result = am.round_trip(out, pm, back)
        self.assertEqual(result["state"], "USABLE")
        self.assertEqual((result["outbound"]["total"], result["inbound"]["total"]), (34, 30))
        self.assertNotEqual(result["outbound_ref"], result["inbound_ref"])
        for part in (result["outbound"], result["inbound"]):
            self.assertEqual(sum(part[k] for k in ("walk", "ride", "wait", "stay")), part["total"])
        with self.assertRaises(ValueError):
            pm.round_trip(back, am, out)
        changed = self.tools(work={"commute_limit_min": 45})
        with self.assertRaises(ValueError):
            am.round_trip(out, changed, checked(changed)["trip_ref"])
        pm.task = pm.task.model_copy(update=dict(constraint_version=2))
        with self.assertRaises(ValueError):
            am.round_trip(out, pm, back)

    def test_unverified_return_is_not_billable(self):
        am = self.tools(AM)
        pm = self.tools(amenities=[dict(category="药店", required=True, stay_min=5)])
        out = checked(am, origin="LB-S", destination="OFFICE-E", depart_at=AM)
        result = am.round_trip(out["trip_ref"], pm, checked(pm)["trip_ref"])
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertIn("药店", result["missing_fields"])
        for key in ("fare_fen", "outbound_ref", "inbound_ref"):
            self.assertNotIn(key, result)

    def test_failed_transfer_does_not_remove_alternative(self):
        result = route(self.tools(), "LA-S").data
        self.assertEqual(result["failures"][0]["reason"], "MISSED_LAST")
        self.assertEqual(len(result["routes"]), 1)
        self.net["services"][1]["departures"] = ["23:02"]
        routes = route(self.tools(), "LA-S").data["routes"]
        self.assertTrue(any(breakdown(r)["transfers"] for r in routes))

    def test_after_midnight_and_missing_network(self):
        late = AT.replace("22:30", "23:34")
        r = checked(self.tools(late), home="LA-S", depart_at=late)
        self.assertEqual(r["direct_arrive_at"], "2027-01-09T00:07:00+08:00")
        self.net["walks"] = []
        self.assertEqual(route(self.tools()).error["code"], "MISSING_PATH")

    def test_reuse_and_expiry(self):
        self.net["expires_at"] = (self.now + timedelta(minutes=1)).isoformat()
        tools = self.tools()
        args = dict(area_or_path=dict(place_id="LB-S", radius_m=400), category="药店", at=AT)
        with patch.object(tools, "_walks", wraps=tools._walks) as walks:
            call(tools, "search_poi", **args).data["pois"].clear()
            self.assertEqual(call(tools, "search_poi", **args).data["pois"][0]["walk_m"], 490)
            self.assertEqual(walks.call_count, 1)
        first = checked(tools)
        self.assertEqual(checked(tools)["trip_ref"], first["trip_ref"])
        self.now += timedelta(minutes=1)
        for response in (route(tools), call(tools, "search_poi", **args)):
            self.assertEqual(response.error["code"], "STALE_SOURCE")
        with self.assertRaises(ValueError):
            tools.resume_routes(tools)

    def test_closed_optional_and_required(self):
        self.net["pois"][1]["hours"] = [["07:00", "23:00"]]
        for required in (False, True):
            tools = self.tools(amenities=[dict(category="生鲜蔬菜", required=required, stay_min=8)])
            direct = route(tools).data["routes"][0]
            via = route(tools, shop="SHOP-B-N").data["routes"][0]
            info = call(tools, "check_trip", **comparison(direct, via, "DIRECT")).data
            self.assertEqual(info["amenities"][0]["state"], "UNUSABLE")
            self.assertEqual(info["state"], "UNUSABLE" if required else "USABLE")
        missing = self.tools(amenities=[dict(category="药店", required=True, stay_min=5)])
        self.assertEqual(checked(missing)["state"], "UNKNOWN")

    def test_rank_rechecks_schedule_and_direction(self):
        first = self.row.commutes[0]
        single = first.model_copy(update=dict(direction="OUTBOUND", symmetric=False))
        self.assertTrue(rank([self.row.model_copy(update=dict(commutes=(single,)))])["pending"])
        trip = checked(self.tools())
        # 独立构造同一快照版本的评分输入，不混用两个教学数据源的票价。
        trip.update(listing_id=self.row.listing.listing_id, destination=first.destination,
                    source_version=first.source_version)
        trip["routes"]["direct"].update(source_version=first.source_version, origin=first.destination)
        claim = verified(*self.row.cost_eval.evidence_refs, trip["trip_ref"])
        row = self.row.model_copy(update=dict(trips=(trip,), cost_eval=claim))
        for at, modes, group in ((AT, MODES, "items"), (AM, MODES, "pending"), (AT, ["WALK"], "pending")):
            constraints = dict(BASE, routine=dict(depart_at=at, modes=modes, limit_scope="DIRECT"))
            self.assertTrue(rank([row], constraints)[group])
