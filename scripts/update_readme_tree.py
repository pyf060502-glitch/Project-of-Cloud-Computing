"""同步 README 的代码文件树，检查新增模块、用途和源码变更。"""

import argparse
import ast
import hashlib
import os
import re
import sys
from pathlib import Path
from unicodedata import east_asian_width

ROOT = Path(__file__).resolve().parents[1]
START = "<!-- code-tree:start -->"
END = "<!-- code-tree:end -->"
SKIP = {"__pycache__", "venv", "node_modules", "build", "dist", "logs"}
SOURCE = {".py", ".pyi", ".html", ".css", ".js", ".jsx", ".ts", ".tsx", ".sql", ".sh", ".ps1"}
PROTOCOL = "docs/12-智能体接口与协作协议"

# 目录名以 / 结尾。新 Python 模块可以直接采用模块文档字符串的第一行。
NOTES = {
    ".gitignore": "排除本机配置、缓存、数据库和运行日志",
    "AGENTS.md": "两人协作分工、代码边界和交付检查",
    "LICENSE": "MIT 开源许可",
    "README.md": "启动命令、联调约定和本文件树",
    "requirements.txt": "Python 依赖和兼容版本范围",
    "rental/": "租房系统的命令行入口和业务实现",
    "rental/__init__.py": "声明 rental 包",
    "rental/__main__.py": "解析命令，调用找房、回放等入口",
    "rental/application.py": "将原话交给工作流或恢复会话，保留 find 对照入口",
    "rental/ranking.py": "先核对硬条件，再按偏好给合格房源排序",
    "rental/requirements.py": "提供管家可选的中文解析工具，find 对照流程先用它提取条件",
    "rental/schemas.py": "校验消息、任务、角色权限、工具参数及回执",
    "rental/adapters/": "接入教学数据、离线模型与可选的远程模型",
    "rental/adapters/demo.py": "校验房源、租约、通勤和预约样例，构建只读快照",
    "rental/adapters/model_client.py": "显式启用后向模型服务发请求，校验回复和超时",
    "rental/adapters/offline.py": "离线模拟三个业务角色的模型回复",
    "rental/agents/": "四个角色的业务判断和模型调用约定",
    "rental/agents/__init__.py": "提供统一角色入口，按协议筛选工具并校验调用",
    "rental/agents/analyst.py": "核对通勤、配套和费用，汇总生活适配结果",
    "rental/agents/auditor.py": "核查租约条款、强制费用、风险及补问草稿",
    "rental/agents/coordinator.py": "管家选择直接委派或提交、调整调查计划",
    "rental/agents/model.py": "定义模型请求、响应及可接受的决策格式",
    "rental/agents/runtime.py": "单次业务派发中的模型调用、工具执行和结果校验",
    "rental/agents/scout.py": "选择搜索和补搜方式，用证据核准候选",
    "rental/orchestration/": "调度任务、执行授权、保存证据和独立复核",
    "rental/orchestration/agent_loop.py": "四角色共用的消息循环、暂停恢复和独立审核预算",
    "rental/orchestration/capabilities.py": "声明控制工具、角色能力范围和参数规则",
    "rental/orchestration/context.py": "按角色和本轮任务裁剪条件与证据",
    "rental/orchestration/dispatch.py": "创建任务，绑定业务工具，核对结果与原件",
    "rental/orchestration/engine.py": "驱动找房基线的单步和自动调度，生成运行报告",
    "rental/orchestration/intake.py": "核对条件的消息来源、合并用户补充、检查业务前置条件",
    "rental/orchestration/memory.py": "保存候选、原件和已核实的通勤、租约、账单",
    "rental/orchestration/permissions.py": "持久化任务授权、审批、额度、撤销和审计记录",
    "rental/orchestration/planning.py": "校验计划版本和步骤，记录尚未执行的工作",
    "rental/orchestration/review.py": "按事件级别触发审核，跟踪质疑和复核结论",
    "rental/orchestration/usage.py": "记录模块事件、任务编号、耗时和调用计数",
    "rental/orchestration/work_policy.py": "为消息循环提供角色指令和离线决策策略",
    "rental/orchestration/work_tools.py": "在任务中调用并核验房源、路线、合同和费用工具",
    "rental/orchestration/workflow.py": "连接消息循环、任务授权、独立复核和进度恢复",
    "rental/store/": "本地存储",
    "rental/store/runs.py": "用 SQLite 归档和回放已生成的运行报告",
    "rental/tools/": "按授权查询数据和执行确定性计算",
    "rental/tools/analyst.py": "为生活适配任务绑定交通和费用工具",
    "rental/tools/clauses.py": "从条款和回复中核对必付费用及风险依据",
    "rental/tools/cost.py": "核算月总开支与签约时应付金额",
    "rental/tools/listings.py": "按条件检索、去重、核验在租状态和可补搜站点",
    "rental/tools/transit.py": "计算分时路线、换乘、沿途配套和票价",
    "evaluation/": "离线评测和策略对照",
    "evaluation/compare.py": "在相同教学数据上对比策略结果和成本",
    "evaluation/harness.py": "检查调度、费用纠偏、补搜和交付结果",
    "scripts/": "开发维护脚本",
    "docs/": "协议、教学数据与可运行原型，详见下方折叠栏",
    "docs/README.md": "设计文档、开发计划和验收章节索引",
    "docs/05-房源数据与质量排序/": "筛选和计费输入",
    "docs/05-房源数据与质量排序/房源样例.csv": "八套教学房源与通勤汇总",
    "docs/05-房源数据与质量排序/条款样例.json": "租约原文、收费条款和证据",
    "docs/06-预约与行程/": "预约演示数据",
    "docs/06-预约与行程/预约样例.json": "模拟可约时段和预约反馈",
    "docs/07-用户交互与原型/": "网页交互演示",
    "docs/07-用户交互与原型/行程原型.html": "独立演示行程确认、拒约和改排",
    "docs/11-定位出行与周边核验/": "地图与配套样例",
    "docs/11-定位出行与周边核验/transit.json": "分时线路、站点和营业时间",
    f"{PROTOCOL}/": "四角色联调材料",
    f"{PROTOCOL}/02-房源探索/": "沿夜班线路补搜的样例",
    f"{PROTOCOL}/02-房源探索/night.json": "夜间交通和候选检索输入",
    f"{PROTOCOL}/05-通信协议/": "运行时加载的 JSON Schema",
    f"{PROTOCOL}/05-通信协议/protocol.schema.json": "约束各角色的任务、消息及结果格式",
    f"{PROTOCOL}/05-通信协议/tools.schema.json": "约束业务工具、参数和允许调用的角色",
    f"{PROTOCOL}/06-联调样例/": "离线校验消息与工具协议",
    f"{PROTOCOL}/06-联调样例/booking.json": "模拟预约与改期消息",
    f"{PROTOCOL}/06-联调样例/h03.json": "费用重算与纠偏消息",
    f"{PROTOCOL}/06-联调样例/tool-inputs.json": "按角色验证工具调用的入参",
    f"{PROTOCOL}/06-联调样例/verify_examples.py": "校验消息、工具权限和无效样例",
    "tests/": "离线单元与集成测试，详见下方折叠栏",
    "tests/mock_model_client.py": "按脚本返回模型回复或模拟异常",
    "tests/test_agent_runtime.py": "单次派发的工具批次、格式修复和预算",
    "tests/test_analyst.py": "通勤、周边核验与费用复算",
    "tests/test_auditor.py": "合同取证、阻断、草稿和费用交接",
    "tests/test_business_loop.py": "三个业务角色的离线联合验收",
    "tests/test_clauses.py": "条款收费、否定语义和重复收费",
    "tests/test_contracts.py": "角色消息、权限和工具绑定的兼容性",
    "tests/test_cost.py": "月总、签约支出、舍入和减免",
    "tests/test_demo.py": "教学快照完整性、票价和未知字段",
    "tests/test_dispatch_evidence.py": "重算、排序和证据复用的边界",
    "tests/test_harness.py": "找房调度、条件变化和停止规则",
    "tests/test_listings.py": "硬条件过滤、缺失字段、翻页和去重",
    "tests/test_model_client.py": "模拟模型服务的配置、请求和失败处理",
    "tests/test_offline_client.py": "离线模型通过角色入口调用业务工具",
    "tests/test_orchestration.py": "计划更新、上下文隔离和记忆复用",
    "tests/test_planning_tools.py": "模型自拟任务、调整计划和错误修正",
    "tests/test_project.py": "基础样例数量与四角色定义一致性",
    "tests/test_ranking.py": "硬条件、软偏好和过期依据对排序的影响",
    "tests/test_requirements.py": "中文需求提取、冲突和未支持条件",
    "tests/test_runs.py": "归档回放、防止覆盖和会话隔离",
    "tests/test_scout.py": "寻房、补搜和候选证据归属",
    "tests/test_transit.py": "换乘、经停、末班车和营业时间",
    "tests/test_usage_log.py": "日志关联、隐私字段和报告回放",
}


