"""工具只读模拟快照，联调文件和验收值只在测试侧使用。"""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import Mock

from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.schemas import Message, PROTOCOL_DIR, Result, Role, ToolCall
from rental.tools.cost import CostTools, Fee, FeeReview


class CostTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = load_snapshot()
        self.now = datetime.fromisoformat("2027-01-08T18:01:00+08:00")
        path = PROTOCOL_DIR.parent / "06-联调样例" / "h03.json"
        case = json.loads(path.read_text(encoding="utf-8"))
        self.messages = case["messages"]
        self.request, self.expected = case["tool_example"]
        self.fees = self.messages[13]["payload"]["output"]["reviews"][0]["fees"]
        self.fare = self.snapshot.commutes["H03", "ZGC", "WEEKDAY-AM"]

    def tools(self, key="H03", fees=None, fares=None, budget=None, days=22, **overrides):
        task = self.messages[18] if fees is not None else self.messages[7]
        payload = task["payload"]
        payload["input"].update(listing_ids=[key], fee_refs=[f["fee_id"] for f in fees or []])
        payload["constraints"]["work"]["days_per_month"] = days
        if budget is not None:
            payload["constraints"]["budget"] = budget
        msg = Message.model_validate(task)
        reviews = []
        if fees is not None:
            fields = dict(session_id=msg.session_id, listing_id=key,
                          lease_id=self.snapshot.listings[key].lease_id, source_version="demo-v1",
                          valid_from=self.now - timedelta(minutes=1), expires_at=self.now + timedelta(hours=1),
                          evidence_refs=["E-H03-LEASE-7"], complete=True, fees=fees)
            reviews.append(FeeReview(**{**fields, **overrides}))
        if fares is None:
            fares = {"E-H03-T": self.snapshot.commutes[key, "ZGC", "WEEKDAY-AM"]}
        return CostTools(msg, self.snapshot, clock=lambda: self.now, fares=fares, reviews=reviews)

    def invoke(self, tools, **changes):
        inp = tools.task.payload["input"]
        args = dict(self.request["args"], listing_id=inp["listing_ids"][0], fee_refs=inp["fee_refs"])
        args.update(changes)
        call = ToolCall.model_validate(dict(self.request, task_id=tools.task.task_id, args=args))
        result = tools.handlers["calculate_cost"](call)
        result.check_call(call)
        return result

    def test_all_demo_totals(self):
        for key, monthly, upfront in [
            ("H01", 2892, 11400), ("H02", 3162, 5900), ("H03", 3464, 6152),
            ("H04", 2962, 5500), ("H05", 3012, 5600), ("H06", 2802, 5180),
            ("H07", 2892, 5360), ("H08", 3142, 5860)
        ]:
            with self.subTest(key=key):
                data = self.invoke(self.tools(key, self.fees if key == "H03" else None)).data
                self.assertEqual((data["monthly_fen"], data["upfront_fen"]), (monthly*100, upfront*100))
                if key == "H01":
                    self.assertEqual(data["budget"]["upfront"]["margin_fen"], -140000)

    def test_recalculate_and_waivers(self):
        initial = self.invoke(self.tools()).data
        self.assertEqual(initial["basis"], "PROVISIONAL")
        self.assertEqual((initial["monthly_fen"], initial["upfront_fen"]), (311200, 580000))
        tools = self.tools(fees=self.fees)
        data = self.invoke(tools).data
        for field, value in self.expected["data"].items():
            if field != "cost_ref":
                self.assertEqual(data[field], value)
        self.assertEqual(data["budget"]["monthly"]["margin_fen"], -26400)
        self.assertEqual(data["budget"]["upfront"]["status"], "WITHIN")
        self.assertNotEqual(data["cost_ref"], initial["cost_ref"])
        self.assertIn("E-H03-T", tools.evidence[data["cost_ref"]]["fares"])
        for fees, amount in ((self.fees[1:], 323200), ([], 311200)):
            result = self.invoke(self.tools(fees=fees)).data
            self.assertEqual(result["monthly_fen"], amount)
            self.assertEqual(result["basis"], "REVIEWED")

    def test_budget_limits(self):
        for budget, status in (({}, "UNKNOWN"), ({"monthly_fen": None}, "UNLIMITED"),
                               ({"monthly_fen": 0}, "OVER"), ({"monthly_fen": 311200}, "WITHIN")):
            data = self.invoke(self.tools(budget=budget)).data
            self.assertEqual(data["budget"]["monthly"]["status"], status)

    def test_rounding_and_one_time_fees(self):
        # 两个项目各为 1450.5 分，应各自进位再相加。
        home = self.snapshot.listings["H03"].model_copy(update={"rent_fen": 290100})
        self.snapshot = replace(self.snapshot, listings={"H03": home})
        first = dict(self.fees[0], rate_bps=50)
        second = dict(first, fee_id="F2", kind="CLEANING")
        one = dict(self.fees[1], period="ONCE")
        deferred = dict(one, due_at_signing=False, kind="MOVE", fee_id="F3")
        data = self.invoke(self.tools(fees=[first, second, one, deferred])).data
        self.assertEqual(data["monthly_fen"], 290100 + 8000 + 13200 + 1451*2)
        self.assertEqual(data["upfront_fen"], 580200 + 1451*2 + 12000)
        self.assertEqual(data["deferred_once_fen"], {"move": 12000})

    def test_fee_duplicates_conflict_and_bad_shape(self):
        copy = dict(self.fees[1], fee_id="F2")
        data = self.invoke(self.tools(fees=self.fees + [copy])).data
        self.assertEqual(data["monthly_fen"], 346400)
        self.assertEqual(set(data["applied_fee_ids"] + data["included_fee_ids"]),
                         {f["fee_id"] for f in self.fees + [copy]})
        copy["amount_fen"] += 1
        result = self.invoke(self.tools(fees=self.fees + [copy]))
        self.assertEqual(result.error["code"], "FEE_CONFLICT")
        self.assertIsNone(result.data)
        with self.assertRaises(ValueError):
            Fee(**dict(copy, rate_bps=25))

    def test_included_in_package(self):
        tools = self.tools(fees=self.fees, included_fee_ids=("F-H03-NET",))
        bill = self.invoke(tools).data
        self.assertEqual(bill["applied_fee_ids"], ["F-H03-MGMT"])
        self.assertEqual((bill["monthly_fen"], bill["upfront_fen"]), (334400, 603200))
        self.assertEqual(self.invoke(tools).data["monthly_fen"], bill["monthly_fen"])

    def test_missing_broker_preserves_monthly(self):
        home = self.snapshot.listings["H03"].model_copy(update={"broker_fen": None})
        self.snapshot = replace(self.snapshot, listings={"H03": home})
        result = self.invoke(self.tools())
        self.assertEqual(result.status, "PARTIAL")
        self.assertIsNone(result.data["upfront_fen"])
        self.assertEqual(result.data["budget"]["upfront"]["status"], "UNKNOWN")
        self.assertEqual(result.data["monthly_fen"], 311200)

    def test_authority_and_expiry(self):
        tools = self.tools(fees=self.fees)
        for change in (dict(fee_refs=[]), dict(fee_refs=["bogus"]), dict(listing_id="H01")):
            self.assertEqual(self.invoke(tools, **change).error["code"], "OUT_OF_SCOPE")
        with self.assertRaises(ValueError):
            self.tools(fees=self.fees, session_id="other")
        for change in (dict(lease_id="L01"), dict(source_version="old"), dict(expires_at=self.now)):
            result = self.invoke(self.tools(fees=self.fees, **change))
            self.assertEqual(result.error["code"], "STALE_SOURCE")

    def test_asymmetric_and_zero_days(self):
        back = self.fare.model_copy(update=dict(direction="INBOUND", symmetric=False, fare_fen=500))
        tools = self.tools(fares={"out": self.fare, "back": back})
        days = [dict(days=12, outbound_ref="out", inbound_ref="back"),
                dict(days=10, outbound_ref="out", inbound_ref="out")]
        self.assertEqual(self.invoke(tools, travel_days=days).data["items_fen"]["transit"], 15600)
        days[0]["outbound_ref"] = "back"
        self.assertEqual(self.invoke(tools, travel_days=days).error["code"], "INVALID_ROUTE")
        self.assertEqual(self.invoke(tools, travel_days=[]).error["code"], "INVALID_DAYS")
        result = self.invoke(self.tools(days=0), travel_days=[])
        self.assertEqual(result.data["items_fen"]["transit"], 0)

    def test_unbalanced_days_and_invalid_evidence_never_produce_totals(self):
        for days, ref, code in ((21, "E-H03-T", "INVALID_DAYS"),
                                (23, "E-H03-T", "INVALID_DAYS"),
                                (22, "unregistered", "OUT_OF_SCOPE")):
            with self.subTest(days=days, ref=ref):
                groups = [dict(days=days, outbound_ref="E-H03-T", inbound_ref=ref)]
                result = self.invoke(self.tools(), travel_days=groups)
                self.assertEqual(result.status, "ERROR")
                self.assertEqual(result.error["code"], code)
                self.assertFalse(result.data)

    def test_missing_or_wrong_fare(self):
        fare = self.fare.model_copy(update={"fare_fen": None})
        result = self.invoke(self.tools(fares={"E-H03-T": fare}))
        self.assertEqual(result.status, "PARTIAL")
        self.assertIsNone(result.data["monthly_fen"])
        self.assertEqual(result.data["upfront_fen"], 580000)
        for patch in (dict(destination="WJ"), dict(listing_id="H01"), dict(source_version="old")):
            fare = self.fare.model_copy(update=patch)
            self.assertEqual(self.invoke(self.tools(fares={"E-H03-T": fare})).status, "ERROR")

    def test_analyst_integration(self):
        tools = self.tools(fees=self.fees)
        agent = Mock(role=Role.ANALYST)

        def run(task, context, handlers):
            reply = handlers["calculate_cost"](self.request["args"])
            payload = self.messages[19]["payload"]
            assessment = payload["output"]["assessments"][0]
            for key in ("monthly_fen", "upfront_fen", "cost_ref", "basis", "missing_fields"):
                assessment[key] = reply.data[key]
            assessment["evidence_refs"] = payload["evidence_refs"] = reply.evidence_refs
            return Result.model_validate(payload)

        agent.run.side_effect = run
        result = run_checked(agent, tools.task, {}, tools.handlers)
        self.assertEqual(result.output["assessments"][0]["monthly_fen"], 346400)
