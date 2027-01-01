"""离线验收。输入为已授权的 Scout 候选范围，统计不包含生成数据的时间。"""

import argparse
from dataclasses import replace
from datetime import timedelta
import json
from pathlib import Path
import random
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from rental.adapters.demo import COMMUTE_PERIOD, load_snapshot
from rental.schemas import Constraints
from rental.tools.batch import Plan, PricingSession
from rental.tools.listings import demo_ads
from test_ranking import BASE, NOW, SESSION, shuffled_snapshot, task


def inventory(size, seed=202701):
    rng = random.Random(seed)
    source, _ = shuffled_snapshot(load_snapshot(), size, seed)
    rows, leases, routes = {}, {}, {}
    clauses = (
        "房东直租，押付方式按挂牌约定。",
        "签约时乙方须每月支付宽带费{amount}元。",
        "入住后每月支付物业费{amount}元。",
        "签约时一次性支付清洁费{amount}元。",
        "必须办理租金贷方可入住。",
        "转租未取得书面授权。",
        "每月另收管理费，金额待定。",
    )
    for key, row in source.listings.items():
        spec = row.spec.model_copy(update=dict(kitchen=rng.choice([True, False]), lift=rng.choice([True, False]),
                                               bedrooms=rng.choices([1, 2], [9, 1])[0]))
        rows[key] = row.model_copy(update=dict(
            name="模拟住宅" + key, rent_fen=rng.randrange(1850, 3751, 10)*100,
            utilities_fen=rng.choice([8000, 12000, 16000]), deposit_months=1,
            prepay_months=rng.choices([1, 3], [8, 2])[0], broker_fen=0, spec=spec, missing_fields=()))
        text = rng.choices(clauses, [35, 21, 12, 10, 8, 7, 7])[0].format(amount=rng.randint(50, 600))
        leases[key] = source.leases[key].model_copy(update=dict(clauses=(("1", text),)))
    for index, fare in source.commutes.items():
        routes[index] = fare.model_copy(update=dict(fare_fen=rng.randint(2, 8)*100,
                                                    commute_min=rng.randint(12, 68)))
    return replace(source, listings=rows, commutes=routes, leases=leases, raw_rows={})


def session():
    return PricingSession(SESSION, ttl=timedelta(minutes=10))


def evaluate(snapshot, plan, *, engine=None, constraints=BASE, version=1, now=NOW, scope=None):
    def issue(role, inputs, refs):
        msg = task(role, inputs, constraints, version, refs)
        msg.payload["budget_left"]["deadline"] = (now + timedelta(minutes=5)).isoformat()
        return msg

    if scope is None:
        scope = [(ad, f"row-{ad.listing.source_row}") for ad in demo_ads(snapshot)]
    return (engine or session()).evaluate(snapshot, scope, Constraints(**constraints),
                                          version=version, now=now, issue=issue, plan=plan)


def signature(items):
    return [{k: v for k, v in item.items() if k != "evidence_refs"} for item in items]


def expected_costs(snapshot):
    """仅用于生成器的七类虚构条款。独立核算全体房源，检查误收及漏收。"""
    import re
    expected = {}
    home, work, budget = BASE["home"], BASE["work"], BASE["budget"]
    for key, row in snapshot.listings.items():
        fare = snapshot.commutes[key, "ZGC", COMMUTE_PERIOD]
        text = snapshot.leases[key].clauses[0][1]
        match = re.search(r"(\d+)元", text)
        extra = int(match[1])*100 if match else 0
        monthly = row.rent_fen + row.utilities_fen + 2*work["days_per_month"]*fare.fare_fen
        monthly += extra if "每月" in text else 0
        upfront = row.rent_fen*(row.deposit_months + row.prepay_months) + row.broker_fen
        upfront += extra if "签约时" in text else 0
        if (monthly > budget["monthly_fen"] or upfront > budget["upfront_fen"]
                or fare.commute_min > work["commute_limit_min"]
                or any(getattr(row.spec, k) != home[k] for k in ("bedrooms", "rental_type", "private_bath"))
                or row.state != "AVAILABLE" or row.available_from.isoformat() > home["move_in"]
                or any(phrase in text for phrase in ("租金贷", "未取得", "待定"))):
            continue
        expected[key] = monthly, upfront, fare.commute_min
    return expected


def violations(snapshot, items):
    expected = expected_costs(snapshot)
    return [r["listing_id"] for r in items if expected.get(r["listing_id"]) !=
            (r["monthly_fen"], r["upfront_fen"], r["commute_min"])]


def benchmark(size, seed, target, memory=False):
    snapshot = inventory(size, seed)
    expected_ids = set(expected_costs(snapshot))
    warm = session()
    for mode in ("full", "batch", "top", "warm"):
        plan = Plan(mode="top" if mode == "warm" else mode, target=target)
        if memory:
            import tracemalloc
            tracemalloc.start()
        result = evaluate(snapshot, plan, engine=warm if plan.mode == "top" else None)
        peak = None
        if memory:
            peak = round(tracemalloc.get_traced_memory()[1] / 1048576, 2)
            tracemalloc.stop()
        items = result["ranking"]["items"]
        if mode == "full":
            baseline = signature(items)
        expected = baseline if plan.mode != "top" else baseline[:target]
        actual = signature(items if plan.mode != "top" else result["recommendations"])
        errors = violations(snapshot, items)
        missing = expected_ids - {i["listing_id"] for i in items} if plan.mode != "top" else None
        stats = result["stats"]
        print(json.dumps(dict(size=size, mode=mode, stop=result["stop"], peak_alloc_mib=peak, eligible_checked=len(items),
                              compared=len(actual), consistent=actual == expected, violations=len(errors),
                              missed=None if missing is None else len(missing),
                              pages=stats["pages"], batches=len(stats["batches"]), calls=stats["tool_calls"],
                              by_tool=stats["calls"], hit_rate=round(stats["hit_rate"], 4),
                              seconds=round(stats["elapsed_s"], 3), cpu=round(stats["cpu_s"], 3),
                              first=None if stats["first_result_s"] is None else round(stats["first_result_s"], 3),
                              peak_batch=stats["peak_batch"], cache_entries=stats["cache_entries"])), flush=True)
        if actual != expected or errors or missing or not result["top_complete"]:
            raise RuntimeError(f"验收失败：{size}, {mode}, {errors[:5]}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[100, 500, 1000])
    parser.add_argument("--seed", type=int, default=202701)
    parser.add_argument("--target", type=int, default=10)
    parser.add_argument("--memory", action="store_true", help="额外跟踪 Python 分配峰值，耗时不与普通测试混用")
    args = parser.parse_args()
    if min(args.sizes) < 1 or max(args.sizes) > 90000 or args.target < 1:
        parser.error("样本量须在 1 至 90000 之间，推荐条数须为正数")
    for size in args.sizes:
        benchmark(size, args.seed, args.target, args.memory)
