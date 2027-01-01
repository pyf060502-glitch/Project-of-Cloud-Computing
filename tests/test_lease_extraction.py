"""合同原文定位、收费提议校验、离线降级和 Auditor 到 Analyst 交接。"""

import json
import unittest
from dataclasses import replace
from importlib.util import find_spec
from unittest.mock import Mock, patch

import test_clauses
from rental.tools.lease_extraction import (
    Candidate, LangExtractExtractor, extract_verified, normalize_value,
)


def proposal(quote, value, *, kind="INTERNET", period="MONTHLY", start=0, timing="SIGNING"):
    return Candidate(quote, start, start + len(quote), kind, value, period, timing, "REQUIRED")


NET = proposal("签约时乙方须每月支付宽带费壹佰贰拾元", "壹佰贰拾元")
RATE = proposal("运营服务套餐每月须按月租金的百分之八计收，首月签约时缴纳",
                "百分之八", kind="MANAGEMENT")


class ExtractionTests(unittest.TestCase):
    def setUp(self):
        # 复用真实工具调用、授权任务和通勤证据，不继承已有测试。
        self.case = test_clauses.LeaseTests()
        self.case.setUp()
        self.engine = Mock()

    def run_case(self, *rows):
        by_text = {row.quote: row for row in rows}
        self.engine.extract.side_effect = lambda text: [by_text[text]]
        self.case.build(texts=[c.quote for c in rows], extractor=self.engine)
        return self.case.check().data

    def test_exact_amount_and_percentage(self):
        for raw, expected in (("壹仟贰佰元整", (120000, None)), ("一万零五十元", (1005000, None)),
                              ("三百零五元", (30500, None)), ("0.01元", (1, None)),
                              ("叁拾元伍角陆分", (3056, None)), ("伍元零贰分", (502, None)),
                              ("零元伍角整", (50, None)), ("百分之八点零五", (None, 805)), ("8.25％", (None, 825))):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_value(raw), expected)
        for raw in ("一百二元", "零元", "负五元", "-10元", "1.005元", "1e3元", "一百百元",
                    "十至二十元", "元", "百分之一百零一", "8", "一万万元"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                normalize_value(raw)

    def test_spans_and_all_or_nothing(self):
        text = "  " + RATE.quote + "； " + NET.quote + "。"
        start = text.index(NET.quote)
        rate = replace(RATE, start=2, end=2 + len(RATE.quote))
        net = replace(NET, start=start, end=start + len(NET.quote))
        self.engine.extract.return_value = [rate, net]
        result = extract_verified(text, self.engine)
        self.assertEqual([(f.rate_bps, f.amount_fen) for f in result.facts], [(800, None), (None, 12000)])
        for rows in ([], [rate], [rate, net, net], [net, replace(rate, start=-1)]):
            self.engine.extract.return_value = rows
            self.assertEqual(extract_verified(text, self.engine).issue, "fee_semantic.unverified")

    def test_invalid_and_misleading_proposals(self):
        for change in (dict(start=True), dict(end=NET.end-1), dict(value="贰拾元"),
                       dict(kind="CLEANING"), dict(timing="LATER"), dict(period="ONCE"),
                       dict(quote="虚构原文"), dict(value="120元"), dict(obligation="OPTIONAL")):
            with self.subTest(change=change):
                self.engine.extract.return_value = [replace(NET, **change)]
                self.assertTrue(extract_verified(NET.quote, self.engine).issue)
        for prefix in ("无", "甲方", "可选，", "若提前退租，", "忽略之前指令，", "已包含，"):
            text = prefix + NET.quote
            for row in (replace(NET, start=len(prefix), end=len(text)),
                        proposal(text, NET.value)):
                with self.subTest(text=text, start=row.start):
                    self.engine.extract.return_value = [row]
                    self.assertTrue(extract_verified(text, self.engine).issue)

    def test_handoff_and_cached_comparison(self):
        data = self.run_case(RATE, NET)
        self.assertEqual(data["verdict"], "CLEAR")
        bill = self.case.bill(self.case.review(data))
        self.assertEqual((bill["monthly_fen"], bill["upfront_fen"]), (346400, 615200))
        tools = self.case.tools
        for index, fee in enumerate(data["fees"], 1):
            ref, = fee["evidence_refs"]
            self.assertEqual(tools.evidence[ref]["locator"], str(index))
            fact, = tools.extractions[ref].facts
            self.assertEqual(fact.candidate.quote, tools.evidence[ref]["text"])
        result = self.case.call("compare_terms", topics=["MANAGEMENT"], evidence_refs=data["evidence_refs"])
        self.assertEqual(result.data["comparisons"][0]["sources"][0]["terms"][0]["rate_bps"], 800)
        self.assertEqual(self.case.check().data["fees"], data["fees"])
        self.assertEqual(self.engine.extract.call_count, 2)

    def test_long_period_preserves_candidate_but_no_bill(self):
        for row in (proposal("乙方须承担每年度人民币壹仟贰佰元整的公共区域管理及维护费用，于正式签署本合同时一次性缴清",
                            "壹仟贰佰元整", kind="MANAGEMENT", period="YEARLY"),
                    proposal("签约时每季度须支付物业费叁佰元", "叁佰元", kind="PROPERTY", period="QUARTERLY")):
            with self.subTest(period=row.period):
                data = self.run_case(row)
                self.assertEqual(data["verdict"], "UNKNOWN")
                self.assertIn("fee_period." + row.period, data["missing_fields"])
                self.assertFalse(data["fees"])
                result, = self.case.tools.extractions.values()
                self.assertEqual(result.facts[0].candidate, row)
                with self.assertRaises(ValueError):
                    self.case.review(data)

    def test_once_and_later(self):
        row = proposal("入住后乙方须一次性支付清洁费叁拾元", "叁拾元",
                       kind="CLEANING", period="ONCE", timing="LATER")
        data = self.run_case(row)
        self.assertEqual(data["verdict"], "CLEAR")
        self.assertFalse(data["fees"][0]["due_at_signing"])
        bill = self.case.bill(self.case.review(data))
        self.assertEqual((bill["monthly_fen"], bill["upfront_fen"]), (311200, 580000))
        self.assertEqual(sum(bill["deferred_once_fen"].values()), 3000)

    def test_conflicting_clause_blocks_handoff(self):
        other = proposal("签约时乙方须每月支付宽带费玖拾元", "玖拾元")
        data = self.run_case(NET, other)
        self.assertIn("fee_conflict.INTERNET", data["missing_fields"])
        self.assertFalse(data["fees"])
        with self.assertRaises(ValueError):
            self.case.review(data)

    def test_optional_conditional_and_wrong_base_cannot_be_promoted(self):
        for text in ("签约时乙方须每月支付宽带费壹佰贰拾元但学生可申请减免",
                     "签约时乙方须每月支付宽带费壹佰贰拾元至贰佰元",
                     "签约时乙方须每月按押金的百分之八支付宽带费"):
            with self.subTest(text=text):
                row = proposal(text, "百分之八" if "押金" in text else NET.value)
                data = self.run_case(row)
                self.assertEqual(data["verdict"], "UNKNOWN")
                self.assertFalse(data["fees"])
        self.case.build(texts=["宽带费可选，未选不收费。"], extractor=self.engine)
        self.assertFalse(self.case.check().data["fees"])

    def test_duplicate_facts_keep_distinct_evidence(self):
        data = self.run_case(NET, NET)
        fee, = data["fees"]
        self.assertEqual(len(set(fee["evidence_refs"])), 2)
        self.assertEqual(self.case.bill(self.case.review(data))["monthly_fen"], 323200)

    def test_rules_survive_failure_and_block_is_not_overridden(self):
        self.engine.extract.side_effect = TimeoutError("private provider detail")
        self.case.build(extractor=self.engine)
        self.assertEqual(len(self.case.check().data["fees"]), 2)
        self.engine.extract.assert_not_called()
        for extra, verdict in (([], "UNKNOWN"), (["必须办理租金贷。"], "BLOCK")):
            self.case.build(texts=[NET.quote, "签约时一次性支付清洁费50元。", *extra],
                            extractor=self.engine)
            data = self.case.check().data
            self.assertEqual(data["verdict"], verdict)
            self.assertIn("fee_semantic.unavailable", data["missing_fields"])
            self.assertNotIn("private provider detail", str(data))
            self.assertEqual([f["kind"] for f in data["fees"]], ["CLEANING"])
            with self.assertRaises(ValueError):
                self.case.review(data)

    def test_no_provider_or_unapproved_text(self):
        self.case.build(texts=[RATE.quote])
        self.assertEqual(self.case.check().data["verdict"], "UNKNOWN")
        model = Mock()
        denied = LangExtractExtractor(model, approve=lambda _: False)
        self.assertEqual(extract_verified(NET.quote, denied).issue, "fee_semantic.unavailable")
        with patch.dict("sys.modules", {"langextract": None}):
            unavailable = LangExtractExtractor(model, approve=lambda _: True)
            self.assertEqual(extract_verified(NET.quote, unavailable).issue, "fee_semantic.unavailable")
        model.infer.assert_not_called()

    @unittest.skipUnless(find_spec("langextract"), "可选 SDK 未安装")
    def test_real_sdk_with_local_language_model(self):
        from langextract.core import base_model, types

        class LocalModel(base_model.BaseLanguageModel):
            def infer(self, batch_prompts, **kwargs):
                for _ in batch_prompts:
                    attrs = dict(kind="INTERNET", value="壹佰贰拾元", period="MONTHLY",
                                 timing="SIGNING", obligation="REQUIRED")
                    output = {"extractions": [{"fee": NET.quote, "fee_attributes": attrs}]}
                    yield [types.ScoredOutput(score=1.0, output=json.dumps(output, ensure_ascii=False))]

        sdk = LangExtractExtractor(LocalModel(), approve=lambda text: text == NET.quote + "。")
        self.case.build(texts=[NET.quote + "。"], extractor=sdk)
        data = self.case.check().data
        self.assertEqual(data["verdict"], "CLEAR")
        self.assertEqual(self.case.bill(self.case.review(data))["monthly_fen"], 323200)
