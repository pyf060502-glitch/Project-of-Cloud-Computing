import unittest

from rental.requirements import parse_query


class QueryTests(unittest.TestCase):
    def test_only_explicit_fields(self):
        self.assertEqual(parse_query("帮我找两套中关村附近的房子，每月总支出不能超过 3200 元。"),
                         dict(count=2, destination="中关村", monthly=3200))
        self.assertEqual(parse_query("望京"), {"destination": "望京"})
        self.assertEqual(parse_query("找一套，单程 40 分钟以内"), {"count": 1, "commute": 40})
        self.assertEqual(parse_query(""), {})

    def test_full_queries(self):
        self.assertEqual(parse_query("我在中关村上班，通勤最多45分钟，月总预算3200元，签约最多1万元，找两套"),
                         dict(destination="中关村", commute=45, monthly=3200, upfront=10000, count=2))
        self.assertEqual(parse_query("我在望京工作，月总支出上限３，５００元，签约时最多1.5万，单程通勤不超50分钟，找3套"),
                         dict(destination="望京", commute=50, monthly=3500, upfront=15000, count=3))

    def test_duplicate_and_conflicting_constraints(self):
        self.assertEqual(parse_query("签约1万元，签约一万"), {"upfront": 10000})
        for text in ("中关村，望京", "月总预算3000元，月总支出3200元", "找1套，找两套",
                     "通勤40分钟，单程50分钟", "签约一万，签约最多12000元"):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, "冲突"):
                parse_query(text)

    def test_do_not_discard_unsupported_constraints(self):
        for extra in ("能养宠物", "赶上末班车", "周六约看房", "不要中关村", "月租3000元",
                      "预算三千左右", "通勤半小时", "每月总支出3200元上下", "不接受隔断", "找0套"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                parse_query("我在中关村上班，月总支出3200元，" + extra)
