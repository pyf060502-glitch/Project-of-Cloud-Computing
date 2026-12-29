import unittest
from datetime import datetime
from unittest.mock import Mock
from uuid import uuid4

from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.schemas import Message, Result, Role, ToolCall
from rental.tools.cost import CostTools
from rental.tools.transit import TransitTools, load_network

AT = "2027-01-08T22:30:00+08:00"
MODES = ["WALK", "BUS", "RAIL"]


def task(ids=("L-A", "L-B"), **constraints):
    return Message(protocol_version="1.0", session_id="session", task_id="T1", seq=1,
                   message_id="M1", constraint_version=1, type="TASK", at=AT, sender="Host",
                   recipient="Analyst", reply_to=None, payload=dict(
                       goal="核验工作日往返与生鲜购物", constraints=constraints, evidence_refs=[],
                       budget_left=dict(dispatches=4, tool_calls=30, deadline="2027-01-08T23:00:00+08:00"),
                       input=dict(listing_ids=list(ids), checks=["TRIP", "COST"], fee_refs=[])))


def call(tools, name, **args):
    request = ToolCall(session_id="session", task_id="T1", constraint_version=1,
                       role="Analyst", call_id=uuid4().hex, name=name, args=args)
    response = tools.handlers[name](request)
    response.check_call(request)
    return response


def route(tools, home="LB-S", shop=None, **changes):
    via = [dict(entrance_id=shop, stay_min=8)] if shop else []
    args = dict(origin="OFFICE-E", destination=home, depart_at=AT, via=via, modes=MODES)
    return call(tools, "route", **{**args, **changes})


def comparison(direct, via, scope="BOTH"):
    return dict(legs=dict(direct=direct["leg_refs"], via=via["leg_refs"]),
                stops=[{k: s[k] for k in ("poi_id", "arrival_leg_ref", "stay_min")}
                       for s in via["stops"]], limits=dict(max_min=45, scope=scope))


class TransitTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = load_snapshot()
        self.net = load_network()
        self.task = task(work={"commute_limit_min": 45},
                         amenities=[dict(category="生鲜蔬菜", required=True, stay_min=8)])
        self.tools = TransitTools(self.task, self.snapshot)

    def rebuild(self):
        self.tools = TransitTools(self.task, self.snapshot, network=self.net)

    def compare(self, home="LB-S", shop="SHOP-B-N", scope="BOTH"):
        direct = route(self.tools, home).data["routes"][0]
        via = route(self.tools, home, shop).data["routes"][0]
        return call(self.tools, "check_trip", **comparison(direct, via, scope))

    def test_late_transfer_and_revision(self):
        result = route(self.tools, "LA-S").data
        missed = result["failures"][0]
        self.assertEqual(missed["reason"], "MISSED_LAST")
        self.assertIn("22:56", missed["reached_at"])
        self.assertIn("22:54", missed["last_at"])
        self.assertEqual(result["routes"][0]["fare_fen"], 300)
        self.net["services"][1]["departures"] = ["23:02"]
        self.rebuild()
        revised = route(self.tools, "LA-S").data
        self.assertFalse(revised["failures"])
        self.assertEqual(len(revised["routes"]), 2)

    def test_amenities_and_limit(self):
        for home, shop, direct, meters, via, state in (
            ("LA-S", "SHOP-A-N", 38, 7970, 51, "CONDITIONAL"),
            ("LB-S", "SHOP-B-N", 30, 9300, 40, "USABLE")
        ):
            result = self.compare(home, shop).data
            self.assertEqual((result["commute_min"], result["distance_m"]), (direct, meters))
            self.assertEqual((result["via_min"], result["detour_min"]), (via, via-direct))
            self.assertEqual(result["state"], state)
            self.assertEqual(result["amenities"][0]["state"], "USABLE")
            self.assertEqual(result["needs_clarification"], home == "LA-S")
        self.assertEqual(self.compare("LA-S", "SHOP-A-N", "WITH_STOP").data["state"], "UNUSABLE")

    def test_closing_before_departure_and_unknown_hours(self):
        self.net["pois"][1]["hours"] = [["07:00", "23:00"]]
        self.rebuild()
        result = self.compare().data
        self.assertIn("22:57", result["stops"][0]["arrive_at"])
        self.assertEqual(result["stops"][0]["state"], "CLOSES_EARLY")
        self.assertEqual(result["state"], "UNUSABLE")
        self.net["pois"][1]["hours"] = None
        self.rebuild()
        self.assertEqual(self.compare().status, "PARTIAL")

    def test_shop_before_boarding_changes_train(self):
        self.net["pois"][2]["hours"] = [["07:00", "23:30"]]
        self.rebuild()
        via = route(self.tools, shop="SHOP-C-N").data["routes"][0]
        self.assertIn("22:50", via["legs"][2]["depart_at"])
        self.assertEqual(via["duration_min"], 44)
        self.net["services"][3]["departures"] = ["22:36"]
        self.rebuild()
        failed = route(self.tools, shop="SHOP-C-N").data
        self.assertEqual(failed["failures"][0]["reason"], "MISSED_LAST")
        self.assertFalse(failed["routes"])

    def test_morning_and_midnight(self):
        morning = route(self.tools, origin="LB-S", destination="OFFICE-E",
                        depart_at="2027-01-08T08:00:00+08:00").data["routes"][0]
        self.assertEqual(morning["duration_min"], 34)
        self.assertEqual(self.tools.fares[morning["route_ref"]].direction, "OUTBOUND")
        late = route(self.tools, "LA-S", depart_at="2027-01-08T23:34:00+08:00").data["routes"][0]
        self.assertEqual(late["arrive_at"], "2027-01-09T00:07:00+08:00")
        self.assertEqual(route(self.tools, depart_at="2027-01-09T22:30:00+08:00").status, "ERROR")

    def test_relabel_and_remove_edge(self):
        self.net["homes"] = {"L-B": "LA-S", "L-A": "LB-S"}
        self.net["walks"] = [w for w in self.net["walks"] if w[0] != "SHOP-B-N"]
        self.rebuild()
        direct = route(self.tools).data["routes"][0]
        self.assertEqual(self.tools.fares[direct["route_ref"]].listing_id, "L-A")
        self.assertEqual(route(self.tools, shop="SHOP-B-N").error["code"], "MISSING_PATH")

    def test_entrance_must_be_accessible_on_arrival(self):
        self.net["entrance_hours"]["LB-S"] = [["07:00", "23:00"]]
        self.rebuild()
        closed = route(self.tools)
        self.assertEqual(closed.data["failures"][0]["reason"], "ENTRANCE_CLOSED")
        self.net["entrance_hours"]["LB-S"] = None
        self.rebuild()
        self.assertEqual(route(self.tools).status, "PARTIAL")

    def test_missing_timetable_is_not_suspension(self):
        service = self.net["services"][3]
        service["departures"] = []
        self.rebuild()
        self.assertEqual(route(self.tools).status, "PARTIAL")
        service["suspended"] = True
        self.rebuild()
        self.assertEqual(route(self.tools).data["failures"][0]["reason"], "NO_SERVICE")

    def test_poi_area_route_and_references(self):
        places = call(self.tools, "resolve_place", city="北京", text="模拟住宅", at=AT)
        self.assertEqual(len(places.data["places"]), 2)
        direct = route(self.tools).data["routes"][0]
        path = dict(route_ref=direct["route_ref"], radius_m=210)
        found = call(self.tools, "search_poi", area_or_path=path, category="生鲜蔬菜", at=AT)
        self.assertEqual({p["at_state"] for p in found.data["pois"]}, {"CLOSED", "OPEN"})
        near = dict(place_id="LB-S", radius_m=400)
        pharmacy = call(self.tools, "search_poi", area_or_path=near, category="药店", at=AT)
        self.assertEqual(pharmacy.data["pois"][0]["at_state"], "UNKNOWN")
        self.assertEqual(pharmacy.data["pois"][0]["walk_m"], 490)
        shop = call(self.tools, "search_poi", area_or_path=near, category="生鲜蔬菜",
                    at="2027-01-08T23:25:00+08:00").data["pois"][0]
        self.assertEqual((shop["walk_min"], shop["at_state"], shop["stay_state"]),
                         (5, "OPEN", "CLOSES_EARLY"))
        other = TransitTools(task(), self.snapshot)
        self.assertEqual(call(other, "search_poi", area_or_path=path, category="药店", at=AT).status, "ERROR")
        via = route(self.tools, shop="SHOP-B-N").data["routes"][0]
        args = comparison(direct, via)
        args["stops"][0]["stay_min"] = 1
        self.assertEqual(call(self.tools, "check_trip", **args).status, "ERROR")
        args = comparison(direct, via)
        args["legs"]["direct"].reverse()
        self.assertEqual(call(self.tools, "check_trip", **args).status, "ERROR")

    def test_overlapping_hours_cover_full_stay(self):
        self.net["pois"][1]["hours"] = [["07:00", "23:00"], ["22:00", "23:30"]]
        self.rebuild()
        self.assertEqual(self.compare().data["state"], "USABLE")

    def test_scope(self):
        tools = TransitTools(task(["L-B"], routine=dict(depart_at=AT, modes=MODES,
                                                       limit_scope="UNDECIDED")), self.snapshot)
        self.assertEqual(route(tools, "LA-S").status, "ERROR")
        self.assertEqual(route(tools, modes=["TAXI"]).status, "ERROR")
        self.assertEqual(route(tools, depart_at="2027-01-08T22:31:00+08:00").status, "ERROR")

    def test_analyst_cost_integration(self):
        msg = task(["H03"], work={"destination":"中关村", "days_per_month":22})
        tools = TransitTools(msg, self.snapshot)
        args = dict(listing_id="H03", destination="ZGC", period="WEEKDAY-AM")
        self.assertEqual(call(tools, "lookup_commute", **dict(args, period="NIGHT")).status, "ERROR")
        self.assertEqual(call(tools, "lookup_commute", **dict(args, listing_id="H01")).status, "ERROR")
        agent = Mock(role=Role.ANALYST)

        def run(payload, context, handlers):
            trip = handlers["lookup_commute"](args)
            fare = trip.data["record_id"]
            self.assertIn(fare, trip.evidence_refs)
            cost = CostTools(msg, self.snapshot, fares=tools.fares,
                             clock=lambda: datetime.fromisoformat(AT))
            bill = call(cost, "calculate_cost", listing_id="H03", fee_refs=[],
                        travel_days=[dict(days=22, outbound_ref=fare, inbound_ref=fare)])
            self.assertEqual(bill.data["monthly_fen"], 311200)
            return Result(status="COMPLETE", summary="通勤 40 分钟，费用暂算", request=None,
                          evidence_refs=trip.evidence_refs + bill.evidence_refs, output={"assessments":[
                              dict(listing_id="H03", commute_min=trip.data["commute_min"], distance_m=None,
                                   via_min=None, trip_ref=fare, cost_ref=bill.data["cost_ref"],
                                   monthly_fen=bill.data["monthly_fen"], upfront_fen=bill.data["upfront_fen"],
                                   basis=bill.data["basis"], missing_fields=bill.data["missing_fields"],
                                   evidence_refs=trip.evidence_refs + bill.evidence_refs)]})

        agent.run.side_effect = run
        result = run_checked(agent, msg, {}, tools.handlers)
        self.assertEqual(result.output["assessments"][0]["commute_min"], 40)