def inventory(root: Path) -> dict[str, bytes]:
    """遍历实际文件，同时包含尚未加入 Git 的新模块。"""
    files = {}
    for current, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in SKIP]
        for name in names:
            path = Path(current) / name
            key = path.relative_to(root).as_posix()
            if not path.is_symlink() and (key in NOTES or path.suffix.lower() in SOURCE):
                files[key] = path.read_bytes()
    return files


def description(key: str, files: dict[str, bytes]) -> str:
    if key in NOTES:
        return NOTES[key]
    if key.endswith((".py", ".pyi")):
        doc = ast.get_docstring(ast.parse(files[key], filename=key))
        if doc and doc.strip():
            line = doc.strip().splitlines()[0].split("。")[0]
            if re.search(r"[一-龥]", line):
                return line
    raise ValueError(f"请给 {key} 在 NOTES 中补充用途，或写一行中文 Python 模块文档字符串")


def tree(files: dict[str, bytes], base: str = "") -> str:
    rows = []

    def walk(parent: str, prefix: str) -> None:
        children = set()
        for path in files:
            if path.startswith(parent):
                name, slash, _ = path[len(parent):].partition("/")
                children.add(name + slash)
        names = sorted(children, key=lambda s: (s.endswith("/"), s.casefold(), s))
        for i, name in enumerate(names):
            last = i == len(names) - 1
            key = parent + name
            rows.append((prefix + ("└── " if last else "├── ") + name, description(key, files)))
            if name.endswith("/") and key not in {"tests/", "docs/"}:
                walk(key, prefix + ("    " if last else "│   "))

    walk(base, "")
    widths = [sum(2 if east_asian_width(c) in {"W", "F"} else 1 for c in label) for label, _ in rows]
    width = max(widths, default=0)
    lines = [label + " " * (width - n + 2) + "# " + note for (label, note), n in zip(rows, widths)]
    return "\n".join(["~~~text", base or "./", *lines, "~~~"])


