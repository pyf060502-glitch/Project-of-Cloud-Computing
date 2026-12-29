"""检查样例、执行找房或读取已归档的运行报告。"""

import argparse
import json
import sqlite3

from .adapters.demo import load_demo


def show(report: dict) -> None:
    c, m = report["constraints"], report["metrics"]
    mode = "模型服务 · 模拟工具" if report["mode"] == "live" else "离线模拟 · 无真实模型"
    place = "模拟地点编号" if report["simulated_places"] else "原始地点数据"
    print(f"{mode} · {place} · {report['strategy']} · 会话 {report['session_id']}")
    print(f"{c['work']['destination']} | 找 {report['count']} 套 | 月总 ≤ {c['budget']['monthly_fen']//100} 元"
          f" | 签约 ≤ {c['budget']['upfront_fen']//100} 元 | 通勤 ≤ {c['work']['commute_limit_min']} 分钟")
    print("教学设定 · 2027-02-01 入住，整租一居独卫，每月通勤 22 天，偏好独立厨房和电梯")
    for item in report["trace"]:
        print(f"{item['turn']:02} 管家 → {item['role']:7} {item['reason']} · {item['status']} "
              f"· {len(item['tools'])} 次工具调用")
        for change in item["changes"]:
            before, after = change["before_fen"], change["after_fen"]
            if before is not None and before != after:
                print(f"   {change['listing_id']} 月总 {before/100:.2f} → {after/100:.2f} 元")
    print(report["status"], report["reason"])
    if report["recommendations"] and not report["exhausted"]:
        print("尚有未搜索的候选。本次只比较已核验房源，使用 --all 可查完整个教学范围。")
    for row in report["recommendations"]:
        print(f"{row['listing_id']} {row['name']} · 月总 {row['monthly_fen']/100:.2f} 元 · "
              f"签约 {row['upfront_fen']/100:.2f} 元 · 通勤 {row['commute_min']} 分钟")
    print(f"派发 {m['dispatches']} 次 · 空轮 {m['idle_turns']} 次 · 业务工具 {m['tools']} 次 · 模型请求 {m['model_calls']} 次 "
          f"· 已记录 token {m['tokens']} · {m['elapsed_ms']} ms")


def main() -> int:
    from .application import EXAMPLE, create_harness
    from .store.runs import RunStore

    parser = argparse.ArgumentParser(description="教学租房 Harness")
    commands = parser.add_subparsers(dest="command")
    find = commands.add_parser("find", help="在八套模拟房源中找房")
    find.add_argument("query", nargs="?", default=EXAMPLE)
    find.add_argument("--contract", choices=["auto", "first", "late"], default="auto")
    find.add_argument("--strategy", choices=["dynamic", "round_robin"], default="dynamic")
    find.add_argument("--raw", action="store_true", help="原始数据，不补模拟地点编号")
    find.add_argument("--all", action="store_true", help="查完教学范围再排序")
    find.add_argument("--max-steps", type=int, default=20)
    find.add_argument("--max-tools", type=int, default=60)
    find.add_argument("--live", action="store_true", help="使用显式配置的模型，业务数据仍为模拟")
    replay = commands.add_parser("replay", help="读取之前保存的结果，不执行工具")
    replay.add_argument("session")
    for sub in (find, replay):
        sub.add_argument("--json", action="store_true", help="输出含调用和证据编号的 JSON 报告")
        sub.add_argument("--db", help="本地 SQLite 报告路径", required=sub is replay)
    args = parser.parse_args()
    if not args.command:
        listings, leases, booking = load_demo()
        print(f"离线样例 {booking['dataset_version']} | 房源 {len(listings)} 套 | "
              f"租约 {len(leases)} 份 | 看房时段 {len(booking['slots'])} 个")
        print("执行示例请运行 python -m rental find")
        return 0
    try:
        if args.command == "find":
            report = create_harness(args.query, contract=args.contract, raw=args.raw, live=args.live,
                                    max_steps=args.max_steps, max_tools=args.max_tools,
                                    exhaustive=args.all, strategy=args.strategy).run()
            if args.db:
                with RunStore(args.db) as db:
                    db.save(report["session_id"], report)
        else:
            with RunStore(args.db) as db:
                report = db.load(args.session)
    except ValueError as exc:
        parser.error(str(exc))
    except (KeyError, sqlite3.Error):
        parser.error("无法读取或写入该报告，请检查数据库路径和会话号")
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        show(report)
    return int(report["status"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
