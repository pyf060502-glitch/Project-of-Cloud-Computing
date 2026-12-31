"""离线验收。期望答案只存在于评测端，业务代码不导入此模块。"""

import json
import sys
from dataclasses import dataclass

from rental.application import create_harness


@dataclass(frozen=True)
class Case:
    name: str
    kwargs: dict
    expected: tuple[str, ...]
    status: str = "COMPLETE"


CASES = (
    Case("按证据选择", {}, ("H07", "H05")),
    Case("合同先到", {"contract": "first"}, ("H07", "H05")),
    Case("合同后到", {"contract": "late"}, ("H07", "H05")),
    Case("通勤上限收紧", {"query": "中关村，月总3200，通勤30分钟，找两套"}, ("H07",), "PARTIAL"),
    Case("缺少地点", {"raw": True}, (), "PARTIAL"),
    Case("工具额度不足", {"max_tools": 2}, (), "BLOCKED"),
    Case("首批够用即停", {"query": "望京，月总3200，签约15000，找两套"}, ("H01", "H05")),
    Case("查完全量再排", {"query": "望京，月总3200，签约15000，找两套", "exhaustive": True}, ("H06", "H01")),
)


def evaluate(case: Case) -> dict:
    engine = create_harness(**case.kwargs)
    report = engine.run()
    rows, trace, usage = report["recommendations"], report["trace"], report["metrics"]
    ids = tuple(r["listing_id"] for r in rows)
    c = engine.host.constraints
    violations = sum(r["monthly_fen"] > c.budget.monthly_fen or r["upfront_fen"] > c.budget.upfront_fen
                     or r["commute_min"] > c.work["commute_limit_min"] for r in rows)
    unsupported = sum(not r["evidence_refs"] or not set(r["evidence_refs"]) <= engine.host.evidence.keys()
                      for r in rows)
    checks = {
        "状态": report["status"] == case.status,
        "名单与顺序": ids == case.expected,
        "硬条件": violations == 0,
        "证据": unsupported == 0,
        "预算": usage["tools"] <= engine.host.max_tools and usage["dispatches"] <= engine.host.max_steps,
    }
    if case.kwargs.get("contract") == "first":
        checks["不做暂算"] = all(t["action"] not in {"estimate", "revise"} for t in trace)
    if case.kwargs.get("contract") == "late":
        revised = [t for t in trace if t["action"] == "revise"]
        checks["仅复算漏费房源"] = (len(revised) == 1 and revised[0]["tools"] == ["calculate_cost"]
                              and [(c["listing_id"], c["before_fen"], c["after_fen"])
                                   for c in revised[0]["changes"]] == [("H03", 311200, 346400)])
    if case.kwargs.get("raw"):
        checks["未猜测地点"] = report["gaps"] == ["place_id"] and "lookup_commute" not in usage["tools_by_name"]
    if case.kwargs.get("exhaustive"):
        checks["遍历结束"] = report["exhausted"]
    return dict(name=case.name, ids=ids, status=report["status"], dispatches=usage["dispatches"],
                tools=usage["tools"], duration_ms=usage["elapsed_ms"], violations=violations,
                unsupported=unsupported, failures=[name for name, ok in checks.items() if not ok])


def main() -> int:
    rows = [evaluate(case) for case in CASES]
    passed = sum(not row["failures"] for row in rows)
    if "--json" in sys.argv:
        print(json.dumps(dict(mode="offline", passed=passed, total=len(rows), cases=rows), ensure_ascii=False))
    else:
        for r in rows:
            result = "FAIL " + "、".join(r["failures"]) if r["failures"] else "PASS"
            ids = ", ".join(r["ids"]) or "无推荐"
            print(f"{result}  {r['name']}  {r['status']}  {ids}  "
                  f"{r['dispatches']} 次派发 / {r['tools']} 次工具 / {r['duration_ms']} ms")
        print(f"离线场景 {passed}/{len(rows)}  硬条件违规 {sum(r['violations'] for r in rows)}  "
              f"缺引用 {sum(r['unsupported'] for r in rows)}")
    return int(passed != len(rows))


if __name__ == "__main__":
    raise SystemExit(main())
