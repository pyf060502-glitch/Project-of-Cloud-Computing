"""B 的独立修复验收。当前宿主允许遗漏硬条件时应明确报错，修复后须全部通过。

python -m unittest discover -s tests -p repro_p0_01.py -v
"""

import unittest

from rental.application import WORK_EXAMPLE
from test_business_safety import HARD_REQUIREMENTS, run_query


class OmittedRequirements(unittest.TestCase):
    def test_incomplete_model_proposal_cannot_finalize(self):
        for condition in HARD_REQUIREMENTS:
            with self.subTest(condition=condition):
                report = run_query(WORK_EXAMPLE + "，" + condition, subset=True)
                ids = [item["listing_id"] for item in report["recommendations"]]
                self.assertNotEqual(report["status"], "COMPLETE", f"遗漏 {condition} 后推荐了 {ids}")
                self.assertFalse(ids, "不能发布未经硬条件核验的推荐")
                self.assertIn(report["status"], {"WAITING", "BLOCKED", "PARTIAL"})
