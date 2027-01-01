"""正式调度下验证租约补充材料、语义证据、核费与推荐。"""

import json
import os
import unittest
from importlib.util import find_spec
from unittest.mock import Mock, patch

from rental.agents.model import ModelResponse
from rental.lease_audit import SchoolExtractor, run_audit
from rental.tools.lease_extraction import Candidate


TEXT = "签约时乙方须每月支付宽带费贰佰贰拾元"
ATTRS = dict(kind="INTERNET", value="贰佰贰拾元", period="MONTHLY",
             timing="SIGNING", obligation="REQUIRED")


class AuditFlowTests(unittest.TestCase):
    def test_scope_isolation_and_repricing(self):
        for flow in ("find", "work"):
            with self.subTest(flow=flow):
                engine = Mock()
                engine.extract.return_value = [Candidate(TEXT, 0, len(TEXT), **ATTRS)]
                result = run_audit("H05", (TEXT,), flow=flow, extractor=engine)
                engine.extract.assert_called_once_with(TEXT)
                self.assertEqual(result["verdict"], "CLEAR")
                self.assertEqual((result["monthly_fen"], result["upfront_fen"]), (323200, 582000))
                self.assertEqual(result["recommendations"], ["H07", "H08"])
                self.assertEqual(result["budget"]["monthly"]["margin_fen"], -3200)
                if flow == "find":
                    self.assertEqual([(c["before_fen"], c["after_fen"]) for c in result["changes"]],
                                     [(None, 301200), (301200, 323200)])
                evidence = next(e for e in result["evidence"] if e["locator"] == "补充1")
                self.assertEqual(result["fees"][0]["evidence_refs"], [evidence["ref"]])
                self.assertEqual(evidence["semantic"]["spans"][0]["end"], len(TEXT))
                offline = run_audit("H05", (TEXT,), flow=flow)
                self.assertEqual(offline["verdict"], "UNKNOWN")
                self.assertIsNone(offline["monthly_fen"])
                self.assertNotIn("H05", offline["recommendations"])
                engine.extract.assert_called_once()

    def test_preserves_existing_fees_and_blocks(self):
        engine = Mock()
        result = run_audit("H03", ("签约时一次性支付清洁费50元。",), extractor=engine)
        self.assertEqual((result["monthly_fen"], result["upfront_fen"]), (346400, 620200))
        result = run_audit("H02", ("无需办理租金贷。",), extractor=engine)
        self.assertEqual(result["verdict"], "BLOCK")
        engine.extract.assert_not_called()

    @patch.dict(os.environ, {"ECNU_API_KEY": "", "DEEPSEEK_API_KEY": "unrelated"})
    def test_permissions_and_input(self):
        for text in (TEXT, "乙方电话 138 1234 5678", "合同含微信号"):
            with self.assertRaises(ValueError):
                SchoolExtractor("ecnu-plus", (text,))
        for key, clauses in (("H05", ("",)), ("H05", (TEXT,) * 5), ("unknown", (TEXT,))):
            with self.assertRaises(ValueError):
                run_audit(key, clauses)

    @unittest.skipUnless(find_spec("langextract"), "需要 LangExtract SDK")
    @patch.dict(os.environ, {"ECNU_API_KEY": "test-only"})
    @patch("rental.lease_audit.ChatClient.complete")
    def test_school_sdk_success_and_timeout(self, complete):
        payload = dict(extractions=[dict(fee=TEXT, fee_attributes=ATTRS)])
        complete.return_value = ModelResponse(content=json.dumps(payload, ensure_ascii=False),
                                              model="ecnu-plus", input_tokens=150, output_tokens=30)
        engine = SchoolExtractor("ecnu-plus", (TEXT,))
        result = run_audit("H05", (TEXT,), extractor=engine)
        self.assertEqual(result["monthly_fen"], 323200)
        self.assertEqual(result["extraction"]["calls"], 1)
        self.assertNotIn("中关村", str(complete.call_args))
        self.assertNotIn("test-only", str(result))
        complete.side_effect = TimeoutError("private")
        failed = run_audit("H05", (TEXT, TEXT), extractor=SchoolExtractor("ecnu-plus", (TEXT,)))
        self.assertEqual(failed["verdict"], "UNKNOWN")
        self.assertTrue(failed["extraction"]["stopped"])
        self.assertEqual(failed["extraction"]["calls"], 1)
        self.assertNotIn("private", str(failed))
        self.assertNotIn("H05", failed["recommendations"])
        with self.assertRaises(ValueError):
            SchoolExtractor("ecnu-plus", ("乙方电话 138 1234 5678",))
