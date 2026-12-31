"""检查样例、执行找房或读取已归档的运行报告。"""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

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


def _work(args) -> int:
    from .adapters.model_client import ChatClient
    from .application import create_workflow

    if (args.approve or args.deny or args.answer) and not args.resume:
        raise ValueError("回复必须提供原会话 --resume")
    # 自然语言输入可能触发追问。即使没有预先指定文件，也要能恢复会话。
    path = args.db or "work.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        workflow = create_workflow(db, args.query, session_id=args.resume, focus=args.focus,
                                   withhold_cost=args.withhold_cost,
                                   client=ChatClient.from_env() if args.live else None)
        if args.approve or args.deny:
            request, version, scope = args.approve or args.deny
            workflow.decide_permission(request, bool(args.approve), version=int(version), scope_id=scope)
        elif args.answer:
            workflow.answer(*args.answer)
        report = workflow.run()
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"教学数据 · {report['mode']} · {report['status']} · 会话 {report['session_id']} · {path}")
        if report["demo"]:
            print("演示委托", report["goal"])
        for step in report["trace"]:
            print(f"{step['role']:12} {step['status']:10} {', '.join(step['calls'])} {step['error'] or ''}")
        for key, fact in report["facts"].items():
            cost = fact.get("monthly_fen")
            monthly = "待核" if cost is None else f"{cost/100:.2f} 元"
            print(f"{key} 通勤 {fact['commute_min']} 分钟，月总 {monthly}，租约 {fact['risk']}")
        if report["status"] != "WAITING":
            print("推荐房源", [r["listing_id"] for r in report["recommendations"]])
        for note in report["limitations"]:
            print(note)
        for request in report["permissions"]:
            print("待处理授权", json.dumps(request, ensure_ascii=False))
        for qid, question in report["questions"].items():
            print(qid, question)
            print(f'python -m rental work --db "{path}" --resume {report["session_id"]}'
                  f'{" --live" if args.live else ""} --answer {qid} "你的补充"')
    return int(report["status"] in {"BLOCKED", "EXPIRED"})


def main() -> int:
    from .application import EXAMPLE, create_harness
    from .store.runs import RunStore

    parser = argparse.ArgumentParser(description="教学租房 Harness")
    commands = parser.add_subparsers(dest="command")
    work = commands.add_parser("work", help="统一工作循环，支持任务授权、审批和恢复")
    work.add_argument("query", nargs="?", help="原话直接交给管家。新建时省略则使用完整教学示例")
    work.add_argument("--db", help="保存原话和会话的本地 SQLite 文件，默认为 work.sqlite3")
    work.add_argument("--focus", help="仅评估指定教学房源")
    work.add_argument("--withhold-cost", action="store_true", help="测试核费追加授权")
    work.add_argument("--resume", metavar="SESSION")
    work.add_argument("--json", action="store_true")
    work.add_argument("--live", action="store_true", help="显式配置的模型，工具仍使用离线样例")
    choice = work.add_mutually_exclusive_group()
    for operation in ("--approve", "--deny"):
        choice.add_argument(operation, nargs=3, metavar=("REQUEST", "VERSION", "SCOPE"))
    choice.add_argument("--answer", nargs=2, metavar=("QUESTION", "TEXT"))
    find = commands.add_parser("find", help="历史调度对照，先按固定格式解析条件")
    find.add_argument("query", nargs="?", default=EXAMPLE)
    find.add_argument("--contract", choices=["auto", "first", "late"], default="auto")
    find.add_argument("--strategy", choices=["dynamic", "round_robin"], default="dynamic")
    find.add_argument("--raw", action="store_true", help="原始数据，不补模拟地点编号")
    find.add_argument("--all", action="store_true", help="查完教学范围再排序")
    find.add_argument("--max-steps", type=int, default=20)
    find.add_argument("--max-tools", type=int, default=60)
    find.add_argument("--live", action="store_true", help="使用显式配置的模型，业务数据仍为模拟")
    find.add_argument("--usage-log", type=Path, metavar="FILE",
                      help="把本次模块使用日志另存为 UTF-8 JSONL，不覆盖现有文件")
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
        print("统一工作循环请运行 python -m rental work，离线对照请运行 python -m rental find")
        return 0
    try:
        if args.command == "work":
            return _work(args)
        if args.command == "find":
            harness = create_harness(args.query, contract=args.contract, raw=args.raw, live=args.live,
                                     max_steps=args.max_steps, max_tools=args.max_tools,
                                     exhaustive=args.all, strategy=args.strategy)
            if args.usage_log and args.db and Path(args.db).resolve() == args.usage_log.resolve():
                parser.error("使用日志和 SQLite 报告需要不同的文件名")
            with harness.host.usage.export(args.usage_log):
                report = harness.run()
            if args.db:
                with RunStore(args.db) as db:
                    db.save(report["session_id"], report)
        else:
            with RunStore(args.db) as db:
                report = db.load(args.session)
    except (PermissionError, ValueError) as exc:
        parser.error(str(exc))
    except FileExistsError:
        parser.error("使用日志已存在，请指定新的文件名")
    except OSError:
        parser.error("无法读取本地数据或写入使用日志，请检查目录和文件权限")
    except (KeyError, sqlite3.Error):
        parser.error("无法读取或写入该报告，请检查数据库路径和会话号")
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        show(report)
    return int(report["status"] == "BLOCKED")


if __name__ == "__main__":
    raise SystemExit(main())
