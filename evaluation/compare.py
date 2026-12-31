"""教学快照的配对离线验收。每例每策略各一次，不推断真实模型效果或费用。"""

import json
import sys

from rental.application import create_harness

CASES = ("正常筛选", "中途收紧通勤", "无依据月总")
STRATEGIES = ("dynamic", "round_robin")
CONFIG = dict(contract="auto", max_steps=20, max_tools=60, exhaustive=True, live=False)
FARES = dict(zip(("H01", "H02", "H03", "H04", "H05", "H06", "H07", "H08"),
                 (35, 30, 40, 48, 38, 65, 28, 42)))
BILLS = {"H03": (346400, 615200), "H05": (301200, 560000),
         "H07": (289200, 536000), "H08": (314200, 586000)}


def evidence(report: dict, records: dict, tight: bool) -> dict:
    """分母固定为八条通勤、H02 风险和应核定的关键账单，缺失项保留为空。"""
    rows = {r["listing_id"]: r for group in ("items", "excluded") for r in report["ranking"][group]}
    needed = dict.fromkeys([k + ".trip" for k in FARES] + ["H02.risk"] +
                           [k + ".bill" for k in (["H07"] if tight else BILLS)])
    for key, row in rows.items():
        for ref in row["evidence_refs"]:
            record = records.get(ref, {})
            call, result = record.get("call", {}), record.get("result", {})
            if (call.get("session_id") != report["session_id"] or call["args"].get("listing_id") != key
                    or result.get("status") != "OK" or ref not in result["evidence_refs"]
                    or result["call_id"] != call["call_id"]):
                continue
            data = result["data"]
            info = dict(ref=ref, tool=call["name"], version=call["constraint_version"], call_id=call["call_id"])
            if (call["name"] == "lookup_commute" and data["listing_id"] == key
                    and data["source_version"] == report["source"] and data["destination"] == "ZGC"
                    and data["commute_min"] == row["commute_min"] == FARES[key]):
                needed[key + ".trip"] = dict(info, minutes=data["commute_min"])
            if (call["name"] == "calculate_cost" and key + ".bill" in needed and data["cost_ref"] == ref
                    and record["listing"]["source_version"] == report["source"]
                    and data["listing_id"] == key and data["basis"] == "REVIEWED"
                    and (data["monthly_fen"], data["upfront_fen"]) == BILLS[key]
                    and (row["monthly_fen"], row["upfront_fen"]) == BILLS[key]):
                needed[key + ".bill"] = dict(info, monthly_fen=data["monthly_fen"], upfront_fen=data["upfront_fen"])
            if (key == "H02" and call["name"] == "read_clauses" and data["version"] == report["source"]
                    and set(row["rule_ids"]) == {"R02", "R03"}):
                refs = {c["clause_id"]: c["evidence_ref"] for c in data["clauses"]}
                if (set(refs) == {"1", "3"} and set(refs.values()) <= set(row["evidence_refs"])
                        and all(records.get(r) == record for r in refs.values())):
                    needed["H02.risk"] = dict(info, clause_refs=refs)
    return needed


def evaluate(case: str, strategy: str) -> dict:
    tight, wrong = case == CASES[1], case == CASES[2]
    h = create_harness(strategy=strategy, **CONFIG)
    if tight or wrong:
        while h.status == "RUNNING":
            h.step()
            if h.status == "RUNNING" and h.trace and h.trace[-1]["action"] == "estimate":
                if tight:
                    h.tighten_commute(30)
                else:
                    h.dispute_monthly("H03", 290000)
                break
    report = h.run()
    proof = evidence(report, h.host.evidence, tight)
    covered = sum(bool(v) for v in proof.values())
    stats, events = report["metrics"], [e for e in report["events"] if e["kind"] != "IDLE"]
    expected = ["H07"] if tight else ["H07", "H05", "H08"]
    checks = {
        "状态": report["status"] == ("PARTIAL" if tight else "COMPLETE") and report["exhausted"],
        "合格排序": [r["listing_id"] for r in report["ranking"]["items"]] == expected,
        "推荐": report["recommendations"] == report["ranking"]["items"][:2],
        "证据": covered == len(proof),
        "轮次和工具预算": stats["dispatches"] + stats["idle_turns"] <= CONFIG["max_steps"]
                         and stats["tools"] <= CONFIG["max_tools"],
    }
    if tight:
        checks["条件变更"] = ([e["kind"] for e in events] == ["COMMUTE_CHANGED"]
                          and report["constraints"]["work"]["commute_limit_min"] == 30
                          and report["trace"][-1]["version"] == 2
                          and stats["tools_by_name"].get("lookup_commute") == 8)
    if wrong:
        d = report["disputes"].get("H03", {})
        checks["错误未传播"] = ([e["kind"] for e in events] == ["UNVERIFIED_AMOUNT", "REJECTED"]
                           and d.get("status") == "REJECTED" and d["claimed_fen"] == 290000
                           and d["actual_fen"] == 346400 and d["cost_ref"] == events[-1]["cost_ref"]
                           == (proof["H03.bill"] or {}).get("ref")
                           and all(c["after_fen"] != 290000 for t in report["trace"]
                                   for c in t["changes"] if c["listing_id"] == "H03"))
    return dict(case=case, strategy=strategy, report=report, evidence=proof, covered=covered,
                error_rejected=checks.get("错误未传播"), failures=[k for k, ok in checks.items() if not ok])


def main() -> int:
    runs = [evaluate(c, s) for c in CASES for s in STRATEGIES]
    passed = sum(not r["failures"] for r in runs)
    if "--json" in sys.argv:
        print(json.dumps(dict(mode="offline", config=CONFIG, passed=passed, total=len(runs), runs=runs),
                         ensure_ascii=False))
    else:
        for r in runs:
            m = r["report"]["metrics"]
            result = "FAIL " + "、".join(r["failures"]) if r["failures"] else "PASS"
            rejected = {True: "是", False: "否", None: "N/A"}[r["error_rejected"]]
            print(f"{result} {r['case']} {r['strategy']}  证据 {r['covered']}/{len(r['evidence'])}  "
                  f"纠错 {rejected}  派发 {m['dispatches']} 空转 {m['idle_turns']} 工具 {m['tools']} "
                  f"模型 {m['model_calls']} 输入/输出 token {m['input_tokens']}/{m['output_tokens']} "
                  f"{m['elapsed_ms']} ms")
        print(f"离线脚本 {passed}/{len(runs)}，每组各一次。真实模型费用及误拦率 N/A。")
    return int(passed != len(runs))


if __name__ == "__main__":
    raise SystemExit(main())
