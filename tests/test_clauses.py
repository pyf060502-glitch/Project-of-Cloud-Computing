"""从快照原文提取费用，联调样例只用于任务信封和预期值。"""

import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

from mock_model_client import MockModelClient
from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.agents.runtime import BusinessAgent
from rental.schemas import Message, PROTOCOL_DIR, Role, ToolCall
from rental.tools.clauses import ClauseTools, Reply, Waiver
from rental.tools.cost import CostTools


class LeaseTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = load_snapshot()
        self.now = datetime.fromisoformat("2027-01-08T18:01:00+08:00")
        path = PROTOCOL_DIR.parent / "06-联调样例" / "h03.json"
        self.case = json.loads(path.read_text(encoding="utf-8"))
        self.build()

    def build(self, ids=("H03",), texts=None, replies=(), docs=(), **kwargs):
        raw = self.case["messages"][12]
        raw["payload"]["constraints"] = {"home": {"lease_months": 12}}
        raw["payload"]["input"].update(listing_ids=list(ids),
                                       document_refs=["L03", *(d.document_ref for d in docs)] if docs else [],
                                       reply_refs=[r.reply_ref for r in replies])
        self.task = Message.model_validate(raw)
        snapshot = self.snapshot
        if texts is not None:
            lease = snapshot.leases["H03"].model_copy(update={
                "clauses": tuple((str(i), t) for i, t in enumerate(texts, 1))})
            snapshot = replace(snapshot, leases={"H03": lease})
        self.tools = ClauseTools(self.task, snapshot, clock=lambda: self.now,
                                 replies=replies, attachments=docs, **kwargs)

    def call(self, name, key="H03", **args):
        call = ToolCall(session_id=self.task.session_id, task_id=self.task.task_id, role="Auditor",
                        constraint_version=1, call_id=uuid4().hex, name=name,
                        args=dict(listing_id=key, **args))
        return self.tools.handlers[name](call)

    def read(self, key="H03", **args):
        return self.call("read_clauses", key, lease_id=self.snapshot.listings[key].lease_id, **args)

    def check(self, key="H03", extra=()):
        result = self.read(key)
        return self.call("check_rules", key, rule_version="demo-v1",
                         evidence_refs=result.evidence_refs + list(extra))

    def review(self, data):
        return self.tools.fee_review(data["audit_ref"], expires_at=self.now + timedelta(hours=1))

    def bill(self, review=None):
        raw = self.case["messages"][18 if review else 7]
        ids = [f.fee_id for f in review.fees] if review else []
        raw["payload"]["input"]["fee_refs"] = ids
        if review:
            raw["payload"]["evidence_refs"] = review.evidence_refs
        task = Message.model_validate(raw)
        fares = {"E-H03-T": self.snapshot.commutes["H03", "ZGC", "WEEKDAY-AM"]}
        cost = CostTools(task, self.snapshot, fares=fares, reviews=[review] if review else [],
                         clock=lambda: self.now)
        raw_call = self.case["tool_example"][0]
        call = ToolCall.model_validate(dict(raw_call, task_id=task.task_id,
                                            args=dict(raw_call["args"], fee_refs=ids)))
        return cost.calculate_cost(call).data

    def test_auditor_to_analyst(self):
        self.assertEqual(self.bill()["monthly_fen"], 311200)

        def query(name, **args):
            return json.dumps(dict(action="tools", calls=[dict(name=name, args=args)]))

        def inspect(request):
            return query("check_rules", listing_id="H03", rule_version="demo-v1",
                         evidence_refs=request.observations[0]["evidence_refs"])

        def finish(request):
            rules = request.observations[-1]
            return json.dumps(dict(action="finish", result=dict(
                status="COMPLETE", summary="补入两项月费", request=None,
                evidence_refs=rules["evidence_refs"], output={"reviews": [rules["data"]["review"]]})))

        client = MockModelClient(query("read_clauses", listing_id="H03", lease_id="L03"), inspect, finish)
        agent = BusinessAgent(Role.AUDITOR, client, clock=lambda: self.now)
        proposal = run_checked(agent, self.task, {}, self.tools.handlers)
        self.assertEqual(proposal.status, "COMPLETE")
        data = client.requests[-1].observations[-1]["data"]
        self.assertEqual(proposal.output["reviews"], [data["review"]])
        self.assertEqual(data["rule_ids"], ["R04"])
        self.assertEqual(data["verdict"], "CLEAR")
        review = self.review(data)
        self.assertEqual([(f.kind, f.rate_bps, f.amount_fen) for f in review.fees],
                         [("MANAGEMENT", 800, None), ("INTERNET", None, 12000)])
        for fee in review.fees:
            self.assertEqual(self.tools.evidence[fee.evidence_refs[0]]["locator"], "7")
        result = self.bill(review)
        self.assertEqual((result["monthly_fen"], result["upfront_fen"]), (346400, 615200))
        self.assertEqual(result["budget"]["monthly"]["margin_fen"], -26400)

    def test_all_listings_and_old_review(self):
        self.build(ids=self.snapshot.listings)
        for key in self.snapshot.listings:
            data = self.check(key).data
            if key == "H02":
                self.assertEqual(data["rule_ids"], ["R02", "R03"])
                self.assertEqual(data["verdict"], "BLOCK")
                with self.assertRaises(ValueError):
                    self.review(data)
            else:
                self.assertEqual(data["verdict"], "CLEAR")
        history = self.call("lookup_reviews", "H01")
        self.assertIn("两年前", history.data["reviews"][0]["text"])
        self.assertFalse(self.check("H01", history.evidence_refs).data["fees"])
        listing = self.call("get_listing", "H01", fields=["prepay_months"])
        self.assertEqual(listing.data["prepay_months"], 3)

    def test_rules_and_negations(self):
        for text, verdict, ids in [
            ("隔断出租。", "BLOCK", ["R01"]),
            ("转租，授权状态待确认。", "UNKNOWN", []),
            ("转租，已取得原房东书面授权。", "CLEAR", []),
            ("由转租人出租，未取得原房东书面授权。承租人不得转租。", "BLOCK", ["R02"]),
            ("不得转租。", "CLEAR", []),
            ("禁止转租。该房系转租，授权情况不详。", "UNKNOWN", []),
            ("租金贷可选，非强制。", "CLEAR", []),
            ("不需要办理租金贷款。", "CLEAR", []),
            ("宽带可选，但须办理租房贷。", "BLOCK", ["R03"]),
            ("必须办理租金贷。", "BLOCK", ["R03"]),
            ("看房前须支付不可退定金。", "BLOCK", ["R06"]),
            ("看房前无需支付不可退定金。", "CLEAR", []),
            ("看房前需先交定金，概不退还。", "BLOCK", ["R06"]),
            ("每月另付托管费，金额待定。", "UNKNOWN", ["R04"]),
            ("宽带费可选，未选不收费。", "CLEAR", []),
        ]:
            with self.subTest(text=text):
                self.build(texts=[text], reject_partition=True)
                data = self.check().data
                self.assertEqual((data["verdict"], data["rule_ids"]), (verdict, ids))

    def test_ambiguous_charges_never_issue_fee_review(self):
        for text in (
            "签约时一次性支付清洁费壹仟贰佰元。",
            "签约时每季度缴纳物业费300元。",
            "每年签约时一次性支付网络费1200元。",
            "签约时每月支付管理费8%。",
            "签约时每月物业费100至200元。",
            "签约时每月宽带费99.999元。",
            "签约时每月宽带费−50元。",
            "签约时每月宽带费- 50元。",
            "签约时每月宽带费1，200元。",
            "签约时每月物业费100元或200元。",
            "签约时每月物业费及宽带费共120元。",
            "签约时每月物业费100元但可申请减免。",
            "签约时每月支付宽带费100元，学生可申请减免。",
            "签约时每月按月租金的－8%支付管理费。",
        ):
            with self.subTest(text=text):
                self.build(texts=[text])
                data = self.check().data
                self.assertEqual(data["verdict"], "UNKNOWN")
                self.assertFalse(data["fees"])
                with self.assertRaises(ValueError):
                    self.review(data)

    def test_fee_changes_cross_budget_without_double_charge(self):
        for amount, margin in (("87.99", 1), ("88", 0), ("88.01", -1)):
            charge = f"签约时每月支付宽带费{amount}元。"
            for copies in (1, 2):
                with self.subTest(amount=amount, copies=copies):
                    self.build(texts=[charge] * copies)
                    review = self.review(self.check().data)
                    self.assertEqual(len(review.fees), 1)
                    self.assertEqual(len(review.fees[0].evidence_refs), copies)
                    bill = self.bill(review)
                    self.assertEqual(bill["monthly_fen"], 320000 - margin)
                    self.assertEqual(bill["upfront_fen"], 588800 - margin)
                    self.assertEqual(bill["budget"]["monthly"]["margin_fen"], margin)
                    self.assertEqual(bill["budget"]["monthly"]["status"] == "WITHIN", margin >= 0)

    def test_duplicate_and_conflicting_amounts(self):
        charge = "签约时一次性支付清洁费35.50元。"
        self.build(texts=[charge, charge])
        first = self.check().data
        self.assertEqual(first["fees"], self.check().data["fees"])
        self.assertEqual(len(first["fees"]), 1)
        self.assertEqual(first["fees"][0]["amount_fen"], 3550)
        self.assertEqual(len(first["fees"][0]["evidence_refs"]), 2)
        self.build(texts=[charge, charge.replace("35.50", "99")])
        conflict = self.check().data
        self.assertEqual(conflict["verdict"], "UNKNOWN")
        self.assertFalse(conflict["fees"])
        with self.assertRaises(ValueError):
            self.review(conflict)

    def test_partial_and_missing_contract(self):
        partial = self.read(clause_ids=["1", "99"])
        self.assertEqual(partial.data["missing_ids"], ["99"])
        result = self.call("check_rules", rule_version="demo-v1", evidence_refs=partial.evidence_refs)
        self.assertEqual(result.data["verdict"], "UNKNOWN")
        self.build(texts=[])
        self.assertEqual(self.check().data["verdict"], "UNKNOWN")

    def test_scope_and_version(self):
        self.assertEqual(self.read("H01").status, "ERROR")
        self.assertEqual(self.read(version="old").status, "ERROR")
        refs = self.read().evidence_refs
        self.assertEqual(self.call("check_rules", rule_version="v99", evidence_refs=refs).status, "ERROR")
        self.build(ids=["H01", "H03"])
        for invalid in (refs, self.read("H01").evidence_refs, ["fake"]):
            result = self.call("check_rules", rule_version="demo-v1", evidence_refs=invalid)
            self.assertEqual(result.error["code"], "OUT_OF_SCOPE")

    def test_reply_comparison_and_draft(self):
        reply = Reply(session_id=self.task.session_id, listing_id="H03", thread_id="T03",
                      seq=1, speaker="房东", at=self.now, text="托管费可以免，具体按补充页走", reply_ref="M1")
        self.build(replies=[reply])
        messages = self.call("read_replies", thread_id="T03")
        self.assertEqual(self.call("read_replies", thread_id="T03", after_seq=1).status, "EMPTY")
        self.assertEqual(self.call("read_replies", thread_id="other").status, "ERROR")
        data = self.check(extra=messages.evidence_refs).data
        self.assertIn("R05", data["rule_ids"])
        self.assertEqual(data["verdict"], "UNKNOWN")
        self.assertEqual(len(data["fees"]), 2)
        refs = data["evidence_refs"]
        compared = self.call("compare_terms", topics=["MANAGEMENT"], evidence_refs=refs)
        self.assertTrue(compared.data["comparisons"][0]["needs_review"])
        self.assertEqual(compared.data["comparisons"][0]["sources"][0]["terms"][0]["rate_bps"], 800)
        def draft(question):
            return self.call("draft_inquiry", questions=[question], evidence_refs=refs)
        self.assertEqual(draft("请提供补充页").data, draft("请提供补充页").data)
        self.assertEqual(draft("我的预算是3200元，能否减免？").status, "ERROR")

    def test_waivers_and_wrong_document(self):
        doc = Waiver(document_ref="D1", listing_id="H03", lease_id="L03", source_version="demo-v1",
                     lease_months=12, expires_at=self.now + timedelta(minutes=5),
                     waived_kinds=("MANAGEMENT",), quote="签一年托管费全免，宽带照收。")
        self.build(docs=[doc])
        self.assertEqual(self.bill(self.review(self.check().data))["monthly_fen"], 323200)
        both = doc.model_copy(update={"waived_kinds": ("MANAGEMENT", "INTERNET"), "quote": "两费全免"})
        self.build(docs=[both])
        self.assertEqual(self.bill(self.review(self.check().data))["monthly_fen"], 311200)
        for change in (dict(expires_at=self.now), dict(lease_months=6), dict(lease_id="L02"),
                       dict(source_version="old"), dict(listing_id="H01")):
            self.build(docs=[doc.model_copy(update=change)])
            data = self.check().data
            self.assertEqual(data["verdict"], "UNKNOWN")
            self.assertEqual(len(data["fees"]), 2)

    def test_expired_or_superseded_evidence(self):
        first = self.check().data
        current = self.check().data
        with self.assertRaises(ValueError):
            self.review(first)
        current["fees"].clear()
        self.assertEqual(len(self.review(current).fees), 2)
        with self.assertRaises(ValueError):
            self.tools.fee_review(current["audit_ref"], expires_at=self.now)

    def test_attachment_not_received(self):
        reply = Reply(session_id=self.task.session_id, listing_id="H03", thread_id="T03",
                      seq=2, speaker="房东", at=self.now, text="托管免，发你了", reply_ref="M2",
                      attachment_refs=("NOT-RECEIVED",))
        self.build(replies=[reply])
        self.assertIn("reply_refs", self.check().data["missing_fields"])
        messages = self.call("read_replies", thread_id="T03")
        data = self.check(extra=messages.evidence_refs).data
        self.assertIn("attachment.NOT-RECEIVED", data["missing_fields"])
        self.assertEqual(data["verdict"], "UNKNOWN")
        self.assertEqual(len(data["fees"]), 2)

    def test_unconfirmed_waiver_not_applied(self):
        reply = Reply(session_id=self.task.session_id, listing_id="H03", thread_id="T03",
                      seq=3, speaker="房东", at=self.now, text="托管费可以免", reply_ref="M3")
        self.build(replies=[reply])
        messages = self.call("read_replies", thread_id="T03")
        data = self.check(extra=messages.evidence_refs).data
        self.assertIn("R05", data["rule_ids"])
        self.assertEqual(self.bill(self.review(data))["monthly_fen"], 346400)

    def test_optional_fee_moved_clause_and_alias(self):
        self.build(texts=["每月按当月租金的8%支付管理费，宽带费可选，首月费用签约时缴纳。"])
        data = self.check().data
        self.assertEqual(data["verdict"], "CLEAR")
        self.assertEqual([f["kind"] for f in data["fees"]], ["MANAGEMENT"])
        self.assertEqual(self.bill(self.review(data))["monthly_fen"], 334400)