def render(files: dict[str, bytes]) -> str:
    # 行尾差异不影响校验。排除 README 自身，避免反复生成改变摘要。
    digest = hashlib.sha256()
    for path in sorted(files):
        if path.endswith(".md"):
            continue
        digest.update(path.encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(files[path].replace(b"\r\n", b"\n")).digest())
    parts = [START, tree(files)]
    for base, title in (("tests/", "测试覆盖哪些行为"), ("docs/", "协议、样例与原型在哪里")):
        if any(name.startswith(base) for name in files):
            parts += [f"<details>\n<summary>{title}</summary>", tree(files, base), "</details>"]
    parts += [f"<!-- code-tree:sha256 {digest.hexdigest()} -->", END]
    return "\n\n".join(parts)


def updated(readme: str, files: dict[str, bytes]) -> str:
    if readme.count(START) != 1 or readme.count(END) != 1 or readme.index(START) > readme.index(END):
        raise ValueError("README.md 缺失唯一且有序的 code-tree 起止标记")
    eol = "\r\n" if "\r\n" in readme else "\n"
    return readme.split(START)[0] + render(files).replace("\n", eol) + readme.split(END)[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="只检查是否同步，不改文件")
    args = parser.parse_args()
    readme = ROOT / "README.md"
    current = readme.read_bytes().decode("utf-8")
    try:
        expected = updated(current, inventory(ROOT))
    except (SyntaxError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if current != expected:
        if args.check:
            print("README 文件树已过期。请复核用途并运行 python -X utf8 scripts/update_readme_tree.py",
                  file=sys.stderr)
            return 1
        readme.write_bytes(expected.encode("utf-8"))
        print("已更新 README 代码文件树")
    else:
        print("README 代码文件树已同步")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
